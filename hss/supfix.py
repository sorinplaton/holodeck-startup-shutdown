"""`supervisor-fix <domain>`: diagnose a vSphere Supervisor that did not come back, and repair it with the steps the
start uses. Read-only unless --execute; the steps that restart something also need --allow-repairs.

Every check is a fault seen on a Holodeck lab (see docs/lessons-learned.md):

  prerequisites  vCenter API, the domain's NSX Manager STABLE, its edges / VNAs powered on. Without them a repair
                 cannot work: the tool stops and says what to start first.
  wcp            the Workload Control Plane service must run (a shutdown or a held start can leave it stopped)
  host tasks     HostPowerMode::maintenance / wcp entermm tasks hanging: vCenter counts the hosts as not active
  HA agents      HA enabled with no agents: admission control refuses the control plane power-on
  NSX ports      powered-off VMs on NSX segments whose host never got their port (hosts booted before NSX)
  control plane  powered on by EAM; never by hand (it would not get its key)
  CP adapters    control plane VM with a disconnected NSX adapter: config ERROR "Failed to reconcile ifaces"
  VKS adapters   running VKS nodes with a disconnected NSX adapter
  status         config RUNNING / kubernetes READY; "Kubelet stopped posting node status" = spherelet on the hosts
  VKS record     clusters a shutdown paused or nodes it cordoned that were never reactivated
"""
import json

from . import health, nsx, vks
from .lab import Refused

# The fixes, in the order a repair applies them: id -> (what it does, needs --allow-repairs for part of it)
FIXES = {
    "tasks": ("cancel hanging host maintenance-mode tasks (vpxd restart if they cannot be cancelled)", True),
    "ha": ("HA off/on, then Reconfigure for vSphere HA per host", False),
    "ports": ("vim-cmd vmsvc/reload on powered-off NSX-backed VMs, so they get their NSX port", False),
    "wcp": ("start the wcp service (vmon-cli -r wcp)", False),
    "cp": ("wait for EAM to power the control plane on; wcp restart and HA off/on if it stays off", False),
    "cp-nics": ("control plane NSX adapter: wcp stop, guest shutdown, reload, wcp start", True),
    "status": ("wait for config RUNNING / kubernetes READY; spherelet restart if nodes stopped posting status", True),
    "vks-nics": ("VKS node NSX adapters: reload on the host, then connect", False),
    "vks": ("unpause and uncordon the VKS clusters a shutdown changed", False),
}
# checks of diagnose() -> the fix that addresses them
CHECK_FIX = {"host maintenance tasks": "tasks", "HA agents": "ha", "NSX ports of powered-off VMs": "ports",
             "wcp service": "wcp", "control plane VM": "cp", "control plane NSX adapters": "cp-nics",
             "Supervisor status": "status", "VKS node NSX adapters": "vks-nics", "VKS clusters": "vks"}


def parse_fixes(values):
    """['ha,wcp', 'cp'] -> ['ha', 'wcp', 'cp'] in repair order; 'all' selects every fix. Raises ValueError."""
    ids = [x.strip() for v in values or [] for x in v.split(",") if x.strip()]
    if "all" in ids:
        return list(FIXES)
    bad = [x for x in ids if x not in FIXES]
    if bad:
        raise ValueError(f"unknown fix {', '.join(bad)}; choose from: {', '.join(FIXES)}, all")
    return [k for k in FIXES if k in ids]


def suggested(rows):
    """The fixes the diagnosis calls for. A fix that changes the Supervisor is followed by the wait for it."""
    ids = {CHECK_FIX[r["check"]] for r in rows if r["status"] in ("bad", "warn") and r["check"] in CHECK_FIX}
    if ids & {"tasks", "ha", "wcp", "cp", "cp-nics"}:
        ids |= {"cp", "status"}
    elif "ports" in ids:
        ids.discard("ports")   # VMs that are simply off: their ports matter only when wcp or the control plane starts
    return [k for k in FIXES if k in ids]


def _row(check, status, detail="", fix=""):
    return {"check": check, "status": status, "detail": str(detail)[:300], "fix": fix, "fix_id": CHECK_FIX.get(check)}


def wcp_state(p, dom):
    """STARTED, STOPPED, unknown, or 'no root shell' when the vCenter root login fails (wrong password or locked)."""
    try:
        out = p.lab.vc_shell(dom, "vmon-cli -s wcp | grep RunState")
        return "STARTED" if "STARTED" in out else "STOPPED" if "STOPPED" in out else "unknown"
    except Exception as e:
        return "no root shell" if "prompt" in str(e) else "unknown"


def edge_states(lab, dom):
    """{edge / VNA of the domain (inventory): power state or None}, wherever it is registered."""
    host = next(iter(lab.all_host_ips()), None)
    return {e["name"]: (lab.locate(e["name"], host)[1] if host else None) for e in lab.D(dom).get("edges") or []}


def edges_off(lab, dom):
    """(all of them off, ['name (state)' of those off])"""
    st = edge_states(lab, dom)
    off = [f"{n} ({s or 'not found'})" for n, s in st.items() if s != "poweredOn"]
    return bool(st) and len(off) == len(st), off


