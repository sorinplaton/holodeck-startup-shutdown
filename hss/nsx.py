"""NSX helpers: cluster STABLE wait, clean OS shutdown through the API for appliances and edges whose VMware Tools do
not run, and a read-only Corfu log check.

Why: an NSX Manager forced off without VMware Tools came back with a root filesystem that needed a manual fsck and a
torn last record in its Corfu database (checksum mismatch at the end of /config/corfu/log/<newest>.log). Corfu then
refused to start, so the manager stayed down while the VM looked powered on. A clean OS shutdown avoids the cause;
`corfu` makes the symptom visible. Dropping a torn record is a repair and needs --fix.
"""
import base64
import json
import time
import urllib.error

from . import util


def _auth(u, p):
    return {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}


def nodes(lab):
    """[(domain, {fqdn, ip, vm})] of every NSX Manager node in the inventory."""
    return [(d["name"], n) for d in lab.inv["domains"] for n in (d.get("nsx") or {}).get("nodes") or []]


def node_by_vm(lab, vm):
    return next(((dom, n) for dom, n in nodes(lab) if n.get("vm") == vm), (None, None))


def api(lab, dom, ip, path, method="GET", timeout=30, raw=False, headers=None, node_fqdn=None):
    u, p = lab.nsx_admin(dom, node_fqdn)
    return util.http(f"https://{ip}{path}", method=method, headers={**_auth(u, p), **(headers or {})}, timeout=timeout, raw=raw)


def cluster_status(lab, dom, ip):
    """'STABLE', 'DEGRADED', ... or the error text."""
    try:
        return api(lab, dom, ip, "/api/v1/cluster/status", timeout=40)["detailed_cluster_status"]["overall_status"]
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read()).get("details") or f"HTTP {e.code}"
        except Exception:
            return f"HTTP {e.code}"
    except Exception as e:
        return f"no answer ({str(e)[-60:]})"


def edge_node(lab, name):
    """(domain, manager ip, transport node id) of the NSX Edge / VNA with this display name, or None.
    A VNA is a transport node whose node_deployment_info.resource_type is VirtualNetworkAppliance."""
    for d in lab.inv["domains"]:
        ip = (d.get("nsx") or {}).get("vip") or next((n["ip"] for n in (d.get("nsx") or {}).get("nodes") or [] if n.get("ip")), None)
        if not ip or not util.tcp_up(ip, 443):
            continue
        try:
            for n in api(lab, d["name"], ip, "/api/v1/transport-nodes", timeout=60).get("results") or []:
                kind = (n.get("node_deployment_info") or {}).get("resource_type")
                if n.get("display_name") == name and kind in ("EdgeNode", "VirtualNetworkAppliance"):
                    return d["name"], ip, n["id"]
        except Exception:
            continue
    return None


def api_shutdown(lab, vm):
    """Clean OS shutdown through the NSX API: POST /api/v1/node?action=shutdown on a manager node, or the same call
    relayed by the owning manager for an edge / VNA. True if the request was accepted."""
    dom, n = node_by_vm(lab, vm)
    try:
        if n:
            if not n.get("ip") or not util.tcp_up(n["ip"], 443):
                return False
            api(lab, dom, n["ip"], "/api/v1/node?action=shutdown", method="POST", timeout=60, node_fqdn=n.get("fqdn"))
            return True
        hit = edge_node(lab, vm)
        if not hit:
            return False
        api(lab, hit[0], hit[1], f"/api/v1/transport-nodes/{hit[2]}/node?action=shutdown", method="POST", timeout=60)
        return True
    except Exception:
        return False


def diagnose(lab, dom, n):
    ip = n["ip"]
    if not util.tcp_up(ip, 443):
        return ("not on the network: boot hang or a root filesystem that needs a manual fsck "
                "(open the VM console; GRUB: e, append fsck.mode=force fsck.repair=yes, F10)")
    st = cluster_status(lab, dom, ip)
    try:
        log = api(lab, dom, ip, "/api/v1/node/logs/syslog/data", raw=True, timeout=120,
                  headers={"Accept": "application/octet-stream", "Range": "bytes=-60000"}).decode("utf-8", "replace")
    except Exception:
        log = ""
    if "up-to-date layout servers" in log or "Disconnected from database" in log:
        return f"API answers but the Corfu database does not start ({st}); check it with 'holodeck-startup-shutdown nsx-corfu {n['vm']}'"
    return f"API answers but the cluster is {st}"


def ready(lab, vm, minutes=30):
    """After a power-on: an NSX Manager node must reach cluster STABLE (VMware Tools running is not enough). On a
    timeout the reason goes into the job errors and the start goes on."""
    dom, n = node_by_vm(lab, vm)
    if not n or not n.get("ip"):
        return
    end, st = time.time() + minutes * 60, "?"
    while time.time() < end:
        st = cluster_status(lab, dom, n["ip"])
        if st == "STABLE":
            lab.job.log(f"{vm}: NSX cluster STABLE")
            return
        time.sleep(30)
    lab.job.add_error(vm, f"NSX not STABLE after {minutes} min: {diagnose(lab, dom, n)}")


