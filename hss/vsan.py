"""vSAN for the shutdown and the start: health gates, the reboot_helper.py park / unpark (Broadcom KB 322144), and the
object repair timer raised for the outage (KB 327031).

Why the gates: a host powered off with a multi-GB cache write log that was never destaged ("Stuck elevator detection
triggered" in vmkernel.log) came back congested, stalled I/O, made its components stale and hung the vCenter on top.
"Resync 0" alone did not show it. One SSH per host reads, from the host's own python:
  per disk: "Log space consumed by PLOG/LLOG" (vsish /vmkModules/lsom/disks/<uuid>/info)
  cluster:  resync summary, object health summary, disk overview (Congestion), from one host that answers
reboot_helper.py is used instead of the vSAN Shutdown Cluster API: it needs no vCenter on the way back up, which matters
for the management domain, whose vCenter runs on that vSAN.
"""
import base64
import json
import re
import ssl
import time

from . import util

HELPER = "python /usr/lib/vmware/vsan/bin/reboot_helper.py"
BACKLOG_GATE_GB = 4.0   # an idle all-flash host can hold ~2 GB (lazy destage); the failure seen had 6.9-25 GB
ELEVATOR_WINDOW_MIN = 15
ELEVATOR_PATTERNS = ("Stuck elevator detection triggered", "maximum LogCong")
GATE_MIN, DRAIN_MIN, START_MIN, PACE_MIN = 30, 30, 30, 20

REMOTE = r'''
import json, subprocess, re, datetime, gzip
def run(c):
    try:
        r = subprocess.run(c, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=150)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except Exception as e:
        return 99, str(e)
out = {"disks": {}}
rc, o = run("vsish -e ls /vmkModules/lsom/disks/")
for d in o.split():
    rc2, i = run("vsish -e get /vmkModules/lsom/disks/%sinfo" % d)
    v = {}
    for l in i.splitlines():
        l = l.strip()
        for k in ("PLOG", "LLOG"):
            if l.startswith("Log space consumed by %s:" % k):
                try:
                    v[k.lower()] = int(l.split(":", 1)[1])
                except ValueError:
                    pass
    out["disks"][d.strip("/")] = v
def _tail(path, n=4 << 20):
    try:
        if path.endswith(".gz"):
            d = gzip.open(path, "rb").read()
        else:
            f = open(path, "rb"); f.seek(0, 2); f.seek(max(0, f.tell() - n)); d = f.read()
        return d.decode("utf-8", "replace").splitlines()
    except Exception:
        return []
def _ts(line):
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", line)
    return datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S") if m else None
since = datetime.datetime.utcnow() - datetime.timedelta(minutes=WINDOW)
lines = _tail("/var/run/log/vmkernel.log")
first = next((t for t in map(_ts, lines[:50]) if t), None)
if first is None or first > since:
    lines = _tail("/var/run/log/vmkernel.0.gz") + lines
hits = []
for l in lines:
    if any(p in l for p in PATTERNS):
        t = _ts(l)
        if t and t >= since:
            m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", l)
            hits.append({"t": t.strftime("%H:%M:%SZ"), "what": next(p for p in PATTERNS if p in l), "disk": m.group(1) if m else ""})
out["elevator"] = hits[-5:]
if CLUSTER:
    for k, c in (("resync", "esxcli vsan debug resync summary get"), ("objects", "esxcli vsan debug object health summary get"),
                 ("overview", "esxcli vsan debug disk overview")):
        out[k] = run(c)
print("VSANJSON" + json.dumps(out))
'''


def parse_resync(rc_text):
    """(objects, gb) from 'esxcli vsan debug resync summary get'; None when the command failed (it fails at random
    with "'list' object has no attribute 'get'": that is unknown, not "not zero")."""
    rc, t = rc_text if isinstance(rc_text, (list, tuple)) else (0, rc_text)
    o = re.search(r"Resyncing Objects:\s*(\d+)", t or "")
    g = re.search(r"GB Left To Resync:\s*([\d.]+)", t or "")
    if rc or not o:
        return None
    return int(o.group(1)), float(g.group(1)) if g else 0.0


