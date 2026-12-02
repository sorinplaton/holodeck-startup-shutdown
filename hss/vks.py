"""VKS clusters around a shutdown and a start: Broadcom's "Prepare the VKS clusters" and "Reactivate the VKS clusters"
steps of the VCF 9.1 procedure for a domain with a vSphere Supervisor.

Shutdown, per Supervisor:  1. cordon every node of every VKS cluster   2. stop wcp (done by the caller)
                           3. pause every VKS cluster (spec.paused = true)
Start, once the Supervisor runs again and the VM operator has powered the nodes on: unpause, then uncordon.

Broadcom's page uses the vcf CLI and a user login. Here the same kubectl calls run on a Supervisor control plane VM as
root (address and password from /usr/lib/vmware-wcp/decryptK8Pwd.py on the vCenter, never logged) and each VKS cluster
is reached with its <cluster>-kubeconfig secret, copied to a 0600 temp file that is always removed.

vks.json records, per domain, only what THIS shutdown changed: a cluster that was already paused stays paused, a node
that was already cordoned stays cordoned. An entry left after a start means something is still paused or cordoned
(`holodeck-startup-shutdown vks-resume <domain>` retries).
"""
import json
import re
import threading
import time

NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
KENV = "export KUBECONFIG=/etc/kubernetes/admin.conf; "
CLUSTER = "clusters.cluster.x-k8s.io"
STATE = "vks.json"
_LOCK = threading.Lock()   # the mgmt resume runs in a thread while a workload domain starts: one writer at a time


def access(shell):
    """(ip, password) of a Supervisor control plane VM; shell(cmd) runs cmd in the vCenter's root shell."""
    out = shell("/usr/lib/vmware-wcp/decryptK8Pwd.py")
    ip, pw = re.search(r"^IP:\s*(\S+)", out, re.M), re.search(r"^PWD:\s*(\S+)", out, re.M)
    if not (ip and pw):
        raise RuntimeError("the vCenter did not return a Supervisor address and password")
    return ip.group(1), pw.group(1)


class Sup:
    def __init__(self, ip, pw, ssh):
        self.ip, self.pw, self._ssh = ip, pw, ssh

    def run(self, cmd, timeout=120):
        return self._ssh(self.ip, "root", self.pw, KENV + cmd, timeout=timeout)

    def clusters(self):
        rc, out = self.run(f"timeout 60 kubectl get {CLUSTER} -A -o json 2>/dev/null")
        if rc:
            raise RuntimeError(f"Supervisor {self.ip}: kubectl did not answer ({out[-120:]})")
        return parse_clusters(out)

    def in_cluster(self, ns, name, script, timeout=150):
        """Run script on the Supervisor with $K = kubectl bound to the VKS cluster's own API (every call bounded)."""
        if not (NAME.match(ns) and NAME.match(name)):
            raise RuntimeError(f"unexpected cluster name {ns}/{name}")
        kc = f"/tmp/hssvks-{ns}-{name}.kc"
        return self.run(f"umask 077; trap 'rm -f {kc}' EXIT; kubectl get secret {name}-kubeconfig -n {ns} "
                        f"-o jsonpath='{{.data.value}}' 2>/dev/null | base64 -d > {kc}; "
                        f"K='timeout 60 kubectl --kubeconfig {kc} --request-timeout=20s'; {script}", timeout)

    def nodes(self, ns, name):
        rc, out = self.in_cluster(ns, name, "$K get nodes -o json 2>/dev/null")
        if rc:
            raise RuntimeError(f"{ns}/{name}: cluster API did not answer")
        return parse_nodes(out)

    def node_health(self, ns, name):
        """{node: {"ready": bool, "cordoned": bool}} or raises when the cluster API does not answer."""
        rc, out = self.in_cluster(ns, name, "$K get nodes -o json 2>/dev/null")
        if rc:
            raise RuntimeError(f"{ns}/{name}: cluster API did not answer")
        return parse_node_health(out)

    def set_paused(self, ns, name, on):
        if not (NAME.match(ns) and NAME.match(name)):
            raise RuntimeError(f"unexpected cluster name {ns}/{name}")
        patch = json.dumps({"spec": {"paused": bool(on)}})
        rc, out = self.run(f"timeout 60 kubectl patch {CLUSTER} {name} -n {ns} --type merge -p '{patch}' 2>&1")
        if rc:
            raise RuntimeError(f"{ns}/{name}: pause={on} refused ({out[-150:]})")


def parse_clusters(out):
    return [{"ns": i["metadata"]["namespace"], "name": i["metadata"]["name"], "paused": bool((i.get("spec") or {}).get("paused")),
             "phase": (i.get("status") or {}).get("phase")} for i in json.loads(out).get("items") or []]


def parse_node_health(out):
    out_ = {}
    for i in json.loads(out).get("items") or []:
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in (i.get("status") or {}).get("conditions") or [])
        out_[i["metadata"]["name"]] = {"ready": ready, "cordoned": bool((i.get("spec") or {}).get("unschedulable"))}
    return out_