def diagnose(p, dom):
    """[{check, status: ok|warn|bad|block|info, detail, fix}] — reads only."""
    lab, rows = p.lab, []
    if not lab.has_supervisor(dom):
        return [_row("Supervisor", "info", f"{dom} has no Supervisor in the inventory (run discover if that is wrong)")]
    vc = lab.vc_ip(dom)
    if not lab.sdk_up(vc):
        return [_row("vCenter", "block", f"{vc} API does not answer", "start the domain's vCenter first")]
    rows.append(_row("vCenter", "ok", "API answers"))
    nodes = (lab.D(dom).get("nsx") or {}).get("nodes") or []
    if not nodes:   # an NSX Manager shared with another domain: check that one
        nodes = [n for d in lab.inv["domains"] for n in (d.get("nsx") or {}).get("nodes") or []
                 if (d.get("nsx") or {}).get("vip_fqdn") == (lab.D(dom).get("nsx") or {}).get("vip_fqdn")]
    for n in nodes:
        st = nsx.cluster_status(lab, dom, n["ip"]) if n.get("ip") else "no address"
        rows.append(_row(f"NSX {n.get('vm') or n['fqdn']}", "ok" if st == "STABLE" else "block", st,
                         "" if st == "STABLE" else "wait for NSX STABLE (or check it with nsx-corfu)"))
    none_on, off = edges_off(lab, dom)
    if none_on:
        rows.append(_row("NSX edges / VNAs", "block", ", ".join(off), "power the edges on first"))
    else:
        rows.append(_row("NSX edges / VNAs", "info" if off else "ok",
                         f"some on; off (not used now?): {', '.join(off)}" if off else "all powered on"))
    w = wcp_state(p, dom)
    if w == "no root shell":
        rows.append(_row("vCenter root shell", "block", "root login failed: wrong password in the passwords file(s), or "
                         "root locked after failed logins (on VCF 9.1 it stays locked)", "fix the password (a second passwords file), or "
                         "clear the lock: see docs/lessons-learned.md"))
    else:
        rows.append(_row("wcp service", "ok" if w == "STARTED" else "bad", w, "" if w == "STARTED" else "start wcp (vmon-cli -r wcp)"))
    try:
        stuck = p.stuck_host_tasks(dom, 300)
        rows.append(_row("host maintenance tasks", "bad" if stuck else "ok", stuck or "none hanging",
                         "cancel; vpxd restart if not cancellable (repair)" if stuck else ""))
    except Exception as e:
        rows.append(_row("host maintenance tasks", "info", f"not readable ({str(e)[-80:]})"))
    try:
        cl = p.clusters([dom])[dom]
        ha = p.ha_states(dom, cl)
        good = all(x in ("master", "connectedToMaster") for x in ha)
        rows.append(_row("HA agents", "ok" if good else "bad", ", ".join(str(x) for x in ha),
                         "" if good else "HA off/on, then Reconfigure for vSphere HA per host"))
    except Exception as e:
        rows.append(_row("HA agents", "info", f"not readable ({str(e)[-80:]})"))
    try:
        vms = p.nsx_nic_vms(dom)
        offn = [v["name"] for v in vms if not v["on"]]
        rows.append(_row("NSX ports of powered-off VMs", "warn" if offn else "ok",
                         f"{len(offn)} VM(s): {', '.join(offn)[:150]}" if offn else "none powered off",
                         "vim-cmd vmsvc/reload on their hosts before they power on" if offn else ""))
        cp = [v for v in vms if v["name"].startswith("SupervisorControlPlaneVM")]
        cp_on = [v for v in cp if v["on"]]
        rows.append(_row("control plane VM", "ok" if cp and len(cp_on) == len(cp) else "bad",
                         f"{len(cp_on)}/{len(cp)} powered on", "" if cp and len(cp_on) == len(cp) else
                         "let EAM power it on: wcp restart, HA off/on (never by hand)"))
        down = {v["name"]: v["down"] for v in cp_on if v["down"]}
        rows.append(_row("control plane NSX adapters", "bad" if down else "ok",
                         "; ".join(f"{n}: {', '.join(a)}" for n, a in down.items()) or "connected",
                         "stop wcp, guest shutdown, reload, start wcp (repair)" if down else ""))
        nd = {v["name"]: v["down"] for v in vms if v["on"] and v["down"] and not v["name"].startswith("SupervisorControlPlaneVM")}
        rows.append(_row("VKS node NSX adapters", "bad" if nd else "ok", ", ".join(nd)[:200] or "connected",
                         "reload on the host, then connect the adapter" if nd else ""))
    except Exception as e:
        rows.append(_row("NSX adapters", "info", f"not readable ({str(e)[-80:]})"))
    try:
        waiting = p.cp_without_keys(dom)
        gap = p.catalog_gap(dom) if waiting else None
        rows.append(_row("control plane key", "block" if gap else "bad" if waiting else "ok",
                         (f"{', '.join(waiting)} waiting for its key" + (f"; Supervisor {gap} not in the vCenter catalog" if gap else ""))
                         if waiting else "kubelet running",
                         "no restart fixes it: the vCenter was upgraded without the Supervisor; upgrade the Supervisor "
                         "(needs its API) or rebuild it, see docs/lessons-learned.md" if gap else
                         "wcp has not handed over the key: check wcpsvc.log on the vCenter" if waiting else ""))
    except Exception as e:
        rows.append(_row("control plane key", "info", f"not readable ({str(e)[-80:]})"))
    try:
        s = health.supervisor_status(lab, dom)
        if s:
            cs, ks, msgs = s
            ok = (cs, ks) == ("RUNNING", "READY")
            kubelet = any("Kubelet stopped posting" in m for m in msgs)
            rows.append(_row("Supervisor status", "ok" if ok else "bad", f"config {cs}, kubernetes {ks}" +
                             (f": {'; '.join(msgs)[:180]}" if msgs and not ok else ""),
                             "spherelet restart on the hosts (repair)" if kubelet else "" if ok else "follows from the fixes above"))
    except Exception as e:
        rows.append(_row("Supervisor status", "info", f"not readable ({str(e)[-80:]})"))
    try:
        pl = p.sup_placement(dom)
        if pl["warn"]:
            for w in pl["warn"]:
                rows.append(_row("control plane placement", "warn", w, "more CPU for that nested host, or fewer VMs on it"))
        elif pl["vms"]:
            rows.append(_row("control plane placement", "ok", "; ".join(
                f"{x['name']} on {x['host']}, host CPU {x['host_cpu_pct']}%, ready {x['ready_pct']}%" for x in pl["vms"])))
    except Exception as e:
        rows.append(_row("control plane placement", "info", f"not readable ({str(e)[-80:]})"))
    pend = vks.pending(lab, dom)
    if pend:
        rows.append(_row("VKS clusters", "bad", "; ".join(f"{c['ns']}/{c['name']}" + (" paused" if c["paused"] else "") +
                                                       (f" {len(c['cordoned'])} cordoned" if c["cordoned"] else "") for c in pend["clusters"]),
                         "unpause and uncordon what the shutdown changed"))
    return rows