def parse_objects(rc_text):
    rc, t = rc_text if isinstance(rc_text, (list, tuple)) else (0, rc_text)
    if rc or "Health Status" not in (t or ""):
        return None
    counts = {}
    for line in t.splitlines():
        m = re.match(r"\s*([a-z][a-z-]+)\s+(\d+)\s*$", line)
        if m:
            counts[m.group(1)] = int(m.group(2))
    red = sum(n for k, n in counts.items() if k.startswith(("reduced-availability", "reducedavailability")))
    return {"inaccessible": counts.get("inaccessible", 0), "reduced": red, "healthy": counts.get("healthy", 0)}


def parse_overview(rc_text):
    rc, t = rc_text if isinstance(rc_text, (list, tuple)) else (0, rc_text)
    if rc or "Congestion" not in (t or ""):
        return None
    out = {}
    for line in t.splitlines():
        f = line.split()
        if len(f) >= 10 and re.match(r"^[0-9a-f]{8}-", f[0]):
            out[f[0]] = {"name": f[1], "owner": f[2].split(".")[0], "tier": f[5], "congestion": f[9]}
    return out


def probe_host(lab, ip, cluster=False, timeout=420):
    src = (REMOTE.replace("CLUSTER", "True" if cluster else "False").replace("WINDOW", str(ELEVATOR_WINDOW_MIN))
           .replace("PATTERNS", repr(ELEVATOR_PATTERNS)))
    b64 = base64.b64encode(src.encode()).decode()
    try:
        out = lab.host_ssh(ip, f"echo {b64} | python -c \"import base64,sys;exec(base64.b64decode(sys.stdin.read()))\"", timeout)
    except Exception as e:
        return {"error": str(e)[-160:]}
    m = re.search(r"VSANJSON(\{.*\})", out or "", re.S)
    return json.loads(m.group(1)) if m else {"error": (out or "")[-160:]}


def domain(lab, dom, cluster=True):
    """Health of one domain. Hosts that do not answer are in 'down'; with none up, {'off': True}."""
    hosts = lab.hosts(dom)
    up = [ip for ip in hosts if util.tcp_up(ip, 22, 3) or util.tcp_up(ip, 443, 3)]
    res = {"dom": dom, "hosts": {}, "down": [ip for ip in hosts if ip not in up], "errors": []}
    if not up:
        res["off"] = True
        return res
    cluster_done = not cluster
    for ip in up:
        p = probe_host(lab, ip, cluster=not cluster_done)
        if p.get("error"):
            res["errors"].append(f"{ip}: {p['error']}")
            res["hosts"][ip] = {"error": p["error"]}
            continue
        per = {u: round(((v.get("plog") or 0) + (v.get("llog") or 0)) / 2**30, 2) for u, v in (p.get("disks") or {}).items()}
        res["hosts"][ip] = {"backlog_gb": max(per.values()) if per else 0.0, "elevator": p.get("elevator") or []}
        if not cluster_done:
            rs, ob, ov = parse_resync(p.get("resync") or (1, "")), parse_objects(p.get("objects") or (1, "")), parse_overview(p.get("overview") or (1, ""))
            if rs is not None:
                res["resync_objects"], res["resync_gb"] = rs
            if ob is not None:
                res["objects"] = ob
            if ov is not None:
                res["congested"] = [f"{x['owner']} {x['name']} ({x['tier']})" for x in ov.values() if x["congestion"].lower() == "yes"]
            cluster_done = rs is not None and ob is not None and ov is not None
    if cluster and "resync_gb" not in res:
        r = resync(lab, dom)
        if r:
            res["resync_objects"], res["resync_gb"] = r
    return res


def resync(lab, dom):
    """(objects, gb) left to resync, asking each host until one answers; None = unknown."""
    for ip in lab.hosts(dom):
        try:
            if util.tcp_up(ip, 22, 3) or util.tcp_up(ip, 443, 3):
                r = parse_resync(lab.host_ssh(ip, "esxcli vsan debug resync summary get", timeout=120))
                if r is not None:
                    return r
        except Exception:
            continue
    return None


def elevator_msg(ip, hits):
    e = hits[-1]
    return f"stuck elevator on {ip}" + (f" disk {e['disk']}" if e.get("disk") else "") + \
        f": '{e['what']}' at {e['t']} ({len(hits)} in {ELEVATOR_WINDOW_MIN} min)"


