"""The outer target: the physical ESXi host or the vCenter the Holodeck VMs (holorouter, holo-esx-*) run on.

Everything goes through govc. On a single ESXi host the VM paths are /ha-datacenter/vm/<name>; on a vCenter they are
full inventory paths, and the physical host each VM runs on is recorded so a start can move a nested host back to it
(DRS may place it elsewhere at power-on). Moves keep the VM's resource pool or vApp (vm.migrate -pool).
"""
import concurrent.futures as cf
import json
import os
import shutil
import subprocess


class OuterError(RuntimeError):
    pass


def govc_binary():
    g = shutil.which("govc") or os.path.expanduser("~/.local/bin/govc")
    if not os.path.exists(g):
        raise OuterError("govc not found: install it (https://github.com/vmware/govmomi/releases) and put it on PATH")
    return g


def outer_password(cfg):
    o = cfg["outer"]
    if o.get("password_env") and os.environ.get(o["password_env"]):
        return os.environ[o["password_env"]]
    if o.get("password_file"):
        p = os.path.expanduser(o["password_file"])
        with open(p) as f:
            return f.read().strip()
    raise OuterError(f"no password for the outer {o['kind']} {o['url']}: set ${o.get('password_env') or 'HSS_OUTER_PASSWORD'}"
                     " or outer.password_file in the config")