def repair(p, dom, fixes=None):
    """Apply the chosen fixes (ids of FIXES; None = what the diagnosis calls for) in the start's order.
    The disruptive part of a fix follows allow_repairs: without it the job records the command instead."""
    lab, job = p.lab, p.job
    rows = diagnose(p, dom)
    blocks = [r for r in rows if r["status"] == "block"]
    if blocks:
        raise Refused(f"{dom}: not repairing, prerequisites missing: " + "; ".join(f"{r['check']}: {r['detail']}" for r in blocks))
    todo = suggested(rows) if fixes is None else [k for k in FIXES if k in fixes]
    if not todo:
        job.log(f"{dom}: " + ("Supervisor looks healthy, nothing to repair" if fixes is None else "no fix chosen"))
        return
    job.log(f"{dom}: applying fixes: {', '.join(todo)}")
    cl = p.clusters([dom])[dom]
    cp_ok = True
    for k in todo:
        if k == "tasks":
            p.clear_mm_tasks(dom)
        elif k == "ha":
            p.ensure_ha(dom, cl)
        elif k == "ports":
            p.nsx_ports_before_wcp(dom)
        elif k == "wcp":
            job.step(f"{dom}: starting the Supervisor service (wcp)")
            lab.vc_shell(dom, "vmon-cli -r wcp")
        elif k == "cp":
            cp_ok = bool(p.supervisor_cp_on(dom, cl))
        elif k == "cp-nics" and cp_ok:
            p.fix_supervisor_nics(dom)
        elif k == "status" and cp_ok:
            p.supervisor_ready(dom)
        elif k == "vks-nics":
            p.fix_nsx_nics(dom)
        elif k == "vks":
            p.vks_resume(dom, 900, final=True)
    left = [r for r in diagnose(p, dom) if r["status"] == "bad"]
    if left:
        job.add_error(f"{dom} Supervisor", "still not healthy: " + "; ".join(f"{r['check']}: {r['detail']}" for r in left)[:280])
    else:
        job.log(f"{dom}: Supervisor repaired: every check passes")


def print_rows(rows, out=print):
    mark = {"ok": "ok   ", "warn": "WARN ", "bad": "FAIL ", "block": "BLOCK", "info": "info "}
    for r in rows:
        out(f"{mark[r['status']]} {r['check']:30} {r['detail']}")
        if r["fix"]:
            out(f"{'':6}{'':30} -> {r['fix']}" + (f"  [--fix {r['fix_id']}]" if r.get("fix_id") else ""))


def print_fixes(out=print):
    for k, (what, rep) in FIXES.items():
        out(f"{k:9} {what}" + ("  (restart part needs --allow-repairs)" if rep else ""))
    out(f"{'all':9} every fix above, in this order")


def to_json(rows):
    return json.dumps(rows, indent=1)