def problems(h, backlog_gb=BACKLOG_GATE_GB, resync_zero=True, reduced_ok=False):
    """Reasons a domain is not quiet; [] = quiet. Unknown readings count as problems."""
    if h.get("off"):
        return []
    out = []
    if h.get("down"):
        out.append(f"hosts not answering: {', '.join(h['down'])}")
    ob = h.get("objects")
    if ob is None:
        out.append("object health unknown")
    else:
        if ob["inaccessible"]:
            out.append(f"{ob['inaccessible']} inaccessible objects")
        if ob["reduced"] and not reduced_ok:
            out.append(f"{ob['reduced']} objects with reduced availability")
    if "resync_gb" not in h:
        if resync_zero:
            out.append("resync state unknown")
    elif resync_zero and h.get("resync_objects"):
        out.append(f"resync {h['resync_objects']} objects, {h['resync_gb']} GB left")
    if h.get("congested") is None:
        out.append("disk congestion unknown")
    elif h["congested"]:
        out.append("congested: " + ", ".join(h["congested"]))
    for ip, x in h.get("hosts", {}).items():
        if x.get("error"):
            out.append(f"{ip}: no reading")
        elif x.get("backlog_gb", 0) >= backlog_gb:
            out.append(f"{ip}: cache write backlog {x['backlog_gb']} GB (limit {backlog_gb})")
        if x.get("elevator"):
            out.append(elevator_msg(ip, x["elevator"]))
    return out


def wait_quiet(lab, dom, what, minutes=GATE_MIN, resync_zero=True, reduced_ok=False):
    end, last = time.time() + minutes * 60, None
    while True:
        p = problems(domain(lab, dom), BACKLOG_GATE_GB, resync_zero, reduced_ok)
        if not p or time.time() >= end:
            return p
        if p != last:
            lab.job.step(f"{dom}: waiting for vSAN to settle before {what}: {'; '.join(p)[:200]}")
            last = p
        time.sleep(60)


def wait_backlog(lab, dom, minutes=DRAIN_MIN):
    """Right before power-off: wait for every host's cache write log to destage. {} = safe, else {ip: gb}."""
    end, last = time.time() + minutes * 60, None
    while True:
        h = domain(lab, dom, cluster=False)
        over = {ip: x.get("backlog_gb", "no reading") for ip, x in h["hosts"].items()
                if x.get("error") or x.get("backlog_gb", 0) >= BACKLOG_GATE_GB}
        over.update({ip: "not answering" for ip in h.get("down", [])})
        if not over or time.time() >= end:
            return over
        if over != last:
            lab.job.step(f"{dom}: waiting for the vSAN cache to destage before power-off: " + _fmt(over))
            last = over
        time.sleep(60)


def _fmt(over):
    return ", ".join(f"{ip} {gb} GB" if isinstance(gb, float) else f"{ip} {gb}" for ip, gb in over.items())


SEEN_ELEVATOR = set()


def pace(lab, dom, what):
    """Start: before each tier, wait (up to PACE_MIN) for every host's cache backlog to drop below the gate. A
    backlog-only read takes seconds, so a healthy lab loses nothing."""
    if not lab.D(dom).get("cluster", {}).get("vsan", True):
        return
    end, shown = time.time() + PACE_MIN * 60, None
    while True:
        try:
            h = domain(lab, dom, cluster=False)
        except Exception as e:
            lab.job.log(f"{dom}: vSAN pacing check failed before {what} ({str(e)[-120:]}), going on")
            return
        over = {ip: x["backlog_gb"] for ip, x in h.get("hosts", {}).items()
                if not x.get("error") and (x.get("backlog_gb") or 0) >= BACKLOG_GATE_GB}
        for ip, x in h.get("hosts", {}).items():
            if x.get("elevator") and ip not in SEEN_ELEVATOR:
                SEEN_ELEVATOR.add(ip)
                lab.job.add_error(f"vsan {dom} elevator {ip}", elevator_msg(ip, x["elevator"]))
        if not over:
            if shown:
                lab.job.log(f"{dom}: vSAN cache destaged, starting {what}")
            return
        if time.time() >= end:
            lab.job.add_error(f"vsan {dom} pacing", f"started {what} with cache backlog {_fmt(over)} after {PACE_MIN} min")
            return
        if over != shown:
            lab.job.step(f"{dom}: pacing, waiting for the vSAN cache to destage before {what}: {_fmt(over)}")
            shown = over
        time.sleep(30)


