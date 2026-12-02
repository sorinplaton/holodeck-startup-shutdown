"""VCF services runtime (VCF management services, vsp) and VCF Automation: the clean shutdown through the runtime's own
management API, and the after-start recovery check.

Broadcom's VCF 9.1 procedure (KB 440874, script vcf_services_runtime_shutdown.sh, "Shut Down VCF Management Services")
asks the runtime to shut itself down through its API on port 5480 of a node, as vmware-system-user. The runtime scales
its services down in dependency order and writes a marker so it scales them back up on the next boot. Only then are
the node VMs shut down. Guest-shutting the nodes under a running runtime lets its Cluster API controller power
workers back on. VCF Automation is the same kind of runtime with the same API.

  POST /api/v1/auth/login                {"username","password"} -> {"token"}
  GET  /api/v1/components                (type "vsp" carries the version)
  GET  /api/v1/system/inventory/nodes
  GET  /api/v1/tasks                     an unfinished shutdown task blocks a second one; no shutdown during an upgrade
  POST /api/v1/system?action=shutdown    {"options":{"poweroffVM":false}} -> {"id"}
  GET  /api/v1/tasks/<id>                Succeeded | Failed

After a start (KB 440862 / KB 454795, 9.1.0.x) nodes can stay cordoned with the power-off-marker ConfigMap left in
vmsp-platform, and the automatic recovery never finishes. recovery() reports that state (read-only); the repair is
Broadcom's cluster-manual-recovery.sh and stays the user's decision.
"""
import time
import urllib.error

from . import util

PORT = 5480
USER = "vmware-system-user"
TERMINAL = ("Succeeded", "Failed", "Cancelled")
TASK_S, POLL_S = 1800, 15