def parse_nodes(out):
    """{node: cordoned}"""
    return {i["metadata"]["name"]: bool((i.get("spec") or {}).get("unschedulable")) for i in json.loads(out).get("items") or []}


def _load(lab):
    return lab.load(STATE, {}) or {}


def _save(lab, dom, rec):
    with _LOCK:
        st = _load(lab)
        if rec and rec.get("clusters"):
            st[dom] = rec
        else:
            st.pop(dom, None)
        lab.save(STATE, st)


def pending(lab, dom=None):
    st = _load(lab)
    return st.get(dom) if dom else st


def cordon(lab, dom, sup):
    """Step 1, before wcp stops. Returns the problems ([] = done). An existing record (a resumed shutdown) is added to."""
    rec = _load(lab).get(dom) or {"time": time.time(), "clusters": []}
    known = {(c["ns"], c["name"]): c for c in rec["clusters"]}
    bad = []
    for c in sup.clusters():
        e = known.get((c["ns"], c["name"]))
        if e is None:
            e = {"ns": c["ns"], "name": c["name"], "paused": False, "cordoned": []}
            rec["clusters"].append(e)
        try:
            todo = [n for n, off in sup.nodes(c["ns"], c["name"]).items() if not off]
            if todo:
                rc, out = sup.in_cluster(c["ns"], c["name"], f"$K cordon {' '.join(todo)} 2>&1")
                if rc:
                    raise RuntimeError(f"{c['ns']}/{c['name']}: cordon refused ({out[-120:]})")
                e["cordoned"] = sorted(set(e["cordoned"]) | set(todo))
            lab.job.log(f"{dom}: VKS cluster {c['ns']}/{c['name']}: {len(todo)} node(s) cordoned" + ("" if todo else " (all were already)"))
        except Exception as ex:
            bad.append(str(ex)[-160:])
        _save(lab, dom, rec)
    return bad


def pause(lab, dom, sup):
    """Step 3, after wcp stopped: pause every cluster that is not paused yet, recording which ones."""
    rec = _load(lab).get(dom) or {"time": time.time(), "clusters": []}
    known = {(c["ns"], c["name"]): c for c in rec["clusters"]}
    bad = []
    for c in sup.clusters():
        if c["paused"]:
            continue
        e = known.get((c["ns"], c["name"]))
        if e is None:
            e = {"ns": c["ns"], "name": c["name"], "paused": False, "cordoned": []}
            rec["clusters"].append(e)
        try:
            sup.set_paused(c["ns"], c["name"], True)
            e["paused"] = True
            lab.job.log(f"{dom}: VKS cluster {c['ns']}/{c['name']} paused")
        except Exception as ex:
            bad.append(str(ex)[-160:])
        _save(lab, dom, rec)
    rec["clusters"] = [c for c in rec["clusters"] if c["paused"] or c["cordoned"]]
    _save(lab, dom, rec)
    return bad


def resume(lab, dom, sup, wait_s=600, sleep=time.sleep):
    """Step 4: unpause, then uncordon what the record lists, retrying a cluster whose API does not answer yet until
    wait_s is over. Returns what is still pending as text ('' = all undone, record removed)."""
    rec = _load(lab).get(dom)
    if not rec:
        return ""
    end, err = time.time() + wait_s, ""
    while True:
        try:
            live = {(c["ns"], c["name"]) for c in sup.clusters()}
        except Exception as ex:
            live, err = None, str(ex)[-120:]
        for c in rec["clusters"] if live is not None else []:
            if (c["ns"], c["name"]) not in live:   # deleted since the shutdown: nothing to undo
                c["paused"], c["cordoned"] = False, []
                continue
            try:
                if c["paused"]:
                    sup.set_paused(c["ns"], c["name"], False)
                    c["paused"] = False
                    lab.job.log(f"{dom}: VKS cluster {c['ns']}/{c['name']} unpaused")
                if c["cordoned"]:
                    now = sup.nodes(c["ns"], c["name"])
                    todo = [n for n in c["cordoned"] if now.get(n)]   # a replaced node is no longer there
                    if todo:
                        sup.in_cluster(c["ns"], c["name"], f"$K uncordon {' '.join(todo)} 2>&1")
                        now = sup.nodes(c["ns"], c["name"])
                    left = [n for n in c["cordoned"] if now.get(n)]
                    if len(left) < len(c["cordoned"]):
                        lab.job.log(f"{dom}: VKS cluster {c['ns']}/{c['name']}: {len(c['cordoned']) - len(left)} node(s) uncordoned")
                    c["cordoned"] = left
            except Exception as ex:
                c["error"] = str(ex)[-120:]
        rec["clusters"] = [c for c in rec["clusters"] if c["paused"] or c["cordoned"]]
        _save(lab, dom, rec)
        if not rec["clusters"]:
            return ""
        if time.time() >= end:
            break
        sleep(45)
    if live is None:
        return f"Supervisor did not answer ({err})"
    return "; ".join(f"{c['ns']}/{c['name']}: " + ", ".join(x for x in ("still paused" if c["paused"] else "",
                     f"{len(c['cordoned'])} node(s) still cordoned" if c["cordoned"] else "") if x) for c in rec["clusters"])