def post_start(lab, dom, gap_s=300):
    """End of a start: two readings gap_s apart. A resync that moves is fine (expected after recover)."""
    a = domain(lab, dom)
    if a.get("off"):
        return []
    lab.job.step(f"{dom}: checking vSAN after the start ({round(gap_s / 60)} min between two readings)")
    time.sleep(gap_s)
    b = domain(lab, dom)
    out = problems(b, BACKLOG_GATE_GB, resync_zero=False, reduced_ok=True)
    if "resync_gb" in a and "resync_gb" in b and b["resync_gb"] > 0 and a["resync_gb"] - b["resync_gb"] < 0.5:
        out.append(f"resync not moving: {a['resync_gb']} -> {b['resync_gb']} GB in {round(gap_s / 60)} min")
    return out


# ---------------------------------------------------------------- park / unpark (KB 322144)
def resync_done(lab, dom):
    r = resync(lab, dom)
    return r is not None and r[0] == 0


def park(lab, dom, rec):
    """KB 322144 steps 6-11, with every VM of the cluster (vCenter included) already off: resync done, ignore
    cluster member list updates, prepare, maintenance mode (no data migration), cache destaged, power off."""
    hosts, ds = lab.hosts(dom), rec["domains"][dom]
    vsan_on = lab.D(dom).get("cluster", {}).get("vsan", True)
    lab.job.step(f"{dom}: preparing the hosts for power-off" + (" (vSAN)" if vsan_on else ""))
    for ip in hosts:
        lab.gh(ip, "host.service", "start", "TSM-SSH")
    for _ in range(3):   # a crash-looping vSphere pod can power itself back on: stop what came back
        left = [v for ip in hosts for v in lab.host_vms(ip) if v["state"] == "poweredOn"]
        if not left:
            break
        lab.job.step(f"{dom}: {len(left)} VM(s) came back on, stopping them again: {', '.join(v['name'] for v in left)[:150]}")
        lab.stop_vms(left, 600)
        time.sleep(20)
    left = [v["name"] for ip in hosts for v in lab.host_vms(ip) if v["state"] == "poweredOn"]
    if left:
        raise RuntimeError(f"{dom}: still running, not preparing the hosts: {left}")
    if vsan_on:
        lab.wait_for(f"{dom} vSAN resync to finish", lambda: resync_done(lab, dom), 1800, 30)
        for ip in hosts:
            lab.host_ssh(ip, "esxcfg-advcfg -s 1 /VSAN/IgnoreClusterMemberListUpdates")
        ds["ignore_set"] = True
        lab.save_record(rec)
        if not ds.get("prepared"):   # prepare runs once: a second run overwrites its saved vSAN network backup
            out = lab.host_ssh(hosts[0], f"{HELPER} prepare", timeout=1800)
            if "Cluster preparation is done" not in out:
                raise RuntimeError(f"{dom}: reboot_helper prepare did not finish: {out[-300:]}")
            ds["prepared"] = True
            lab.save_record(rec)
    for ip in hosts:
        lab.host_ssh(ip, "esxcli system maintenanceMode set -e true -m noAction", timeout=600)
    if vsan_on:
        lab.job.step(f"{dom}: checking the vSAN cache is destaged before power-off")
        over = wait_backlog(lab, dom)
        if over:
            msg = (f"{dom}: vSAN cache not destaged after {DRAIN_MIN} min, hosts NOT powered off (they stay in maintenance "
                   f"mode; run the shutdown again later): {_fmt(over)}")
            lab.job.add_error(f"vsan {dom}", msg)
            raise RuntimeError(msg)
    lab.job.step(f"{dom}: powering off hosts")
    for ip in hosts:
        lab.host_ssh(ip, "esxcli system shutdown poweroff -d 10 -r holodeck-startup-shutdown")
    for name in lab.outer_names(dom):
        lab.wait_for(f"{name} to power off", lambda: (lab.outer_vm(name) or {}).get("state") == "poweredOff", 900, 15)