class Api:
    def __init__(self, ip, password):
        self.ip, self._pw, self.tok = ip, password, None

    def _call(self, method, path, body=None, timeout=20):
        h = {"Authorization": "Bearer " + self.tok} if self.tok else {}
        return util.http(f"https://{self.ip}:{PORT}{path}", method=method, headers=h, body=body, timeout=timeout)

    def login(self):
        self.tok = None
        tok = self._call("POST", "/api/v1/auth/login", {"username": USER, "password": self._pw}).get("token")
        if not tok:
            raise RuntimeError("no token in the login answer")
        self.tok = tok
        return self

    def call(self, method, path, body=None, timeout=20):
        try:
            return self._call(method, path, body, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            self.login()   # short-lived token
            return self._call(method, path, body, timeout)

    def version(self):
        return next((c.get("version") for c in self.call("GET", "/api/v1/components").get("components") or [] if c.get("type") == "vsp"), None)

    def nodes(self):
        return self.call("GET", "/api/v1/system/inventory/nodes").get("nodes") or []

    def tasks(self):
        return self.call("GET", "/api/v1/tasks").get("tasks") or []

    def active(self, word):
        return [t.get("id") for t in self.tasks() if word in (t.get("type") or "").lower()
                and (t.get("status") or t.get("phase")) not in TERMINAL]


def connect(ips, password):
    err = "no address given"
    for ip in ips:
        if not ip or not util.tcp_up(ip, PORT):
            err = f"{ip}: port {PORT} closed"
            continue
        try:
            return Api(ip, password).login()
        except Exception as e:
            err = f"{ip}: {str(e)[-120:]}"
    raise RuntimeError(err)


def shutdown(ips, password, name, log, ready=None, timeout_s=TASK_S):
    """Ask the runtime to shut itself down and wait for the task: (ok, message). Never raises, never powers a VM off.
    ready(): '' when the runtime has finished recovering from its last start, else why not."""
    try:
        api = connect(ips, password)
        log(f"{name}: runtime API on {api.ip}, version {api.version() or 'unknown'}, {len(api.nodes())} node(s)")
        busy = api.active("shutdown")
        if busy:
            return False, f"a shutdown task is already running ({', '.join(map(str, busy))[:80]}): not submitting a second one"
        up = api.active("upgrade")
        if up:
            return False, f"an upgrade task is not finished ({', '.join(map(str, up))[:80]}): no shutdown during an upgrade"
        if ready:
            why = ready()
            if why:
                return False, f"runtime still recovering from its last start ({why}): not submitting a shutdown"
        tid = api.call("POST", "/api/v1/system?action=shutdown", {"options": {"poweroffVM": False}}, timeout=60).get("id")
        if not tid:
            return False, "the shutdown request returned no task id"
        log(f"{name}: shutdown task {tid} submitted, the runtime scales its services down")
        end, last, fails = time.time() + timeout_s, None, 0
        while time.time() < end:
            time.sleep(POLL_S)
            try:
                t = api.call("GET", f"/api/v1/tasks/{tid}")
                fails = 0
            except Exception as e:
                fails += 1
                if fails >= 8:
                    return False, f"task {tid}: the API stopped answering ({str(e)[-80:]})"
                continue
            s = t.get("status") or t.get("phase") or "Unknown"
            if s != last:
                log(f"{name}: shutdown task {s}")
                last = s
            if s == "Succeeded":
                return True, f"services scaled down by the runtime (task {tid})"
            if s in ("Failed", "Cancelled"):
                msg = "; ".join(str(m.get("default")) for m in (t.get("messages") or []) if isinstance(m, dict))
                return False, f"shutdown task {s}: {msg[:200] or 'no detail'}"
        return False, f"shutdown task {tid} not finished after {timeout_s // 60} min"
    except Exception as e:
        return False, f"runtime API: {str(e)[-200:]}"


KC = ("export KUBECONFIG=/etc/kubernetes/admin.conf; kubectl get nodes --no-headers 2>&1; echo ---MARKER; "
      "kubectl get configmap power-off-marker -n vmsp-platform --no-headers 2>&1 | head -1; echo ---PODS; "
      "kubectl get pods -A --no-headers 2>/dev/null | grep -vc \"Completed\\|Running\"")


def parse_recovery(out, ip=None):
    nodes, _, rest = out.partition("---MARKER")
    marker, _, pods = rest.partition("---PODS")
    rows = [line.split() for line in nodes.splitlines() if len(line.split()) >= 2 and "refused" not in line]
    if not rows:
        return {"error": f"{ip}: kubectl: {nodes.strip()[-120:]}"}
    last = pods.strip().splitlines()[-1] if pods.strip() else ""
    return {"node": ip, "nodes": len(rows),
            "not_ready": [r[0] for r in rows if not r[1].startswith("Ready")],
            "cordoned": [r[0] for r in rows if "SchedulingDisabled" in r[1]],
            "marker": bool(marker.strip()) and "NotFound" not in marker and "not found" not in marker,
            "pods_not_running": int(last) if last.isdigit() else None}


def recovery(ips, password, ssh=util.ssh):
    """Nodes, cordon state, power-off marker and pods not running, over SSH from the first node that answers."""
    err = "no address given"
    for ip in ips:
        if not ip or not util.tcp_up(ip, 22):
            err = f"{ip}: SSH closed"
            continue
        rc, out = ssh(ip, USER, password, f"sudo -S -p '' sh -c '{KC}'", timeout=120, stdin_data=password + "\n")
        if "---MARKER" not in out:
            err = f"{ip}: {util.redact(out[-120:], [password])}"
            continue
        r = parse_recovery(out, ip)
        if "error" not in r:
            return r
        err = r["error"]
    return {"error": err}


def recovering(r):
    """Why the runtime is not settled; '' when it is."""
    if r.get("error"):
        return "no kubectl answer: " + r["error"]
    why = []
    if r["not_ready"]:
        why.append(f"{len(r['not_ready'])} node(s) not Ready")
    if r["cordoned"]:
        why.append(f"{len(r['cordoned'])} node(s) cordoned")
    if r["marker"]:
        why.append("power-off-marker still present")
    return ", ".join(why)