class Outer:
    def __init__(self, kind, url, user, password, runner=None):
        if kind not in ("esxi", "vcenter"):
            raise OuterError(f"outer.kind must be esxi or vcenter, not {kind!r}")
        url = str(url or "").strip()
        for pre in ("https://", "http://"):
            if url.lower().startswith(pre):
                url = url[len(pre):]
        self.kind, self.url, self.user, self._pw = kind, url.split("/")[0], user, password
        self.run = runner or self._run
        self._host_names, self._rules = {}, {}

    @classmethod
    def from_config(cls, cfg, password=None, runner=None):
        o = cfg["outer"]
        return cls(o["kind"], o["url"], o["user"], password if password is not None else outer_password(cfg), runner)

    def _run(self, args, timeout):
        env = dict(os.environ, GOVC_URL=f"https://{self.url}", GOVC_USERNAME=self.user, GOVC_PASSWORD=self._pw,
                   GOVC_INSECURE="1")
        try:
            r = subprocess.run([govc_binary(), *args], env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise OuterError(f"govc {args[0]} on the outer {self.kind} timed out after {timeout} s") from None
        if r.returncode:
            raise OuterError((r.stderr or r.stdout).strip()[-300:])
        return r.stdout

    def govc(self, *args, timeout=120):
        return self.run(list(args), timeout)

    def about(self):
        return self.govc("about", "-json", timeout=30)

    def _host_name(self, ref):
        """Inventory path of a HostSystem moref (vCenter), or the host address (ESXi)."""
        if self.kind == "esxi" or not ref:
            return self.url
        if ref not in self._host_names:
            self._host_names[ref] = self.govc("ls", "-L", f"HostSystem:{ref}").strip()
        return self._host_names[ref]

    def vms(self, prefixes=None):
        """[{name, path, state, host, ips, pool, mem_mb}] of every VM, or only those whose name starts with a prefix."""
        paths = [p for p in self.govc("find", "/", "-type", "m").splitlines() if p]
        if prefixes:
            paths = [p for p in paths if p.rsplit("/", 1)[-1].startswith(tuple(prefixes))]
        out = []
        for i in range(0, len(paths), 40):
            batch = paths[i:i + 40]
            by_name = {p.rsplit("/", 1)[-1]: p for p in batch}
            d = json.loads(self.govc("vm.info", "-json", *batch, timeout=300) or "{}")
            for v in d.get("virtualMachines") or d.get("VirtualMachines") or []:
                out.append(parse_vm(v, by_name, self._host_name))
        return out

    def vm(self, name):
        """One VM by exact name, or None."""
        found = [p for p in self.govc("find", "/", "-type", "m", "-name", name).splitlines() if p]
        if not found:
            return None
        d = json.loads(self.govc("vm.info", "-json", found[0]) or "{}")
        vs = d.get("virtualMachines") or d.get("VirtualMachines") or []
        return parse_vm(vs[0], {name: found[0]}, self._host_name) if vs else None

    def state(self, name):
        v = self.vm(name)
        return v["state"] if v else None

    def power(self, paths, op, timeout=3600):
        """govc vm.power -<op> on each VM in parallel (op: on, s for guest shutdown, off). Returns {name: error}."""
        errs = {}

        def one(p):
            self.govc("vm.power", f"-{op}", "-wait=true", p, timeout=timeout)
        with cf.ThreadPoolExecutor(max_workers=16) as ex:
            futs = {ex.submit(one, p): p for p in paths}
            for f in cf.as_completed(futs):
                try:
                    f.result()
                except Exception as e:
                    errs[futs[f].rsplit("/", 1)[-1]] = str(e)[-200:]
        return errs

    def rule_hosts(self, vm_ref, host_path):
        """Host morefs an enabled DRS VM-to-host affinity rule ("should" or "must run on") puts this VM on, from the
        cluster the VM runs in; [] when no rule covers it. 2026-12-01: placing nested hosts back "where they ran at
        shutdown" undid the lab's should-rules, because DRS had moved two of them to the wrong server that day."""
        if self.kind != "vcenter" or not vm_ref or not host_path:
            return []
        cluster = host_path.rsplit("/", 1)[0]
        if cluster not in self._rules:
            try:
                c = json.loads(self.govc("object.collect", "-json", cluster, "configurationEx") or "[]")[0]["val"]
            except Exception:
                c = {}
            groups = {g.get("name"): [x.get("value") for x in (g.get("vm") or g.get("host") or [])] for g in c.get("group") or []}
            self._rules[cluster] = [(groups.get(r.get("vmGroupName")) or [], groups.get(r.get("affineHostGroupName")) or [])
                                    for r in c.get("rule") or [] if r.get("enabled") and r.get("affineHostGroupName")]
        hosts = []
        for vms, hs in self._rules[cluster]:
            if vm_ref in vms:
                hosts += [h for h in hs if h not in hosts]
        return hosts

    def host_path(self, ref):
        return self._host_name(ref)

    def migrate(self, path, host, pool):
        """vMotion to host, keeping the resource pool / vApp (without -pool govc drops it out of its vApp)."""
        if self.kind != "vcenter":
            raise OuterError("placement moves need a vCenter")
        if pool and ":" in pool and not pool.startswith("/"):   # a moref (ResourcePool:resgroup-12) -> inventory path
            pool = self.govc("ls", "-L", pool).strip()
        args = ["vm.migrate", "-host", host] + (["-pool", pool] if pool else []) + [path]
        return self.govc(*args, timeout=1800)


def parse_vm(v, by_name, host_name=lambda ref: None):
    rt, cfg, g = v.get("runtime") or {}, v.get("config") or {}, v.get("guest") or {}
    name = v.get("name") or cfg.get("name")
    ips = [g.get("ipAddress")] + [a for n in g.get("net") or [] for a in n.get("ipAddress") or []]
    pool = None
    rp = v.get("resourcePool") or {}
    if rp.get("value"):
        pool = f"{rp.get('type')}:{rp['value']}"
    return {"name": name, "path": by_name.get(name) or f"/ha-datacenter/vm/{name}", "state": rt.get("powerState"),
            "host": host_name((rt.get("host") or {}).get("value")), "pool": pool,
            "ref": (v.get("self") or {}).get("value"), "host_ref": (rt.get("host") or {}).get("value"),
            "ips": [a for a in ips if a and ":" not in a],
            "mem_mb": (cfg.get("hardware") or {}).get("memoryMB")}