def unpark(lab, dom, rec, exit_mm):
    """KB 322144 steps 12-16. Hosts were powered on by the caller."""
    hosts, ds = lab.hosts(dom), rec["domains"][dom]
    lab.job.step(f"{dom}: waiting for the hosts")
    for ip in hosts:
        lab.wait_for(f"{ip} to answer", lambda: lab.gh(ip, "about", timeout=20) is not None, 1500, 15)
    if not (ds.get("prepared") or ds.get("ignore_set")):
        exit_mm(dom)
        return
    for ip in hosts:
        lab.gh(ip, "host.service", "start", "TSM-SSH")
    if ds.get("prepared"):
        exit_mm(dom)
        lab.job.step(f"{dom}: recovering vSAN (reboot_helper recover)")
        time.sleep(120)   # recover stops on time drift and is meant to run once: let NTP and vSAN settle first
        for attempt in range(1, 4):
            out = lab.host_ssh(hosts[0], f"{HELPER} recover", timeout=1800)
            if "completed successfully" in out:
                break
            # objects still resyncing make recover end "Recovery is not ready ... Timeout"; a rerun only re-checks
            if attempt == 3 or not re.search(r"Recovery is not ready|Timeout, please try again", out):
                raise RuntimeError(f"{dom}: reboot_helper recover did not finish, run it by hand once the cause is fixed: {out[-300:]}")
            lab.job.step(f"{dom}: vSAN restored, waiting for the resync before recover checks again ({attempt})")
            lab.wait_for(f"{dom} vSAN resync to finish", lambda: resync_done(lab, dom), 7200, 60)
            time.sleep(30)
        ds["prepared"] = False
        lab.save_record(rec)
    for ip in hosts:
        lab.host_ssh(ip, "esxcfg-advcfg -s 0 /VSAN/IgnoreClusterMemberListUpdates")
    ds["ignore_set"] = False
    lab.save_record(rec)


# ---------------------------------------------------------------- object repair timer (needs pyVmomi)
def have_pyvmomi():
    try:
        import pyVmomi  # noqa: F401
        return True
    except ImportError:
        return False


def vim_si(lab, dom):
    from pyVim.connect import SmartConnect
    u, p = lab.vc_admin(dom)
    return SmartConnect(host=lab.vc_ip(dom), user=u, pwd=p, sslContext=ssl._create_unverified_context())


def vim_cluster(si, name=None):
    from pyVmomi import vim
    cls = si.content.viewManager.CreateContainerView(si.content.rootFolder, [vim.ClusterComputeResource], True).view
    if name:
        hit = [c for c in cls if c.name == name]
        if not hit:
            raise RuntimeError(f"cluster {name!r} not found on this vCenter")
        return hit[0]
    if len(cls) != 1:
        raise RuntimeError(f"{len(cls)} clusters on this vCenter and no cluster name in the inventory: run discover")
    return cls[0]


def repair_timer(lab, dom, minutes=None):
    """Read, or with minutes set, the cluster's vSAN object repair timer; returns the value before the call."""
    from pyVim.connect import Disconnect
    from pyVim.task import WaitForTask
    from pyVmomi import SoapStubAdapter, VmomiSupport, vim
    si = vim_si(lab, dom)
    try:
        stub = SoapStubAdapter(host=lab.vc_ip(dom), port=443, path="/vsanHealth", version=VmomiSupport.newestVersions.Get("vsan"),
                               sslContext=ssl._create_unverified_context())
        stub.cookie = si._stub.cookie
        ccs = vim.cluster.VsanVcClusterConfigSystem("vsan-cluster-config-system", stub)
        cl = vim_cluster(si, lab.D(dom).get("cluster", {}).get("name"))
        ext = ccs.VsanClusterGetConfig(cluster=cl).extendedConfig
        cur = ext.objectRepairTimer if ext else None
        if cur is not None and minutes is not None and minutes != cur:
            t = ccs.VsanClusterReconfig(cl, vim.vsan.ReconfigSpec(extendedConfig=vim.vsan.VsanExtendedConfig(objectRepairTimer=minutes)))
            WaitForTask(vim.Task(t._moId, si._stub))
        return cur
    finally:
        Disconnect(si)


# ---------------------------------------------------------------- vSAN Shutdown / Restart Cluster (needs pyVmomi)
# VCF 9.1 documents the vSphere Client "vSAN > Shutdown cluster" wizard for the management domain and for a workload
# domain without vSphere Supervisor, and "vSAN > Restart cluster" at start. These call the same API the wizard uses:
# VsanClusterPowerSystem.PerformClusterPowerAction (vSAN Management SDK).
POWER_OFF, POWER_ON = "clusterPoweredOff", "clusterPoweredOn"


