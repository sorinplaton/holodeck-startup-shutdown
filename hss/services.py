"""Health of the services inside a VCF runtime (VCF management services, VCF Automation), read-only, through the
runtime's own API on port 5480 (the same login as its shutdown; no SSH):

  GET /api/v1/components               every service with its status (Running) and version
  GET /api/v1/system/health            the runtime's own health checks: ok, contiguousFailures, lastError and the
                                       labels component, group (group "noncritical" marks a check that does not stop
                                       the service) and type
  GET /api/v1/system/inventory/nodes   the nodes, with Ready and the problem conditions (KernelDeadlock, XfsShutdown,
                                       IOError, CperHardwareErrorFatal, Memory/Disk/PID pressure)

One row per service. A check belongs to the service named in its component label, else to the service its name starts
with; a check of the platform itself (component vsp, core or none) belongs to the vsp row. A row is
  down  the service is not Running, or one of its critical checks fails
  warn  only noncritical checks fail (shown, never blocks a shutdown or fails a start)
  ok    Running and every check passes
plus one "nodes" row: down when a node is not Ready or reports a problem condition.

lastError stays filled after a check recovers, so only checks with ok false count.
"""
from . import runtime, util

SERVICE_PREFIX = "service "
PLATFORM = "vsp"
NODE_PROBLEMS = ("KernelDeadlock", "XfsShutdown", "IOError", "CperHardwareErrorFatal", "MemoryPressure",
                 "DiskPressure", "PIDPressure")


def components(raw):
    return [{"name": c.get("name") or c.get("type"), "status": c.get("status"), "version": c.get("version")}
            for c in (raw or {}).get("components") or []]


def checks(raw):
    out = []
    for x in (raw or {}).get("checks") or []:
        lb = x.get("labels") or {}
        out.append({"name": x.get("name"), "ok": bool(x.get("ok")), "component": lb.get("component"),
                    "critical": lb.get("group") != "noncritical", "type": lb.get("type"),
                    "failures": x.get("contiguousFailures") or 0,
                    "error": "" if x.get("ok") else str(x.get("lastError") or "")[:300]})
    return out


def nodes(raw):
    out = []
    for n in (raw or {}).get("nodes") or []:
        st = n.get("status") or {}
        cond = {c.get("type"): c.get("status") for c in st.get("conditions") or []}
        ready = cond.get("Ready", "True" if st.get("ready") else "False") == "True"
        out.append({"name": n.get("name"), "role": n.get("type"), "ready": ready,
                    "problems": [t for t in NODE_PROBLEMS if cond.get(t) == "True"]})
    return out


def owner(check, names):
    """The service a check belongs to: its component label, else the longest service name its name starts with
    (vcf-fleet-lcm-db-health-check-... has no component label), else the platform."""
    c = check["component"]
    if c in names:
        return c
    pre = [n for n in names if (check["name"] or "").startswith(n + "-")]
    if pre:
        return max(pre, key=len)
    return PLATFORM if PLATFORM in names or not names else sorted(names)[0]


def rows(name, comps, chks, nds):
    """{"service <runtime>/<service>": {state, detail}} plus "service <runtime>/nodes"."""
    names = {c["name"] for c in comps}
    out = {}
    for c in sorted(comps, key=lambda c: (c["name"] != PLATFORM, c["name"])):
        mine = [k for k in chks if owner(k, names) == c["name"]]
        crit = [k for k in mine if not k["ok"] and k["critical"]]
        warn = [k for k in mine if not k["ok"] and not k["critical"]]
        why = []
        if c["status"] != "Running":
            why.append(f"status {c['status']}")
        why += [f"check {k['name']} failing ({k['failures']}x): {k['error'][:100]}" for k in crit]
        notes = [f"noncritical check {k['name']} failing ({k['failures']}x): {k['error'][:100]}" for k in warn]
        state = "down" if why else "warn" if notes else "ok"
        base = f"{c['status']}, {c['version'] or '?'}, {len(mine)} check(s)"
        out[f"{SERVICE_PREFIX}{name}/{c['name']}"] = {"state": state, "detail": "; ".join([base] + why + notes)[:400]}
    bad = [f"{n['name']} " + ("not Ready" if not n["ready"] else "") + ", ".join(n["problems"]) for n in nds
           if not n["ready"] or n["problems"]]
    out[f"{SERVICE_PREFIX}{name}/nodes"] = {
        "state": "down" if bad or not nds else "ok",
        "detail": ("; ".join(bad) if bad else f"{len(nds)} node(s) Ready, no problem condition" if nds
                   else "the runtime lists no node")[:400]}
    return out


def report(lab, r):
    """Everything the services command prints for one runtime: {name, tier, state, api, components, checks, nodes,
    rows}; state off when no node VM is on, down when no node serves the API."""
    base = {"name": r["name"], "tier": r.get("tier") or r["name"]}
    ips = [ip for _, ip in lab.vm_ips(r["prefix"])]
    if not ips:
        return {**base, "state": "off", "detail": "no node VM powered on", "rows": {}}
    pw = lab.creds.get(r["fqdn"], runtime.USER)[1]
    try:
        a = runtime.connect(ips, pw)
        comps = components(a.call("GET", "/api/v1/components"))
        chks = checks(a.call("GET", "/api/v1/system/health", timeout=60))
        nds = nodes(a.call("GET", "/api/v1/system/inventory/nodes"))
    except Exception as e:
        return {**base, "state": "down", "detail": "runtime API: " + util.redact(str(e)[-200:], [pw]), "rows": {}}
    rs = rows(r["name"], comps, chks, nds)
    states = {x["state"] for x in rs.values()}
    state = "down" if "down" in states else "warn" if "warn" in states else "ok"
    return {**base, "state": state, "api": a.ip, "components": comps, "checks": chks, "nodes": nds, "rows": rs,
            "detail": summary(comps, chks, nds)}


def summary(comps, chks, nds):
    run = sum(c["status"] == "Running" for c in comps)
    crit = sum(not k["ok"] and k["critical"] for k in chks)
    non = sum(not k["ok"] and not k["critical"] for k in chks)
    rdy = sum(n["ready"] and not n["problems"] for n in nds)
    return (f"{run}/{len(comps)} services Running, {len(chks) - crit - non}/{len(chks)} checks pass"
            f" ({crit} critical, {non} noncritical failing), {rdy}/{len(nds)} nodes healthy")


def health_rows(lab, r):
    """The rows health.check_all adds for a runtime whose API answers."""
    rep = report(lab, r)
    if rep["rows"]:
        return rep["rows"]
    return {} if rep["state"] == "off" else {f"{SERVICE_PREFIX}{r['name']}": {"state": rep["state"], "detail": rep["detail"]}}
