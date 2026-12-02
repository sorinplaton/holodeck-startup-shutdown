"""Appliance clocks after a start. Clocks are read from each endpoint's HTTPS Date header, so only what is really off
(more than MAX_SKEW seconds) is touched:

  chrony runtime nodes (VCF services runtime, VCF Automation): `makestep 1.0 3` only allows a step right after chronyd
      starts, so a node that boots with a wrong clock slews for weeks -> `sudo chronyc makestep` on every node
  ntpd appliances (vCenter, SDDC Manager, NSX Manager): ntpd refuses to step an offset above 1000 s
      -> one forced step over SSH: `systemctl stop ntp(d); ntpd -gq; systemctl start ntp(d)`
      vCenter: root -> appliancesh `shell`; SDDC Manager: vcf -> `su -`; NSX: root (SSH is switched on through the NSX
      API for the fix if it is off, and off again); if that fails on NSX, the "ntp" node service is restarted instead.
"""
import base64
import email.utils
import time
import urllib.error
import urllib.request

from . import util

MAX_SKEW = 30


def skew(ip):
    """Seconds the endpoint's clock is off (negative = behind), None if it does not answer."""
    try:
        r = urllib.request.urlopen(urllib.request.Request(f"https://{ip}/", method="HEAD"), timeout=8, context=util.CTX)
        d = r.headers.get("Date")
    except urllib.error.HTTPError as e:
        d = e.headers.get("Date")
    except Exception:
        return None
    return round(email.utils.parsedate_to_datetime(d).timestamp() - time.time()) if d else None


def endpoints(lab, doms=None):
    """{name: (ip, fix)}; fix = ('chrony', runtime) | ('ntpd-vc', dom) | ('ntpd-sddc',) | ('nsx', dom, node) | None.
    doms: only these domains' vCenter and NSX (a domain left off must not be waited for)."""
    out = {}
    for dom in doms if doms is not None else lab.domains():
        d = lab.D(dom)
        out[d["vcenter"].get("vm") or d["vcenter"]["fqdn"]] = (d["vcenter"]["ip"], ("ntpd-vc", dom))
        for n in (d.get("nsx") or {}).get("nodes") or []:
            if n.get("ip"):
                out[n.get("vm") or n["fqdn"]] = (n["ip"], ("nsx", dom, n["fqdn"]))
    sd = lab.inv.get("sddc") or {}
    if sd.get("ip"):
        out[sd.get("vm") or sd["fqdn"]] = (sd["ip"], ("ntpd-sddc",))
    if (lab.inv.get("ops") or {}).get("ip"):
        out[lab.inv["ops"].get("vm") or "ops"] = (lab.inv["ops"]["ip"], None)
    for r in lab.inv.get("runtimes") or []:
        if r.get("ip"):
            out[r["name"]] = (r["ip"], ("chrony", r["name"]))
    return out


def step_cmd(unit):
    return f"systemctl stop {unit}; timeout 60 ntpd -gq; echo rc=$?; systemctl start {unit}; date -u +%FT%TZ"


def step_result(out):
    if "rc=0" in out:
        st = next((line.split("time set", 1)[1].strip() for line in out.splitlines() if "time set" in line), None)
        return True, (f"time set {st}" if st else "no step needed")
    return False, "FAILED " + out[-160:].replace("\n", " | ")


def fix_vc(lab, dom):
    u, p = lab.vc_root(dom)
    feed = [("Command>", "shell"), ("#", step_cmd("ntpd")), ("\nrc=", "exit"), (2, "exit")]
    rc, out = lab._ssh(lab.vc_ip(dom), u, p, feed=feed, timeout=120)
    lab.job.log(f"vCenter {dom}: ntpd -gq " + step_result(util.redact(out, lab.secrets()))[1])


def fix_sddc(lab):
    sd = lab.inv["sddc"]
    u, p = lab.creds.get(sd["fqdn"], "vcf")
    rootpw = lab.creds.get(sd["fqdn"], "root")[1]
    feed = [("$", "su -"), ("Password:", rootpw), ("#", step_cmd("ntpd")), ("\nrc=", "exit"), (2, "exit")]
    rc, out = lab._ssh(sd["ip"], u, p, feed=feed, timeout=120)
    lab.job.log("SDDC Manager: ntpd -gq " + step_result(util.redact(out, lab.secrets()))[1])