def method(lab, dom):
    """'wizard' or 'manual' for this domain. documented (default): a workload domain with vSphere Supervisor is
    'manual' (VCF 9.1 "Shut Down vSAN and the ESX Hosts in a Workload Domain with vSphere Supervisor": reboot_helper.py);
    the management domain and other workload domains are 'wizard'. behaviour.vsan_method = manual forces reboot_helper
    everywhere; a cluster without vSAN, or no pyVmomi, is always 'manual'."""
    if not lab.D(dom).get("cluster", {}).get("vsan", True):
        return "manual"
    want = (lab.b.get("vsan_method") or "documented").lower()
    if want == "manual" or not have_pyvmomi():
        return "manual"
    if want == "wizard":
        return "wizard"
    return "manual" if lab.has_supervisor(dom) and dom != lab.mgmt() else "wizard"


def _power_system(lab, dom):
    from pyVmomi import SoapStubAdapter, VmomiSupport, vim
    si = vim_si(lab, dom)
    stub = SoapStubAdapter(host=lab.vc_ip(dom), port=443, path="/vsanHealth", version=VmomiSupport.newestVersions.Get("vsan"),
                           sslContext=ssl._create_unverified_context())
    stub.cookie = si._stub.cookie
    return si, vim.cluster.VsanClusterPowerSystem("vsan-cluster-power-system", stub), \
        vim_cluster(si, lab.D(dom).get("cluster", {}).get("name"))


# the order a vSAN Restart Cluster goes through (QueryClusterPowerContext.orderedClusterPowerStatus, vSAN 9.1); the steps
# up to VC_ON are done by the ESX host that orchestrates the restart, the rest by the vCenter
ORDER = ["clusterPoweredOff", "hostsOutOfMM", "vsanDOMPauseAllCCPsUnset", "vsanMemberShipUpdateEnabled",
         "hostsInfraVMsPoweredon", "vcVMPoweredOn", "haEnabled", "supportedVMsPoweredOn", "clusterPoweredOn"]
VC_ON = "vcVMPoweredOn"


def power_status(lab, dom):
    """The cluster's current vSAN power status (clusterPoweredOn, clusterPoweredOff, vcVMPoweredOn, ...)."""
    from pyVim.connect import Disconnect
    si, ps, cl = _power_system(lab, dom)
    try:
        return ps.QueryClusterPowerContext(cl).currentClusterPowerStatus
    finally:
        Disconnect(si)


def _sweep(lab, dom, keep, rounds=3):
    """Stop every VM still on in the domain except keep (names): a runtime's Cluster API can create a node after the
    shutdown recorded what ran (2026-12-01: vsp-01a-v5l62, 11 min after the runtime's own shutdown), and a crash-looping
    vSphere pod can power itself back on. Returns the names still on (besides keep)."""
    left = []
    for _ in range(rounds):
        left = [v for ip in lab.hosts(dom) for v in lab.host_vms(ip) if v["state"] == "poweredOn" and v["name"] not in keep]
        if not left:
            return []
        lab.job.step(f"{dom}: {len(left)} VM(s) still on before the vSAN shutdown, stopping them: "
                     + ", ".join(v["name"] for v in left)[:180])
        try:
            lab.stop_vms(left, 600)
        except Exception as e:
            lab.job.log(f"{dom}: stopping them: {str(e)[-150:]}")
        time.sleep(20)
    return [v["name"] for ip in lab.hosts(dom) for v in lab.host_vms(ip) if v["state"] == "poweredOn" and v["name"] not in keep]


