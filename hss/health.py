"""Functional health of the management appliances at the end of a start. Powered on is not enough (a vCenter ran for
hours with read-only filesystems: UI page 200, API 503), so each appliance is asked to do something real:

  vCenter          SDK answers and a REST login (POST /api/session) works
  Supervisor       namespace-management: config_status RUNNING, kubernetes_status READY
  NSX Manager      /api/v1/cluster/status overall_status STABLE
  VCF Operations   /casa/sysadmin/cluster/online_state = ONLINE
  SDDC Manager     a token from /v1/tokens and /v1/system answers
  VCF runtimes     (VCF management services, VCF Automation) a node serves the runtime API on port 5480: login,
                   /api/v1/components and /api/v1/system/inventory/nodes answer. After a power cut a runtime answered
                   the login and 404 on everything else while its Kubernetes was down (Broadcom KB 440862). No SSH:
                   a failed sudo on a runtime node locks the account.
  Runtime services every service of a runtime that answers (services.py): Running, its own health checks, the nodes'
                   conditions. A failing noncritical check is "warn": shown, never counted as down.

An appliance whose VM is powered off on purpose is "off", not "down".
"""
import base64
import json
import time

from . import nsx, runtime, services, util


def _basic(u, p):
    return {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}


def vc_session(lab, dom):
    u, p = lab.vc_admin(dom)
    s, b = util.http_status(f"https://{lab.vc_ip(dom)}/api/session", "POST", _basic(u, p))
    return (s, json.loads(b)) if s in (200, 201) else (s, None)


def supervisor_status(lab, dom, token=None):
    """(config_status, kubernetes_status, [messages]) of the domain's Supervisor, or None when there is none."""
    token = token or vc_session(lab, dom)[1]
    if not token:
        raise RuntimeError("vCenter REST login failed")
    h = {"vmware-api-session-id": token}
    base = f"https://{lab.vc_ip(dom)}/api/vcenter/namespace-management"
    cl = util.http(f"{base}/clusters", headers=h, timeout=30)
    if not cl:
        return None
    d = util.http(f"{base}/clusters/{cl[0]['cluster']}", headers=h, timeout=30)
    msgs = [str((m.get("details") or {}).get("default_message"))
            for m in (d.get("messages") or []) + (d.get("kubernetes_status_messages") or [])]
    return d.get("config_status"), d.get("kubernetes_status"), msgs


