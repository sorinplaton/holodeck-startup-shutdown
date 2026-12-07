"""Small shared helpers: SSH with a password, TCP checks, waits, HTTP JSON, a minimal DNS client."""
import json
import os
import random
import select
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

CTX = ssl._create_unverified_context()   # lab appliances use self-signed certificates


def tcp_up(ip, port, timeout=4):
    try:
        socket.create_connection((ip, port), timeout).close()
        return True
    except OSError:
        return False


def is_local(ip):
    """True when ip is an address of this machine (the tool runs on the holorouter itself, for example)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
        return True
    except (OSError, ValueError, TypeError):
        return False


def wait_for(what, test, seconds, every=10, sleep=time.sleep, clock=time.time):
    """Poll test() until it returns true; exceptions count as 'not yet'. Raises RuntimeError on timeout."""
    end = clock() + seconds
    while clock() < end:
        try:
            if test():
                return
        except Exception:
            pass
        sleep(every)
    raise RuntimeError(f"timed out after {max(1, seconds // 60)} min waiting for {what}")


def redact(text, secrets):
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def json_stream(text):
    """govc object.collect -json on several objects prints one JSON document per object."""
    dec, i, out = json.JSONDecoder(), 0, []
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        o, i = dec.raw_decode(text, i)
        out.append(o)


def http(url, method="GET", headers=None, body=None, timeout=30, raw=False):
    """JSON (or raw bytes) of an HTTPS call; raises urllib errors."""
    h = {"Accept": "application/json"}
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    r = urllib.request.Request(url, method=method, headers=h, data=body)
    d = urllib.request.urlopen(r, timeout=timeout, context=CTX).read()
    if raw:
        return d
    return json.loads(d) if d else {}


def http_status(url, method="GET", headers=None, body=None, timeout=25):
    """(status, body bytes) or (None, error text); never raises."""
    try:
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        x = urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers or {}, data=body),
                                   timeout=timeout, context=CTX)
        return x.status, x.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]
    except Exception as e:
        return None, str(e)[-120:].encode()


def prompt_seen(out, prompt):
    """True if an ssh(feed=...) transcript really showed prompt (its own "no '<prompt>' prompt" error does not count)."""
    return prompt in out.replace(f"no '{prompt}' prompt", "")


def ssh(ip, user, pw, cmd=None, feed=None, timeout=90, stdin_data=None):
    """Run cmd over SSH with a password (OpenSSH + SSH_ASKPASS, no sshpass needed).
    With feed=[(wait, line), ...] type lines into an interactive tty session instead; wait is seconds to sleep or a
    prompt text to wait for (up to 60 s) before typing the line. stdin_data is sent to the remote command's stdin
    (a sudo password goes this way, never on a command line). Returns (rc, output)."""
    with tempfile.TemporaryDirectory() as d:
        ap = os.path.join(d, "ap.sh")
        with open(ap, "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$HSS_SSHPASS"\n')
        os.chmod(ap, 0o700)
        env = dict(os.environ, HSS_SSHPASS=pw, SSH_ASKPASS=ap, SSH_ASKPASS_REQUIRE="force", DISPLAY=":0")
        args = ["ssh", "-tt" if feed else ("-T" if stdin_data is not None else "-n"), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "-o", "NumberOfPasswordPrompts=1",
                "-o", "PubkeyAuthentication=no", f"{user}@{ip}"]
        if not feed:
            try:
                r = subprocess.run(args + [cmd], env=env, capture_output=True, text=True, timeout=timeout,
                                   **({"input": stdin_data} if stdin_data is not None else {"stdin": subprocess.DEVNULL}))
            except subprocess.TimeoutExpired:
                return 255, f"ssh {ip}: timed out after {timeout} s"
            return r.returncode, (r.stdout + r.stderr).strip()
        p = subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        buf, end = b"", time.time() + timeout

        def read(secs):
            nonlocal buf
            stop = time.time() + secs
            while time.time() < stop and select.select([p.stdout], [], [], 0.5)[0]:
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    return False
                buf += chunk
            return True

        try:
            for wait, line in feed:
                if isinstance(wait, str):
                    mark, stop = len(buf), time.time() + 60
                    while wait.encode() not in buf[mark:] and time.time() < stop and p.poll() is None:
                        if not read(1):
                            break
                    if wait.encode() not in buf[mark:]:
                        raise RuntimeError(f"no '{wait}' prompt")
                else:
                    time.sleep(wait)
                p.stdin.write((line + "\n").encode())
                p.stdin.flush()
            while p.poll() is None and time.time() < end and read(1):
                pass
            read(1)
        except (RuntimeError, BrokenPipeError) as e:
            buf += f"\n{e}".encode()
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
        return p.returncode, buf.decode(errors="replace").replace("\r", "").strip()


# ---------------------------------------------------------------- minimal DNS (A records)
def _dns_query(name, qid):
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.rstrip(".").split(".")) + b"\0"
    return struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + q + struct.pack(">HH", 1, 1)


def _skip_name(d, i):
    while True:
        n = d[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += n + 1


def dns_parse(d, qid):
    """IPv4 addresses from a DNS answer packet."""
    rid, flags, qd, an = struct.unpack(">HHHH", d[:8])
    if rid != qid or flags & 0x000F:
        return []
    i = 12
    for _ in range(qd):
        i = _skip_name(d, i) + 4
    out = []
    for _ in range(an):
        i = _skip_name(d, i)
        typ, cls, _ttl, ln = struct.unpack(">HHIH", d[i:i + 10])
        i += 10
        if typ == 1 and cls == 1 and ln == 4:
            out.append(".".join(str(b) for b in d[i:i + 4]))
        i += ln
    return out


def resolve(name, server=None, timeout=3):
    """First IPv4 address of name: the lab DNS server first (the holorouter), then the system resolver."""
    if not name:
        return None
    parts = name.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return name
    if server:
        qid = random.randint(1, 65535)
        pkt = _dns_query(name, qid)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(pkt, (server, 53))
                ips = dns_parse(s.recv(4096), qid)
                if ips:
                    return ips[0]
        except OSError:
            pass
    try:
        return socket.gethostbyname(name)
    except OSError:
        return None


def local_time(t=None):
    """'2026-11-30 07:12:07 EST' in the machine's local time zone."""
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(t))