def wizard_off(lab, dom, rec, infra=()):
    """VCF 9.1 "Shut Down vSAN and the ESX Hosts": the vSAN Shutdown Cluster wizard, through its API. Every VM except
    the infrastructure VMs (infra: names; the management vCenter when it runs on this cluster) is off first (_sweep).
    The wizard stops vSAN and the hosts, and a vCenter on the cluster; while that vCenter still answers, its power
    status is watched: a refusal ("Found VMs not powered off") is cleared and the wizard runs again (twice at most).
    Then the hosts are watched on the outer target."""
    from pyVim.connect import Disconnect
    from pyVim.task import WaitForTask
    from pyVmomi import vim
    ds = rec["domains"][dom]
    lab.wait_for(f"{dom} vSAN resync to finish", lambda: resync_done(lab, dom), 1800, 30)
    for attempt in (1, 2, 3):
        still = _sweep(lab, dom, set(infra))
        if still:
            raise RuntimeError(f"{dom}: not running the vSAN shutdown, still on: {', '.join(still)[:200]} (shut them down, "
                               "then run the shutdown again)")
        si, ps, cl = _power_system(lab, dom)
        try:
            c0 = ps.QueryClusterPowerContext(cl)
            before = (c0.currentClusterPowerStatus, c0.lastErrorMessage.message if c0.lastErrorMessage else None)
            vms = [v for v in si.content.viewManager.CreateContainerView(cl, [vim.VirtualMachine], True).view if v.name in set(infra)]
            lab.job.step(f"{dom}: vSAN Shutdown Cluster (as the vSphere Client wizard does)"
                         + (f"; it also shuts down {', '.join(v.name for v in vms)}" if vms else "")
                         + (f" (try {attempt})" if attempt > 1 else ""))
            spec = vim.cluster.PerformClusterPowerActionSpec(targetPowerStatus=POWER_OFF,
                                                             powerOffReason="holodeck-startup-shutdown: lab shutdown")
            if vms:
                spec.infraVMs = vms
            t = ps.PerformClusterPowerAction(cl, spec)
            ds["wizard_off"] = True
            lab.save_record(rec)
            if not vms:
                WaitForTask(vim.Task(t._moId, si._stub))
        finally:
            try:
                Disconnect(si)
            except Exception:
                pass   # the vCenter may already be going down
        # while the domain's vCenter answers, a refusal shows in the power context (it does not wait for the hosts)
        refused, end, seen = None, time.time() + 900, []
        time.sleep(30)
        while time.time() < end and lab.sdk_up(lab.vc_ip(dom)):
            try:
                si, ps, cl = _power_system(lab, dom)
                try:
                    c = ps.QueryClusterPowerContext(cl)
                finally:
                    Disconnect(si)
            except Exception:
                break   # the vCenter is going down: the wizard is doing its job
            err = c.lastErrorMessage.message if c.lastErrorMessage else None
            now = (c.currentClusterPowerStatus, err)
            seen = (seen + [now])[-3:]
            # refused: an error, no task running, the status still for three readings, and not just the state from
            # before this submit (an old error can stay in the context while the wizard works)
            if err and not c.trackingTask and now[0] != POWER_OFF and len(seen) == 3 and len(set(seen)) == 1 \
                    and (now != before or attempt == 1):
                refused = f"{err} (status {now[0]})"
                break
            time.sleep(30)
        if not refused:
            break
        lab.job.log(f"{dom}: vSAN Shutdown Cluster stopped: {refused}")
        if attempt == 3:
            raise RuntimeError(f"{dom}: vSAN Shutdown Cluster refused three times: {refused}")
    for name in lab.outer_names(dom):
        lab.wait_for(f"{name} to power off", lambda: (lab.outer_vm(name) or {}).get("state") == "poweredOff", 3600, 20)


def _not_ready(e):
    """vSAN health service on the vCenter not up yet (it starts minutes after the vCenter API answers)."""
    m = str(getattr(e, "msg", "") or e)
    return any(x in m for x in ("503", "Service Unavailable", "Connection refused", "timed out", "RemoteDisconnected",
                                "Connection reset", "vsanHealth"))


def wait_power_api(lab, dom, minutes=20):
    """Wait until the vCenter's vSAN health service answers QueryClusterPowerContext; returns the power status."""
    end, last = time.time() + minutes * 60, ""
    while time.time() < end:
        try:
            return power_status(lab, dom)
        except Exception as e:
            last = str(getattr(e, "msg", "") or e)[-120:]
            if not _not_ready(e):
                raise
        time.sleep(30)
    raise RuntimeError(f"{dom}: vSAN health service on the vCenter not answering after {minutes} min ({last})")