def check_all(lab, vks=False):
    """{appliance: {state: ok|down|off|unknown, detail}}; vks: also every VKS cluster of a RUNNING Supervisor"""
    pw = {}
    for ip in lab.all_host_ips():
        if not util.tcp_up(ip, 443, 2):
            continue
        try:
            for v in lab.host_vms(ip):
                if v["state"] == "poweredOn" or v["name"] not in pw:
                    pw[v["name"]] = v["state"]
        except Exception:
            continue
    out = {}

    def put(key, vm, fn):
        if vm and pw and pw.get(vm) != "poweredOn":
            out[key] = {"state": "off", "detail": "VM powered off" if vm in pw else "VM not found on a lab host that answers"}
            return
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = {"state": "unknown", "detail": f"check failed: {str(e)[-120:]}"}

    for dom in lab.domains():
        d = lab.D(dom)
        vcvm = d["vcenter"].get("vm")
        tok = {}

        def vc(dom=dom):
            if not lab.sdk_up(lab.vc_ip(dom)):
                return {"state": "down", "detail": "SDK not answering"}
            s, t = vc_session(lab, dom)
            if not t:
                return {"state": "down", "detail": f"SDK up, REST login HTTP {s}" + (" (read-only filesystem or services down?)" if s == 503 else "")}
            tok["t"] = t
            return {"state": "ok", "detail": "SDK and REST login"}
        put(f"vcenter {dom}", vcvm, vc)
        if lab.has_supervisor(dom):
            if out[f"vcenter {dom}"]["state"] == "off":
                out[f"supervisor {dom}"] = {"state": "off", "detail": "its vCenter is off"}
            elif not tok:
                out[f"supervisor {dom}"] = {"state": "unknown", "detail": "vCenter REST not available"}
            else:
                def sup(dom=dom):
                    s = supervisor_status(lab, dom, tok["t"])
                    if s is None:
                        return {"state": "off", "detail": "no Supervisor on this vCenter"}
                    return {"state": "ok" if s[:2] == ("RUNNING", "READY") else "down", "detail": f"config {s[0]}, kubernetes {s[1]}"}
                put(f"supervisor {dom}", None, sup)
        for n in (d.get("nsx") or {}).get("nodes") or []:
            if n.get("ip"):
                def chk(n=n, dom=dom):
                    st = nsx.cluster_status(lab, dom, n["ip"])
                    return {"state": "ok" if st == "STABLE" else "down", "detail": st[:120]}
                put(f"nsx {n['vm'] or n['fqdn']}", n.get("vm"), chk)
    ops = lab.inv.get("ops")
    if ops and ops.get("ip"):
        put("VCF Operations", ops.get("vm"), lambda: _ops(lab, ops))
    sd = lab.inv.get("sddc") or {}
    if sd.get("ip"):
        put("SDDC Manager", sd.get("vm"), lambda: _sddc(lab, sd))
    for r in lab.inv.get("runtimes") or []:
        try:
            out[f"runtime {r['name']}"] = runtime_health(lab, r, deep=vks)
        except Exception as e:
            out[f"runtime {r['name']}"] = {"state": "unknown", "detail": f"check failed: {str(e)[-120:]}"}
        if out[f"runtime {r['name']}"]["state"] == "ok":
            try:
                out.update(services.health_rows(lab, r))
            except Exception as e:
                out[f"{services.SERVICE_PREFIX}{r['name']}"] = {"state": "unknown", "detail": f"check failed: {str(e)[-120:]}"}
    if vks:
        for dom in lab.domains():
            if lab.has_supervisor(dom) and (out.get(f"supervisor {dom}") or {}).get("state") == "ok":
                out.update(vks_health(lab, dom))
    return out


RUNTIME_PREFIX = "runtime "
VKS_PREFIX = "vks "


def vks_health(lab, dom):
    """{"vks <ns>/<name>": {state, detail}} for every VKS cluster of the domain's Supervisor: ok when the cluster is
    Provisioned, not paused, and every node is Ready and not cordoned. Uses the vCenter root shell (one login)."""
    from . import power
    out = {}
    try:
        sup = power.Power(lab).sup(dom)
        cls = sup.clusters()
    except Exception as e:
        return {f"{VKS_PREFIX}{dom}": {"state": "unknown", "detail": f"VKS clusters not listed: {str(e)[-120:]}"}}
    for c in cls:
        key = f"{VKS_PREFIX}{c['ns']}/{c['name']}"
        why = []
        if c.get("phase") != "Provisioned":
            why.append(f"phase {c.get('phase')}")
        if c.get("paused"):
            why.append("paused")
        try:
            nodes = sup.node_health(c["ns"], c["name"])
            nr = [n for n, x in nodes.items() if not x["ready"]]
            co = [n for n, x in nodes.items() if x["cordoned"]]
            if nr:
                why.append(f"not Ready: {', '.join(nr)[:120]}")
            if co:
                why.append(f"cordoned: {', '.join(co)[:120]}")
            n = len(nodes)
        except Exception as e:
            why.append(str(e)[-100:])
            n = 0
        out[key] = {"state": "down" if why else "ok",
                    "detail": "; ".join(why) if why else f"Provisioned, {n} node(s) Ready, none cordoned"}
    return out


