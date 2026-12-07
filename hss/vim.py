"""A small vSphere and vSAN SOAP client, standard library only. It replaces govc and pyVmomi.

Client speaks the vSphere Web Services API (POST /sdk, namespace urn:vim25) and the vSAN Management API (POST
/vsanHealth, namespace urn:vsan, with the vSphere session cookie): login, the PropertyCollector, the few methods the
tool calls, and task waits. Requests are built from small XML templates in the element order of the WSDL (the same
bytes pyVmomi sends; tests/test_vim.py compares them); answers are parsed into dicts, lists and strings.

govc(url, user, password, args) runs the govc command lines the tool used, with the same output (JSON or inventory
paths), so the callers did not change:
  about | ls PATH | ls -L Type:moref | find PATH -type m|h|c [-name GLOB] [-runtime.powerState STATE]
  vm.info -json PATH... | vm.power -on|-off|-s [-force] [-wait=true] PATH | vm.migrate -host PATH [-pool PATH] PATH
  object.collect -json PATH PROPERTY | object.collect -json -type m / PROPERTY... | host.info -json [PATH...]
  host.service start|stop ID | host.maintenance.exit [-timeout S] PATH | cluster.change -ha-enabled=true|false PATH
  device.connect -vm Type:moref ethernet-N | metric.sample -json -n N Type:moref COUNTER
Inventory paths are govc's: /<datacenter>/vm/<folders>/<vm> (a vApp's VMs under the vApp), /<datacenter>/host/<cluster>/<host>.
"""
import fnmatch
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

XSI = "http://www.w3.org/2001/XMLSchema-instance"
ENV = ('<?xml version="1.0" encoding="UTF-8"?>\n<soapenv:Envelope xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/" '
       'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
       'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n<soapenv:Body>{}</soapenv:Body>\n</soapenv:Envelope>')
VIM_VERSION = "8.0.0.0"     # spoken to every vCenter and ESXi 8 or 9; vSAN calls use VSAN_VERSION
VSAN_VERSION = "9.0.0.0"
SI = ("ServiceInstance", "ServiceInstance")


class Fault(RuntimeError):
    """A SOAP fault: the server's message, then the fault type in parentheses."""

    def __init__(self, msg, kind=""):
        super().__init__(f"{msg} ({kind})" if kind and kind not in msg else msg)
        self.kind = kind


# ---------------------------------------------------------------- XML out
def x(tag, val=None, **attrs):
    """<tag attrs>val</tag>; val may be a str (escaped), a list of already-built elements, or None (empty)."""
    a = "".join(f' {k.replace("_", ":", 1) if k.startswith("xsi_") else k}="{escape(str(v))}"' for k, v in attrs.items())
    if isinstance(val, (list, tuple)):
        body = "".join(val)
    elif isinstance(val, bool):
        body = "true" if val else "false"
    else:
        body = "" if val is None else escape(str(val))
    return f"<{tag}{a}>{body}</{tag}>"


def mo(tag, ref):
    """A managed object reference element: ref is (type, value)."""
    return x(tag, ref[1], type=ref[0])


def ref_of(d):
    return (d["type"], d["value"])


# ---------------------------------------------------------------- XML in
def _local(tag):
    return tag.rsplit("}", 1)[-1]


def to_py(e):
    """An answer element as Python: a moref is {"type", "value"}, a leaf is its text, an ArrayOf* is a list, a complex
    object is a dict (a repeated child becomes a list; one occurrence stays a single value: use L())."""
    kids = list(e)
    xt = (e.get(f"{{{XSI}}}type") or "").split(":")[-1]
    if xt.startswith("ArrayOf"):
        return [to_py(k) for k in kids]
    if not kids:
        if e.get("type") is not None and xt in ("", "ManagedObjectReference"):
            return {"type": e.get("type"), "value": e.text or ""}
        t = e.text or ""
        if xt == "boolean":
            return t == "true"
        if xt in ("int", "long", "short", "byte"):
            return int(t)
        return t
    grouped = {}
    for k in kids:
        grouped.setdefault(_local(k.tag), []).append(to_py(k))
    d = {n: (vs[0] if len(vs) == 1 else vs) for n, vs in grouped.items()}
    if xt:
        d["_type"] = xt
    return d


def L(v):
    """Always a list (a repeated element seen once comes back as a single value)."""
    return [] if v is None else v if isinstance(v, list) else [v]