def wizard_on(lab, dom, rec, ensure_ha=None):
    """VCF 9.1 "Restart the vSAN cluster": hosts are on and the domain's vCenter answers. First waits for the vCenter's
    vSAN health service (2026-12-01: the restart sent right after the vCenter API answered got 503). A not-ready
    answer is retried, it is not a failure. A real failure: 2026-10-09 on a Holodeck lab the restart ended "Wait for
    HA enable failed" and left the cluster disabled (EAM, DRS refused): then the HA agents are reconfigured
    (ensure_ha) and the restart is run once more."""
    from pyVim.connect import Disconnect
    from pyVim.task import WaitForTask
    from pyVmomi import vim
    ds = rec["domains"][dom]
    lab.job.step(f"{dom}: waiting for the vSAN health service on the vCenter")
    status = wait_power_api(lab, dom)
    lab.job.log(f"{dom}: vSAN cluster power status: {status}")
    if status == POWER_ON:
        ds["wizard_off"] = False
        lab.save_record(rec)
        return True
    # 2026-12-01, management domain: the orchestrating host brought the hosts out of maintenance mode, turned vSAN
    # member updates back on and started the vCenter, but recorded only vsanMemberShipUpdateEnabled. Restart Cluster
    # then fails at once ("General vSAN error", lastErrorMessage "Invalid toAchievePowerStatus"), also after the status
    # is set back to clusterPoweredOff. The vCenter answers (this call goes through it), so its step is done: record
    # vcVMPoweredOn, and Restart Cluster does the rest (HA, VMs, clusterPoweredOn).
    if status in ORDER and 0 < ORDER.index(status) < ORDER.index(VC_ON):
        lab.job.log(f"{dom}: the host-side restart steps stopped at {status} with the vCenter running: recording {VC_ON}")
        si, ps, cl = _power_system(lab, dom)
        try:
            ps.UpdateClusterPowerStatus(cl, VC_ON)
        finally:
            Disconnect(si)
    failures, end = 0, time.time() + 30 * 60
    while True:
        lab.job.step(f"{dom}: vSAN Restart Cluster" + (" (second try)" if failures else ""))
        si = None
        try:
            si, ps, cl = _power_system(lab, dom)
            t = ps.PerformClusterPowerAction(cl, vim.cluster.PerformClusterPowerActionSpec(targetPowerStatus=POWER_ON))
            WaitForTask(vim.Task(t._moId, si._stub))
            ds["wizard_off"] = False
            lab.save_record(rec)
            lab.job.log(f"{dom}: vSAN cluster restarted")
            return True
        except Exception as e:
            msg = str(getattr(e, "msg", "") or e)[-200:]
            if _not_ready(e) and time.time() < end:
                lab.job.log(f"{dom}: vSAN Restart Cluster: the vCenter is not ready yet ({msg}), retrying in 60 s")
                time.sleep(60)
                continue
            failures += 1
            lab.job.log(f"{dom}: vSAN Restart Cluster failed ({msg})")
            if failures == 2:
                lab.job.add_error(f"vsan {dom} restart", f"Restart Cluster failed twice ({msg}); in the vSphere Client: "
                                                         "cluster > vSAN > Restart cluster, after HA is healthy")
                return False
            if ensure_ha:
                try:
                    ensure_ha()
                except Exception as e2:
                    lab.job.log(f"{dom}: HA check before the second restart failed ({str(e2)[-120:]})")
            try:
                cur = ps.QueryClusterPowerContext(cl).currentClusterPowerStatus
                if cur in ORDER and ORDER.index(cur) < ORDER.index(VC_ON):
                    ps.UpdateClusterPowerStatus(cl, VC_ON)   # see above: the vCenter is up
            except Exception:
                pass
            time.sleep(30)
        finally:
            if si is not None:
                try:
                    Disconnect(si)
                except Exception:
                    pass


def repair_timer_raise(lab, doms):
    want = int(lab.b.get("vsan_repair_minutes") or 1440)
    rec = lab.load("vsan-repair.json", {}) or {}
    if not have_pyvmomi():
        lab.job.log("vSAN object repair timer not raised: pyVmomi is not installed")
        return
    for dom in doms:
        if dom in rec or not lab.D(dom).get("cluster", {}).get("vsan", True) or lab.hosts_off(dom) or not lab.sdk_up(lab.vc_ip(dom)):
            continue
        try:
            cur = repair_timer(lab, dom)
            if cur is None or cur >= want:
                continue
            repair_timer(lab, dom, want)
            rec[dom] = cur
            lab.save("vsan-repair.json", rec)
            lab.job.log(f"{dom}: vSAN object repair timer {cur} -> {want} min for the outage")
        except Exception as e:
            lab.job.log(f"{dom}: vSAN object repair timer not raised ({str(e)[-150:]})")


def repair_timer_restore(lab, doms):
    rec = lab.load("vsan-repair.json", {}) or {}
    for dom in [d for d in doms if d in rec]:
        try:
            repair_timer(lab, dom, rec[dom])
            lab.job.log(f"{dom}: vSAN object repair timer back to {rec[dom]} min")
            del rec[dom]
            lab.save("vsan-repair.json", rec)
        except Exception as e:
            lab.job.add_error(f"vsan {dom} repair timer", f"could not be set back to {rec[dom]} min ({str(e)[-120:]})")