def runtime_health(lab, r, deep=False):
    """ok when one node of the runtime serves its API; off when no node VM is on. deep: also the recovery state over
    SSH (nodes Ready, none cordoned, no power-off marker): a runtime still recovering from its start cannot run its
    official shutdown (KB 440874), so a healthy-only shutdown waits for that."""
    ips = [ip for _, ip in lab.vm_ips(r["prefix"])]
    if not ips:
        return {"state": "off", "detail": "no node VM powered on"}
    pw = lab.creds.get(r["fqdn"], runtime.USER)[1]
    errs = []
    for ip in ips:
        if not util.tcp_up(ip, runtime.PORT, 3):
            errs.append(f"{ip}: port closed")
            continue
        try:
            a = runtime.Api(ip, pw).login()
        except Exception as e:
            errs.append(f"{ip}: login {str(e)[-40:]}")
            continue
        try:
            ver, nodes = a.version(), a.nodes()
        except Exception as e:
            errs.append(f"{ip}: {str(e)[-30:]}")
            continue
        detail = f"API on {ip}, version {ver or '?'}, {len(nodes)} node(s)"
        if deep:
            x = runtime.recovery(ips, pw, lab._ssh)
            why = runtime.recovering(x)
            if why:
                return {"state": "down", "detail": f"{detail}; still recovering: {why}"}
            detail += ", recovered (nodes Ready, none cordoned, no power-off marker)"
        return {"state": "ok", "detail": detail}
    return {"state": "down", "detail": (f"{len(ips)} node(s) on, none serves the runtime API: its Kubernetes is down "
                                        "(etcd crash-looping on the control plane: see docs/lessons-learned.md; nodes "
                                        "cordoned with the power-off marker: Broadcom KB 440862): " + "; ".join(errs))[:360]}


def ops_state(lab, ops=None):
    ops = ops or lab.inv.get("ops") or {}
    u, p = lab.creds.get(ops.get("fqdn") or "", "admin")
    s, b = util.http_status(f"https://{ops['ip']}/casa/sysadmin/cluster/online_state", headers={"Accept": "application/json", **_basic(u, p)})
    return json.loads(b).get("cluster_online_state_snapshot") if s == 200 else None


def _ops(lab, ops):
    st = ops_state(lab, ops)
    return {"state": "ok" if st == "ONLINE" else "down", "detail": f"cluster {st}"}


def sddc_token(lab, sd=None):
    sd = sd or lab.inv["sddc"]
    u, p = lab.creds.get(sd["fqdn"], "admin@local")
    s, b = util.http_status(f"https://{sd['ip']}/v1/tokens", "POST", {"Content-Type": "application/json"},
                            {"username": u, "password": p}, timeout=40)
    return json.loads(b).get("accessToken") if s == 200 else None


def _sddc(lab, sd):
    tok = sddc_token(lab, sd)
    if not tok:
        return {"state": "down", "detail": "token request failed"}
    s, _ = util.http_status(f"https://{sd['ip']}/v1/system", headers={"Authorization": "Bearer " + tok, "Accept": "application/json"})
    return {"state": "ok" if s == 200 else "down", "detail": "API answers" if s == 200 else f"/v1/system HTTP {s}"}


def down(res):
    return {n: x["detail"] for n, x in res.items() if x["state"] in ("down", "unknown")}


def warnings(res):
    return {n: x["detail"] for n, x in res.items() if x["state"] == "warn"}


def wait_ok(lab, minutes=15):
    end, last = time.time() + minutes * 60, None
    while True:   # runtimes recover 15-20 min after the start (KB 440862); runtime_after_start checks them
        bad = {n: d for n, d in down(check_all(lab)).items()
               if not n.startswith((RUNTIME_PREFIX, services.SERVICE_PREFIX))}
        if not bad or time.time() >= end:
            return bad
        if bad != last:
            lab.job.step("waiting for appliances to answer: " + "; ".join(f"{n} ({d[:50]})" for n, d in bad.items())[:220])
            last = bad
        time.sleep(60)