def fix_chrony(lab, name):
    r = next(x for x in lab.inv["runtimes"] if x["name"] == name)
    pw = lab.creds.get(r["fqdn"], "vmware-system-user")[1]
    for vm, ip in lab.vm_ips(r["prefix"]):
        rc, out = lab._ssh(ip, "vmware-system-user", pw, "sudo -S -p '' chronyc makestep >/dev/null && date -u +%FT%TZ",
                           stdin_data=pw + "\n")
        lab.job.log(f"{vm}: chronyc makestep -> {'ok' if rc == 0 else 'FAILED ' + util.redact(out[-120:], [pw])}")


def fix_nsx(lab, dom, fqdn):
    n = next(x for x in lab.D(dom)["nsx"]["nodes"] if x["fqdn"] == fqdn)
    u, p = lab.nsx_admin(dom, fqdn)
    auth = {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}

    def svc(path):
        util.http(f"https://{n['ip']}/api/v1/node/services/{path}", method="POST", headers=auth, timeout=30)
    enabled = False
    try:
        rc, out = 255, ""
        for attempt in (1, 2):
            for pw in (lab.nsx_root(dom, fqdn)[1], p):
                rc, out = lab._ssh(n["ip"], "root", pw, step_cmd("ntp"))
                if rc != 255 or "refused" in out:
                    break
            if "refused" in out and attempt == 1:
                svc("ssh?action=start")
                enabled = True
                time.sleep(5)
                continue
            break
        ok, msg = step_result(out)
        lab.job.log(f"NSX {n.get('vm') or fqdn}: ntpd -gq {msg}")
        if ok:
            return
    except Exception as e:
        lab.job.log(f"NSX {n.get('vm') or fqdn}: SSH step failed: {e}")
    finally:
        if enabled:
            try:
                svc("ssh?action=stop")
            except Exception as e:
                lab.job.log(f"NSX {n.get('vm') or fqdn}: could not stop SSH again: {e}")
    try:
        svc("ntp?action=restart")
        lab.job.log(f"NSX {n.get('vm') or fqdn}: ntp service restarted")
    except Exception as e:
        lab.job.log(f"NSX {n.get('vm') or fqdn}: ntp restart failed: {e}")


def check(lab, skip=(), doms=None):
    return {n: skew(ip) for n, (ip, _) in endpoints(lab, doms).items() if n not in skip}


STALL_S = 300   # stop waiting when only the same appliances have not answered for this long


def fix_clocks(lab, wait_minutes=20, skip=(), doms=None):
    """Wait until the endpoints answer, fix every one off by more than MAX_SKEW, check again."""
    ep = endpoints(lab, doms)
    deadline, same, since = time.time() + wait_minutes * 60, None, time.time()
    while True:
        s = check(lab, skip, doms)
        down = sorted(n for n, v in s.items() if v is None)
        if not down or time.time() > deadline:
            break
        # 2026-12-01: a VCF services runtime that never recovered kept this wait at its full 20 min. The same appliances
        # alone not answering for STALL_S: stop waiting, they are reported as not readable
        if down != same:
            same, since = down, time.time()
        elif time.time() - since > STALL_S:
            lab.job.log(f"clocks: {', '.join(down)} still not answering after {STALL_S // 60} min, not waiting longer")
            break
        lab.job.update(step=f"waiting for appliances ({len(down)} not answering)")
        time.sleep(30)
    lab.job.log("clock skew: " + ", ".join(f"{n} {v}s" if v is not None else f"{n} -" for n, v in s.items()))
    off = [n for n, v in s.items() if v is not None and abs(v) > MAX_SKEW]
    if not off:
        return s
    if not lab.b.get("fix_clocks", True):
        lab.job.add_error("clocks", f"off by more than {MAX_SKEW} s (fix_clocks is off): " + ", ".join(off))
        return s
    lab.job.step(f"fixing clocks ({len(off)} off)")
    done = set()
    for n in off:
        fix = ep[n][1]
        if not fix or fix in done:
            continue
        done.add(fix)
        try:
            {"chrony": fix_chrony, "ntpd-vc": fix_vc, "ntpd-sddc": fix_sddc, "nsx": fix_nsx}[fix[0]](lab, *fix[1:])
        except Exception as e:
            lab.job.log(f"{n}: clock fix failed: {e}")
    time.sleep(20)
    s = check(lab, skip, doms)
    left = {n: v for n, v in s.items() if v is not None and abs(v) > MAX_SKEW}
    if left:
        lab.job.add_error("clocks", "still off after the fix: " + ", ".join(f"{n} {v}s" for n, v in left.items()))
    else:
        lab.job.log(f"clocks: all within {MAX_SKEW} s")
    return s