def B(v):
    return v is True or v == "true"


def I(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- client
_CTX = ssl._create_unverified_context()


class Client:
    """One API session. path /sdk + ns urn:vim25 for vSphere, /vsanHealth + urn:vsan for vSAN (cookie from a vSphere
    Client). Safe to share between threads."""

    def __init__(self, host, user=None, password=None, path="/sdk", ns="urn:vim25", version=None, cookie=None, timeout=60):
        self.host, self.user, self._pw, self.path, self.ns = host, user, password, path, ns
        self.version = version or (VSAN_VERSION if ns == "urn:vsan" else VIM_VERSION)
        self.cookie, self.timeout, self._content, self._lock = cookie, timeout, None, threading.Lock()
        self._paths = (0, None)

    # transport
    def _post(self, body, timeout=None):
        req = urllib.request.Request(f"https://{self.host}{self.path}", data=ENV.format(body).encode(), method="POST", headers={
            "Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{self.ns}/{self.version}"',
            **({"Cookie": self.cookie} if self.cookie else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout, context=_CTX) as r:
                data, hdr = r.read(), r.headers
        except urllib.error.HTTPError as e:
            data, hdr = e.read(), e.headers
            if b"Fault>" not in data:
                raise RuntimeError(f"HTTP {e.code} from {self.host}{self.path}: {data[:200]!r}") from None
        c = hdr.get("Set-Cookie")
        if c:
            self.cookie = c.split(";", 1)[0]
        root = ET.fromstring(data)
        body = next(k for k in root if _local(k.tag) == "Body")
        resp = list(body)[0]
        if _local(resp.tag) == "Fault":
            fs = resp.find("faultstring")
            detail = resp.find("detail")
            kind = ""
            if detail is not None and len(detail):
                kind = (list(detail)[0].get(f"{{{XSI}}}type") or _local(list(detail)[0].tag)).replace("Fault", "")
            raise Fault((fs.text if fs is not None else "SOAP fault") or "SOAP fault", kind)
        return resp

    def call(self, method, this, *args, timeout=None, raw=False, ns=None):
        """Invoke method on the managed object this ((type, value)); args are built elements. Returns the returnval
        as Python (None when there is none), or the response element with raw."""
        body = x(method, [mo("_this", this), *args], xmlns=ns or self.ns)
        try:
            resp = self._post(body, timeout)
        except Fault as f:
            if "NotAuthenticated" not in f.kind or not self._pw:
                raise
            self.login()
            resp = self._post(body, timeout)
        if raw:
            return resp
        rv = [k for k in resp if _local(k.tag) == "returnval"]
        if not rv:
            return None
        return [to_py(k) for k in rv] if len(rv) > 1 else to_py(rv[0])

    # session
    @property
    def content(self):
        if self._content is None:
            self._content = self.call("RetrieveServiceContent", SI)
        return self._content

    def login(self):
        with self._lock:
            self.cookie = None
            sm = ref_of(self.content["sessionManager"])
            self._post(x("Login", [mo("_this", sm), x("userName", self.user), x("password", self._pw)], xmlns=self.ns))
        return self

    def logout(self):
        try:
            self.call("Logout", ref_of(self.content["sessionManager"]), timeout=10)
        except Exception:
            pass

    def vsan(self):
        """A vSAN Management API client on the same session."""
        return Client(self.host, path="/vsanHealth", ns="urn:vsan", cookie=self.cookie, timeout=self.timeout)

    # property collector
    def retrieve(self, objs=None, props=(), view_type=None, root=None):
        """[{"obj": moref, "props": {path: value}}] for the objects (list of (type, value)), or for every object of
        view_type under root (a container view)."""
        pc = ref_of(self.content["propertyCollector"])
        view = None
        if view_type:
            vm_ = ref_of(self.content["viewManager"])
            types = view_type if isinstance(view_type, (list, tuple)) else [view_type]
            view = ref_of(self.call("CreateContainerView", vm_, mo("container", root or ref_of(self.content["rootFolder"])),
                                    *[x("type", t) for t in types], x("recursive", True)))
            obj_set = x("objectSet", [mo("obj", view), x("skip", True), x("selectSet", [
                x("name", "v"), x("type", "ContainerView"), x("path", "view"), x("skip", False)], xsi_type="TraversalSpec")])
        else:
            obj_set = "".join(x("objectSet", [mo("obj", o), x("skip", False)]) for o in objs)
        if isinstance(props, dict):
            prop_set = "".join(x("propSet", [x("type", t), *[x("pathSet", p) for p in ps]]) for t, ps in props.items())
        else:
            types = view_type if view_type and not isinstance(view_type, (list, tuple)) else None
            t = types or (objs[0][0] if objs else "ManagedEntity")
            prop_set = x("propSet", [x("type", t), *[x("pathSet", p) for p in props]])
        out = []
        try:
            try:
                r = self.call("RetrievePropertiesEx", pc, x("specSet", [prop_set, obj_set]), x("options", [x("maxObjects", 1000)]), raw=True)
            except Fault as f:
                if "ManagedObjectNotFound" not in f.kind or not objs or len(objs) == 1:
                    if "ManagedObjectNotFound" in f.kind and objs:
                        return []
                    raise
                # one of the objects is gone (a VM deleted since it was listed): read the others one by one
                return [o for ob in objs for o in self.retrieve([ob], props)]
            while True:
                rv = [k for k in r if _local(k.tag) == "returnval"]
                if not rv:
                    break
                tok = None
                for k in rv[0]:
                    if _local(k.tag) == "objects":
                        o = {"obj": None, "props": {}, "raw": {}}
                        for f in k:
                            n = _local(f.tag)
                            if n == "obj":
                                o["obj"] = {"type": f.get("type"), "value": f.text}
                            elif n == "propSet":
                                name = next(g.text for g in f if _local(g.tag) == "name")
                                val = next((g for g in f if _local(g.tag) == "val"), None)
                                o["props"][name] = None if val is None else to_py(val)
                                o["raw"][name] = val
                        out.append(o)
                    elif _local(k.tag) == "token":
                        tok = k.text
                if not tok:
                    break
                r = self.call("ContinueRetrievePropertiesEx", pc, x("token", tok), raw=True)
        finally:
            if view:
                try:
                    self.call("DestroyView", view)
                except Exception:
                    pass
        return out

    def get(self, obj, prop):
        r = self.retrieve([obj], [prop])
        return r[0]["props"].get(prop) if r else None

    def wait_task(self, task, timeout=3600, every=2):
        """Wait for a Task (moref dict or (type, value)); returns its result, raises Fault on error."""
        t = ref_of(task) if isinstance(task, dict) else task
        end = time.time() + timeout
        while True:
            info = self.get(t, "info") or {}
            st = info.get("state")
            if st == "success":
                return info.get("result")
            if st == "error":
                err = info.get("error") or {}
                fault = err.get("fault") or {}
                raise Fault(err.get("localizedMessage") or "task failed", (fault.get("_type") or "") if isinstance(fault, dict) else "")
            if time.time() > end:
                raise RuntimeError(f"task {t[1]} not finished after {timeout} s (state {st})")
            time.sleep(every)

    # inventory paths, the way govc writes them
    def paths(self, max_age=5):
        """({path: moref}, {moref value: path}, {moref value: type}) of every managed entity."""
        t0, cached = self._paths
        if cached and time.time() - t0 < max_age:
            return cached
        rootref = ref_of(self.content["rootFolder"])
        rows = self.retrieve(view_type="ManagedEntity", props={"ManagedEntity": ["name", "parent"],
                                                                  "VirtualMachine": ["parentVApp"]})
        node = {r["obj"]["value"]: r for r in rows}

        def up(r):
            p = r["props"]
            return p.get("parentVApp") or p.get("parent")   # govc: a vApp sits under its resource pool
        path_of = {}

        def path(v, depth=0):
            if v in path_of:
                return path_of[v]
            r = node.get(v)
            if r is None or depth > 64:
                return ""
            par = up(r)
            name = (r["props"].get("name") or "").replace("/", "%2f")
            pre = "" if not par or par["value"] == rootref[1] else path(par["value"], depth + 1)
            path_of[v] = f"{pre}/{name}"
            return path_of[v]
        by_path, kinds = {}, {}
        for v, r in node.items():
            kinds[v] = r["obj"]["type"]
            by_path[path(v)] = (r["obj"]["type"], v)
        res = (by_path, path_of, kinds)
        self._paths = (time.time(), res)
        return res

    def resolve(self, p):
        """(type, value) of an inventory path or a Type:moref."""
        if ":" in p and not p.startswith("/"):
            t, v = p.split(":", 1)
            return (t, v)
        hit = self.paths()[0].get(p.rstrip("/")) or self.paths(0)[0].get(p.rstrip("/"))
        if not hit:
            raise Fault(f"{p} not found", "NotFound")
        return hit


# ---------------------------------------------------------------- sessions (one per url and user, reused)
_sessions, _slock = {}, threading.Lock()


def session(url, user, password):
    host = url.split("//", 1)[-1].split("/", 1)[0]
    key = (host, user, password)
    with _slock:
        c = _sessions.get(key)
        if c is None:
            c = _sessions[key] = Client(host, user, password).login()
        return c


# ---------------------------------------------------------------- the govc command lines
VM_PROPS = ["name", "config.name", "config.guestId", "config.hardware.numCPU", "config.hardware.memoryMB",
            "config.managedBy", "runtime.powerState", "runtime.connectionState", "runtime.host",
            "guest.toolsRunningStatus", "guest.ipAddress", "guest.net", "resourcePool"]
HOST_PROPS = ["name", "summary.hardware.cpuMhz", "summary.hardware.numCpuCores", "summary.quickStats.overallCpuUsage",
              "summary.config.name", "summary.runtime.connectionState", "runtime.inMaintenanceMode"]


def _nest(flat):
    d = {}
    for k, v in flat.items():
        cur = d
        parts = k.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = v
    return d


def _vm_json(o):
    p = dict(o["props"])
    nets = []
    for n in L(p.get("guest.net")):
        if isinstance(n, dict):
            nets.append({"network": n.get("network"), "macAddress": n.get("macAddress"), "connected": B(n.get("connected")),
                         "ipAddress": L(n.get("ipAddress"))})
    p["guest.net"] = nets
    for k in ("config.hardware.numCPU", "config.hardware.memoryMB"):
        if k in p:
            p[k] = I(p[k])
    mb = p.get("config.managedBy")
    if isinstance(mb, dict):
        p["config.managedBy"] = {"extensionKey": mb.get("extensionKey"), "type": mb.get("type")}
    d = _nest(p)
    d["self"] = o["obj"]
    return d


def _host_json(o):
    p = dict(o["props"])
    for k in ("summary.hardware.cpuMhz", "summary.hardware.numCpuCores", "summary.quickStats.overallCpuUsage"):
        if k in p:
            p[k] = I(p[k])
    p["runtime.inMaintenanceMode"] = B(p.get("runtime.inMaintenanceMode"))
    d = _nest(p)
    d["self"] = o["obj"]
    return d


def _devices(val):
    out = []
    for dv in L(val):
        if not isinstance(dv, dict):
            continue
        c = dv.get("connectable") or {}
        out.append({"_type": dv.get("_type"), "key": I(dv.get("key")), "unitNumber": I(dv.get("unitNumber")),
                    "macAddress": dv.get("macAddress"), "externalId": dv.get("externalId"),
                    "deviceInfo": {"label": (dv.get("deviceInfo") or {}).get("label")},
                    "connectable": {"startConnected": B(c.get("startConnected")), "connected": B(c.get("connected"))} if c else None})
    return out


def _val(prop, v):
    """A property value in the shape govc's JSON gave the callers."""
    if prop == "configurationEx" and isinstance(v, dict):
        return {"group": [{"name": g.get("name"), "vm": L(g.get("vm")), "host": L(g.get("host"))} for g in L(v.get("group"))],
                "rule": [{"name": r.get("name"), "enabled": B(r.get("enabled")), "vmGroupName": r.get("vmGroupName"),
                          "affineHostGroupName": r.get("affineHostGroupName")} for r in L(v.get("rule"))]}
    if prop.endswith(".enabled") or prop in ("runtime.inMaintenanceMode",):
        return B(v)
    if prop == "config.hardware.device":
        return _devices(v)
    return v


def _flags(args):
    """(flags {name: value or True}, positional) of a govc argument list."""
    fl, pos, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            k = a.lstrip("-")
            if "=" in k:
                k, v = k.split("=", 1)
                fl[k] = v
            elif k in ("type", "name", "host", "pool", "vm", "n", "timeout", "runtime.powerState") and i + 1 < len(args):
                fl[k] = args[i + 1]
                i += 1
            else:
                fl[k] = True
        else:
            pos.append(a)
        i += 1
    return fl, pos


KIND = {"m": "VirtualMachine", "h": "HostSystem", "c": "ClusterComputeResource"}


def run(c, args, timeout=120):
    """One govc command line against the session c; returns what govc printed."""
    cmd, rest = args[0], list(args[1:])
    fl, pos = _flags(rest)
    if cmd == "about":
        return json.dumps({"about": c.content.get("about")}) + "\n"
    if cmd == "ls":
        if fl.get("L"):
            ref = c.resolve(pos[0])
            p = c.paths()[1].get(ref[1]) or c.paths(0)[1].get(ref[1])
            if not p:
                raise Fault(f"{pos[0]} not found", "NotFound")
            return p + "\n"
        base = pos[0].rstrip("/") if pos else "/"
        by_path = c.paths(0)[0]
        kids = [p for p in by_path if p.rsplit("/", 1)[0] == base]
        return "".join(p + "\n" for p in sorted(kids))
    if cmd == "find":
        base = (pos[0] if pos else "/").rstrip("/")
        want = KIND.get(fl.get("type"), None)
        by_path = c.paths(0)[0]
        hits = [(p, r) for p, r in by_path.items() if (not base or p.startswith(base + "/")) and (not want or r[0] == want)]
        if fl.get("name"):
            hits = [(p, r) for p, r in hits if fnmatch.fnmatchcase(p.rsplit("/", 1)[-1].replace("%2f", "/"), fl["name"])]
        if fl.get("runtime.powerState"):
            st = {o["obj"]["value"]: o["props"].get("runtime.powerState")
                  for o in c.retrieve([r for _, r in hits], ["runtime.powerState"])} if hits else {}
            hits = [(p, r) for p, r in hits if st.get(r[1]) == fl["runtime.powerState"]]
        return "".join(p + "\n" for p, _ in sorted(hits))
    if cmd == "vm.info":
        refs = []
        for p in pos:
            try:
                refs.append(c.resolve(p))
            except Fault:
                continue
        objs = c.retrieve(refs, VM_PROPS) if refs else []
        return json.dumps({"virtualMachines": [_vm_json(o) for o in objs]}) + "\n"
    if cmd == "host.info":
        refs = [c.resolve(p) for p in pos] if pos else \
            [(o["obj"]["type"], o["obj"]["value"]) for o in c.retrieve(view_type="HostSystem", props=["name"])]
        objs = c.retrieve(refs, HOST_PROPS) if refs else []
        return json.dumps({"hostSystems": [_host_json(o) for o in objs]}) + "\n"
    if cmd == "object.collect":
        if fl.get("type"):
            props = pos[1:]
            objs = c.retrieve(view_type=KIND[fl["type"]], props=props)
            return "".join(json.dumps({"obj": o["obj"], "changeSet": [{"name": k, "op": "assign", "val": _val(k, v)}
                                                                      for k, v in o["props"].items()]}) + "\n" for o in objs)
        ref, prop = c.resolve(pos[0]), pos[1]
        r = c.retrieve([ref], [prop])
        v = r[0]["props"].get(prop) if r else None
        return json.dumps([{"name": prop, "val": _val(prop, v)}]) + "\n"
    if cmd == "vm.power":
        ref = c.resolve(pos[0])
        force = bool(fl.get("force"))
        try:
            if fl.get("on"):
                c.wait_task(c.call("PowerOnVM_Task", ref, timeout=120), timeout)
            elif fl.get("off"):
                c.wait_task(c.call("PowerOffVM_Task", ref, timeout=120), timeout)
            elif fl.get("s"):
                try:
                    c.call("ShutdownGuest", ref, timeout=120)
                except Fault as f:
                    if not (force and "ToolsUnavailable" in f.kind):
                        raise
                    c.wait_task(c.call("PowerOffVM_Task", ref, timeout=120), timeout)
            else:
                raise ValueError(f"vm.power: no operation in {args}")
        except Fault as f:
            if force and "InvalidPowerState" in f.kind:
                return ""
            raise
        return ""
    if cmd == "vm.migrate":
        ref = c.resolve(pos[0])
        host = c.resolve(fl["host"]) if fl.get("host") else None
        pool = c.resolve(fl["pool"]) if fl.get("pool") else None
        if pool and pool[0] in ("VirtualApp",):
            pool = ("VirtualApp", pool[1])
        a = ([mo("pool", pool)] if pool else []) + ([mo("host", host)] if host else []) + [x("priority", "defaultPriority")]
        c.wait_task(c.call("MigrateVM_Task", ref, *a, timeout=120), timeout)
        return ""
    if cmd == "host.service":
        op, sid = pos[0], pos[1]
        hosts = [(o["obj"]["type"], o["obj"]["value"]) for o in c.retrieve(view_type="HostSystem", props=["name"])]
        ss = c.get(hosts[0], "configManager.serviceSystem")
        c.call({"start": "StartService", "stop": "StopService", "restart": "RestartService"}[op], ref_of(ss), x("id", sid))
        return ""
    if cmd == "host.maintenance.exit":
        ref = c.resolve(pos[0])
        if not B(c.get(ref, "runtime.inMaintenanceMode")):
            raise Fault(f"{pos[0]} is not in maintenance mode", "InvalidState")
        c.wait_task(c.call("ExitMaintenanceMode_Task", ref, x("timeout", int(fl.get("timeout") or 0)), timeout=120), timeout)
        return ""
    if cmd == "cluster.change":
        ref = c.resolve(pos[0])
        on = str(fl.get("ha-enabled")).lower() == "true"
        spec = x("spec", [x("dasConfig", [x("enabled", on)])], xsi_type="ClusterConfigSpecEx")
        c.wait_task(c.call("ReconfigureComputeResource_Task", ref, spec, x("modify", True), timeout=120), timeout)
        return ""
    if cmd == "device.connect":
        return device_connect(c, c.resolve(fl["vm"]), pos, timeout)
    if cmd == "metric.sample":
        return metric_sample(c, c.resolve(pos[0]), pos[1], int(fl.get("n") or 6))
    raise ValueError(f"govc {cmd} is not implemented")


def govc(url, user, password, args, timeout=120):
    """What `govc args` printed, against url with this login."""
    return run(session(url, user, password), args, timeout)


def device_connect(c, vm, names, timeout=600):
    """Connect the VM's network adapters ethernet-N (unit number N + 7), keeping every other setting: the adapter is
    sent back as the server described it, with connectable.connected set to true."""
    r = c.retrieve([vm], ["config.hardware.device"])
    raw = r[0]["raw"].get("config.hardware.device") if r else None
    if raw is None:
        raise Fault("no devices", "NotFound")
    want = {int(n.split("-", 1)[1]) + 7 for n in names}
    changes = []
    for dv in raw:
        unit = next((g.text for g in dv if _local(g.tag) == "unitNumber"), None)
        if not any(_local(g.tag) == "macAddress" for g in dv) or unit is None or int(unit) not in want:
            continue
        for g in dv:
            if _local(g.tag) == "connectable":
                for h in g:
                    if _local(h.tag) == "connected":
                        h.text = "true"
        changes.append(x("deviceChange", [x("operation", "edit"), _reserialize(dv, "device")]))
    if not changes:
        raise Fault(f"no adapter {', '.join(names)}", "NotFound")
    c.wait_task(c.call("ReconfigVM_Task", vm, x("spec", changes), timeout=120), timeout)
    return ""


def _reserialize(e, tag):
    """An answer element written back as a request element named tag, keeping xsi:type and child order."""
    xt = e.get(f"{{{XSI}}}type")

    def inner(el):
        out = []
        for k in el:
            attrs = {}
            t = k.get(f"{{{XSI}}}type")
            if t:
                attrs["xsi_type"] = t.split(":")[-1]
            if k.get("type") is not None:
                attrs["type"] = k.get("type")
            out.append(x(_local(k.tag), inner(k) if len(k) else (k.text or ""), **attrs))
        return out
    return x(tag, inner(e), **({"xsi_type": xt.split(":")[-1]} if xt else {}))


def metric_sample(c, ent, counter, n):
    group, name, rollup = counter.split(".")
    pm = ref_of(c.content["perfManager"])
    cid = None
    for pc in L(c.get(pm, "perfCounter")):
        if (pc.get("groupInfo") or {}).get("key") == group and (pc.get("nameInfo") or {}).get("key") == name \
                and pc.get("rollupType") == rollup:
            cid = pc.get("key")
            break
    if cid is None:
        raise Fault(f"counter {counter} not found", "NotFound")
    spec = x("querySpec", [mo("entity", ent), x("maxSample", n), x("metricId", [x("counterId", cid), x("instance", "*")]),
                           x("intervalId", 20)])
    res = L(c.call("QueryPerf", pm, spec))
    out = []
    for em in res:
        vals = []
        for s in L(em.get("value")):
            vals.append({"instance": ((s.get("id") or {}).get("instance") or ""), "value": [I(v) for v in L(s.get("value"))]})
        out.append({"entity": em.get("entity"), "value": vals})
    return json.dumps({"sample": out}) + "\n"


# ---------------------------------------------------------------- what pyVmomi did (vSAN, HA, host tasks)
def cluster_ref(c, name=None):
    cls = [(o["obj"]["type"], o["obj"]["value"], o["props"].get("name"))
           for o in c.retrieve(view_type="ClusterComputeResource", props=["name"])]
    if name:
        hit = [r for r in cls if r[2] == name]
        if not hit:
            raise RuntimeError(f"cluster {name!r} not found on this vCenter")
        return hit[0][:2]
    if len(cls) != 1:
        raise RuntimeError(f"{len(cls)} clusters on this vCenter and no cluster name in the inventory: run discover")
    return cls[0][:2]


def cluster_hosts(c, cl):
    """[(host moref, host name)] of the cluster."""
    refs = [ref_of(h) for h in L(c.get(cl, "host"))]
    return [((o["obj"]["type"], o["obj"]["value"]), o["props"].get("name")) for o in c.retrieve(refs, ["name"])] if refs else []


def recent_tasks(c, host):
    """[{"ref", "state", "descriptionId", "startTime", "cancelable"}] of the host's recent tasks."""
    refs = [ref_of(t) for t in L(c.get(host, "recentTask"))]
    out = []
    for o in (c.retrieve(refs, ["info"]) if refs else []):
        i = o["props"].get("info") or {}
        out.append({"ref": (o["obj"]["type"], o["obj"]["value"]), "state": i.get("state"),
                    "descriptionId": i.get("descriptionId"), "startTime": i.get("startTime"),
                    "cancelable": B(i.get("cancelable"))})
    return out


def server_time(c):
    return c.call("CurrentTime", SI)


def iso_seconds(a, b):
    """b - a in seconds for two xsd:dateTime strings."""
    from datetime import datetime

    def p(s):
        s = re.sub(r"(\.\d{6})\d*", r"\1", s.replace("Z", "+00:00"))
        return datetime.fromisoformat(s)
    return (p(b) - p(a)).total_seconds()


POWER_SYSTEM = ("VsanClusterPowerSystem", "vsan-cluster-power-system")
CONFIG_SYSTEM = ("VsanVcClusterConfigSystem", "vsan-cluster-config-system")


def vsan_power_context(v, cl):
    """{currentClusterPowerStatus, lastErrorMessage (text or None), trackingTask (moref or None)}."""
    r = v.call("QueryClusterPowerContext", POWER_SYSTEM, mo("cluster", cl)) or {}
    err = r.get("lastErrorMessage")
    return {"currentClusterPowerStatus": r.get("currentClusterPowerStatus"),
            "lastErrorMessage": (err.get("message") if isinstance(err, dict) else err) or None,
            "trackingTask": r.get("trackingTask") or None}


def vsan_power_action(v, cl, target, reason=None, infra=()):
    """PerformClusterPowerAction; returns the Task moref (vSphere side)."""
    spec = [x("targetPowerStatus", target)] + ([x("powerOffReason", reason)] if reason else []) + \
        [mo("infraVMs", r) for r in infra]
    return v.call("PerformClusterPowerAction", POWER_SYSTEM, mo("cluster", cl), x("spec", spec))


def vsan_update_power_status(v, cl, status):
    return v.call("UpdateClusterPowerStatus", POWER_SYSTEM, mo("cluster", cl), x("status", status))


def vsan_repair_timer(v, cl):
    r = v.call("VsanClusterGetConfig", CONFIG_SYSTEM, x("cluster", cl[1], type=cl[0], xmlns="urn:vim25")) or {}
    ext = r.get("extendedConfig") or {}
    return I(ext.get("objectRepairTimer"))


def vsan_set_repair_timer(v, cl, minutes):
    spec = x("vsanReconfigSpec", [x("modify", False), x("extendedConfig", [x("objectRepairTimer", int(minutes))], xmlns="urn:vsan")],
             xmlns="urn:vim25")
    return v.call("VsanClusterReconfig", CONFIG_SYSTEM, x("cluster", cl[1], type=cl[0], xmlns="urn:vim25"), spec)