# ---------------------------------------------------------------- Corfu segment check (read-only unless fix)
CRC_SCRIPT = r'''
import struct, glob, os
T = []
for i in range(256):
    c = i
    for _ in range(8): c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
    T.append(c)
def crc32c(b):
    c = 0xFFFFFFFF
    for x in b: c = T[(c ^ x) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF
segs = sorted(glob.glob("/config/corfu/log/*.log"), key=lambda f: int(os.path.basename(f).split(".")[0]))[-2:]
for f in segs:
    d = open(f, "rb").read(); n = len(d); p = i = 0; bad = []; broken = None
    while p < n:
        if p + 15 > n or d[p] != 0x0D or d[p+5] != 0x15 or d[p+10] != 0x1D:
            broken = p; break
        L = struct.unpack_from("<I", d, p+11)[0]
        if p + 15 + L > n:
            broken = p; break
        pc, lc = struct.unpack_from("<I", d, p+1)[0], struct.unpack_from("<I", d, p+6)[0]
        if pc != crc32c(d[p+15:p+15+L]) or lc not in (crc32c(struct.pack(">i", L)), crc32c(struct.pack("<i", L))):
            bad.append((i, p))
        p += 15 + L; i += 1
    print("SEG", f, n, i, broken if broken is not None else -1, ";".join(f"{a},{b}" for a, b in bad))
'''


def parse_segments(out):
    """[(file, size, records, broken offset or '-1', 'i,offset;...')] from the CRC script output."""
    return [tuple((line.split()[1:] + [""])[:5]) for line in out.splitlines() if line.startswith("SEG ")]


def torn_tail(segs):
    """Byte offset to cut at when only the LAST record of the newest segment is bad (optionally followed by a
    half-written one), else None. Anything else means restore from backup."""
    if not segs:
        return None
    f, size, recs, broken, bad = segs[-1]
    older_bad = any(s[4] or s[3] != "-1" for s in segs[:-1])
    if bad and ";" not in bad and int(bad.split(",")[0]) == int(recs) - 1 and not older_bad \
            and (broken == "-1" or int(broken) > int(bad.split(",")[1])):
        return int(bad.split(",")[1])
    return None


def corfu(lab, vm, fix=False, out=print):
    """Check the two newest Corfu segments of an NSX Manager node; with fix, back up /config/corfu, drop a torn last
    record and restart corfu-server. Returns 0 clean or fixed, 1 a problem, 2 no reading."""
    dom, n = node_by_vm(lab, vm)
    if not n:
        out(f"{vm}: not an NSX Manager node in the inventory")
        return 2
    ip, started_ssh = n["ip"], False
    if not util.tcp_up(ip, 22):
        if not fix:
            out(f"{vm}: SSH is off; the check needs it (run with --fix to let the tool turn SSH on for the check)")
            return 2
        api(lab, dom, ip, "/api/v1/node/services/ssh?action=start", method="POST", node_fqdn=n.get("fqdn"))
        started_ssh = True
        time.sleep(3)
    try:
        def root(cmd, timeout=300):
            for u, p in (lab.nsx_root(dom, n["fqdn"]), lab.nsx_admin(dom, n["fqdn"])):
                rc, o = lab._ssh(ip, "root", p, cmd, timeout=timeout)
                if rc != 255:
                    return rc, o
            return rc, o
        b64 = base64.b64encode(CRC_SCRIPT.encode()).decode()
        rc, o = root(f"echo {b64} | base64 -d > /tmp/hss_corfu_crc.py; python3 /tmp/hss_corfu_crc.py")
        segs = parse_segments(o)
        if not segs:
            out(util.redact(o[-800:], lab.secrets()))
            return 2
        for f, size, recs, broken, bad in segs:
            out(f"{f}: {size} bytes, {recs} records, structure {'OK' if broken == '-1' else 'breaks at ' + broken}, "
                f"bad checksums: {bad or 'none'}")
        cut = torn_tail(segs)
        problem = any(s[4] or s[3] != "-1" for s in segs)
        if cut is None:
            out("no torn last record" + ("; corruption elsewhere: restore the manager from backup" if problem else ""))
            return 1 if problem else 0
        f, size = segs[-1][0], int(segs[-1][1])
        out(f"torn LAST record in {f}: dropping {size - cut} bytes at offset {cut} fixes it")
        if not fix:
            out("run again with --fix to back up /config/corfu and drop it")
            return 1
        bk = f"/config/corfu-backup-{time.strftime('%Y%m%d-%H%M%S')}"
        rc, o = root(f"set -e; cp -a /config/corfu {bk}; truncate -s {cut} {f}; python3 /tmp/hss_corfu_crc.py | tail -1; "
                     "systemctl restart corfu-server; sleep 45; ss -ltn | grep -c ':9000 '")
        out(util.redact(o[-600:], lab.secrets()))
        out(f"backup {bk} on {vm}; the manager needs 10-20 min to reach STABLE")
        return 0
    finally:
        if started_ssh:
            try:
                api(lab, dom, ip, "/api/v1/node/services/ssh?action=stop", method="POST", node_fqdn=n.get("fqdn"))
            except Exception as e:
                out(f"{vm}: could not stop SSH again ({e})")
