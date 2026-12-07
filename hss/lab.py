"""The running context of one shutdown or start: inventory, passwords, the outer target, the job, and every operation
on the nested lab (govc to a nested host or a domain's vCenter, SSH to a host or a vCenter shell, VM stop/start).

VM power operations go straight to each nested host as root: vCenter refuses them on Supervisor VMs, and the
management vCenter is not running during most of a start. Supervisor and VKS VMs are never powered on by hand:
the start restarts the Workload Control Plane service (wcp) and lets EAM and the VM operator do it.
"""
import concurrent.futures as cf
import ipaddress
import json
import os
import re
import subprocess
import time

from . import util
from .job import load_json, save_json
from .outer import govc_binary

WORKER = re.compile(r"-np-|node-pool|-workers?-")
# shutdown order; start walks it backwards. Explicit names from the inventory win over these name patterns.
TIERS = [
    ("VCF Automation", None),               # from the inventory (SDDC Manager vspClusters, type CONSUMPTION)
    ("Ops for networks", r"^(opsnet|ops-net|vrni)"),
    ("Ops collector", r"^(opscollector|ops-collector|cloudproxy|opscp)"),
    ("Ops for logs", r"^(opslogs?|ops-logs|vrli)"),
    ("License server", r"^license-"),
    ("VCF management services", None),      # from the inventory (vspClusters, type MANAGEMENT)
    ("VCF Operations", None),               # from the inventory (the VCF Operations node)
    ("NSX Edge / VNA", r"^(vna|edge)-"),
    ("NSX Manager", r"^nsx-"),
    ("SDDC Manager", r"^sddc-?manager"),
    ("Workload vCenter", r"^vc-"),
    ("Management vCenter", None),
]
VC_TIERS = ("Workload vCenter", "Management vCenter")
EARLY_TIERS = ("License server",)           # started before HA: vCenter needs the license server for the HA change
TIMEOUT = {"Management vCenter": 1500, "Workload vCenter": 1200, "VCF Automation": 1200, "VCF management services": 1200}
STOP_TIMEOUT = {"VCF management services": 600}
TIER_WORKERS = {"VCF management services": 2, "Other": 3, "VCF Operations": 1, "NSX Manager": 2}
HOST_UP_S, VC_UP_S, GUEST_UP_S = 1500, 3000, 1200
NOT_RECORDED = ("Pod", "VKS worker", "VKS control plane", "Supervisor", "vCLS")
# what ran at shutdown and how far the shutdown got; the start reverses only what this record says was done
RECORD = "power-record.json"


class Refused(RuntimeError):
    """A deliberate refusal (a safety flag not given, a gate not passed): never retried automatically."""


class Lab:
    def __init__(self, cfg, inv, creds, job, outer=None, govc_runner=None, ssh_runner=None):
        self.cfg, self.inv, self.creds, self.job, self.outer = cfg, inv, creds, job, outer
        self.b = cfg["behaviour"]
        self._govc = govc_runner or self._govc_run
        self._ssh = ssh_runner or util.ssh
        self.state_dir = job.dir
        self.set_inventory(inv)

    def set_inventory(self, inv):
        self.inv = inv
        self.dom_by_name = {d["name"]: d for d in inv["domains"]}
        self.host_fqdn = {h["ip"]: h["fqdn"] for d in inv["domains"] for h in d.get("hosts") or [] if h.get("ip")}

    # ---------------------------------------------------------------- inventory views
    def domains(self):
        """Managed domains in shutdown order (workload domains first, management last)."""
        return [d["name"] for d in self.inv["domains"] if d.get("managed")]

    def D(self, dom):
        return self.dom_by_name[dom]

    def mgmt(self):
        return next(d["name"] for d in self.inv["domains"] if d["type"] == "MANAGEMENT")

    def hosts(self, dom):
        return [h["ip"] for h in self.D(dom)["hosts"] if h.get("ip")]

    def outer_names(self, dom):
        return [h["outer_vm"] for h in self.D(dom)["hosts"] if h.get("outer_vm")]

    def vc_ip(self, dom):
        return self.D(dom)["vcenter"]["ip"]

    def has_supervisor(self, dom):
        return bool((self.D(dom).get("supervisor") or {}).get("present"))

    def router(self):
        return self.cfg["lab"]["router"]

    def known_names(self):
        """{vm name: tier} the inventory names explicitly."""
        out = {}
        m = self.mgmt()
        for d in self.inv["domains"]:
            vc = d.get("vcenter") or {}
            if vc.get("vm"):
                out[vc["vm"]] = "Management vCenter" if d["name"] == m else "Workload vCenter"
            for n in (d.get("nsx") or {}).get("nodes") or []:
                if n.get("vm"):
                    out[n["vm"]] = "NSX Manager"
            for e in d.get("edges") or []:
                out[e["name"]] = "NSX Edge / VNA"
        if (self.inv.get("sddc") or {}).get("vm"):
            out[self.inv["sddc"]["vm"]] = "SDDC Manager"
        if (self.inv.get("ops") or {}).get("vm"):
            out[self.inv["ops"]["vm"]] = "VCF Operations"
        return out

    def runtime_tier(self, name):
        for r in self.inv.get("runtimes") or []:
            if name.startswith(r["prefix"]):
                return r["tier"]
        return None

    def runtime_of_tier(self, tier):
        return next((r for r in self.inv.get("runtimes") or [] if r["tier"] == tier), None)

    # ---------------------------------------------------------------- passwords
    def esx_pw(self, ip):
        return self.creds.get(self.host_fqdn.get(ip, ip), "root")[1]

    def vc_admin(self, dom):
        vc = self.D(dom)["vcenter"]
        return self.creds.by_label(vc.get("auth"), vc["fqdn"], vc.get("sso_user") or "administrator@vsphere.local")

    def vc_root(self, dom):
        vc = self.D(dom)["vcenter"]
        return self.creds.by_label(vc.get("root_auth"), vc["fqdn"], "root")

    def nsx_admin(self, dom=None, node_fqdn=None):
        d = self.D(dom or self.mgmt())
        nsx = d.get("nsx") or {}
        return self.creds.get(node_fqdn or nsx.get("vip_fqdn") or "", "admin", aliases=[nsx.get("vip_fqdn") or ""])

    def nsx_root(self, dom, node_fqdn):
        nsx = self.D(dom).get("nsx") or {}
        return self.creds.get(node_fqdn, "root", aliases=[nsx.get("vip_fqdn") or ""])

    def secrets(self):
        return self.creds.secrets()

    # ---------------------------------------------------------------- govc / ssh
    def _govc_run(self, env, args, timeout):
        try:
            r = subprocess.run([govc_binary(), *args], env=dict(os.environ, GOVC_INSECURE="1", **env),
                               capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"govc {args[0]} timed out after {timeout} s") from None
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
        return r.stdout

    def gh(self, ip, *args, timeout=120):
        """govc straight to one nested host as root."""
        return self._govc({"GOVC_URL": f"https://{ip}", "GOVC_USERNAME": "root", "GOVC_PASSWORD": self.esx_pw(ip)},
                          list(args), timeout)

    def gv(self, dom, *args, timeout=120):
        """govc against the domain's vCenter."""
        u, p = self.vc_admin(dom)
        return self._govc({"GOVC_URL": f"https://{self.vc_ip(dom)}", "GOVC_USERNAME": u, "GOVC_PASSWORD": p}, list(args), timeout)

    def host_ssh(self, ip, cmd, timeout=120):
        rc, out = self._ssh(ip, "root", self.esx_pw(ip), cmd, timeout=timeout)
        if rc and "Connection refused" in out:
            # a freshly booted host has SSH off: turn it on through the host API and try once more
            self.job.log(f"{ip}: SSH is off, starting it")
            self.gh(ip, "host.service", "start", "TSM-SSH")
            time.sleep(3)
            rc, out = self._ssh(ip, "root", self.esx_pw(ip), cmd, timeout=timeout)
        if rc:
            raise RuntimeError(f"{ip}: {cmd.split()[0]} failed: {util.redact(out[-200:], self.secrets())}")
        return out

    def vc_shell(self, dom, cmd):
        """Run cmd in the vCenter appliance's root bash (appliancesh `shell`). The transcript is never logged whole."""
        u, p = self.vc_root(dom)
        rc, out = self._ssh(self.vc_ip(dom), u, p, feed=[("Command>", "shell"), ("#", cmd + "; echo rc=$?"),
                                                          ("\nrc=", "exit"), (2, "exit")], timeout=120)
        if "rc=0" not in out:
            raise RuntimeError(f"{self.vc_ip(dom)}: '{cmd.split(';')[0][:60]}' failed: " + util.redact(out[-200:], self.secrets()))
        return out

    def sdk_up(self, ip):
        try:
            util.http(f"https://{ip}/sdk/vimServiceVersions.xml", timeout=8, raw=True)
            return True
        except Exception:
            return False

    def wait_for(self, what, test, seconds, every=10):
        util.wait_for(what, test, seconds, every)

    # ---------------------------------------------------------------- VMs on nested hosts
    def host_vms(self, ip):
        paths = [p for p in self.gh(ip, "ls", "/ha-datacenter/vm").splitlines() if p]
        got = []
        for i in range(0, len(paths), 40):   # hosts with hundreds of vSphere pod VMs: one call times out
            got += json.loads(self.gh(ip, "vm.info", "-json", *paths[i:i + 40], timeout=300) or "{}").get("virtualMachines") or []
        out = []
        for v in got:
            cfg = v.get("config") or {}   # None on a VM the host has lost track of
            out.append({"name": v.get("name") or cfg.get("name") or "unreadable VM", "host": ip,
                        "state": (v.get("runtime") or {}).get("powerState"), "guest": cfg.get("guestId") or "",
                        "tools": (v.get("guest") or {}).get("toolsRunningStatus") == "guestToolsRunning"})
        return out

    def managed(self, dom):
        """Names of powered-on VMs the Supervisor owns (only a vCenter knows: a host does not report managedBy)."""
        paths = [p for p in self.gv(dom, "find", "/", "-type", "m", "-runtime.powerState", "poweredOn").splitlines() if p]
        out = []
        for i in range(0, len(paths), 40):
            d = json.loads(self.gv(dom, "vm.info", "-json", *paths[i:i + 40], timeout=180) or "{}")
            out += [v["name"] for v in d.get("virtualMachines") or []
                    if ((v.get("config") or {}).get("managedBy") or {}).get("extensionKey") in ("com.vmware.vcenter.wcp", "com.vmware.vim.eam")]
        return out

    def classify(self, v, owned, known=None):
        n = v["name"]
        if n.startswith("vCLS"):
            return "vCLS"
        if n.startswith("SupervisorControlPlaneVM"):
            return "Supervisor"
        if v.get("guest", "").startswith("crx"):
            return "Pod"
        if n in owned:
            return "VKS worker" if WORKER.search(n) else "VKS control plane"
        known = self.known_names() if known is None else known
        if n in known:
            return known[n]
        rt = self.runtime_tier(n)
        if rt:
            return rt
        for tier, rx in TIERS:
            if rx and re.search(rx, n):
                return tier
        return "Other"

    def layout(self, owned, doms):
        """{domain: {group: [vm]}} of what is powered on now, read from the hosts."""
        known, out = self.known_names(), {}
        for dom in doms:
            groups = {}
            for ip in self.hosts(dom):
                for v in self.host_vms(ip):
                    if v["state"] == "poweredOn":
                        groups.setdefault(self.classify(v, owned, known), []).append(v)
            out[dom] = groups
        return out

    def all_host_ips(self):
        return [ip for d in self.domains() for ip in self.hosts(d)]

    def dom_of(self, ip):
        return next((d for d in self.domains() if ip in self.hosts(d)), None)

    def locate(self, name, prefer):
        """(host, powerState) of a VM wherever it is now (HA and DRS move VMs); a running copy wins over a stale
        powered-off registration on another host."""
        p, found = "/ha-datacenter/vm/" + name, None
        others = [h for h in self.all_host_ips() if h != prefer]
        for ip in [prefer] + [h for h in others if util.tcp_up(h, 443, 2)]:
            try:
                r = json.loads(self.gh(ip, "vm.info", "-json", p, timeout=60) or "{}").get("virtualMachines") or []
            except Exception:
                continue
            if not r:
                continue
            state = (r[0].get("runtime") or {}).get("powerState")
            if state == "poweredOn":
                return ip, state
            found = found or (ip, state)
        return found or (None, None)

    def power_state(self, ip, name):
        r = json.loads(self.gh(ip, "vm.info", "-json", "/ha-datacenter/vm/" + name) or "{}").get("virtualMachines") or []
        return (r[0].get("runtime") or {}).get("powerState") if r else None

    def force_off(self, ip, name, why, always=False):
        """Hard power-off: only with allow_force_off (vSphere pods, which have no guest OS to shut down, always)."""
        now, state = self.locate(name, ip)
        if now is None or state == "poweredOff":
            return
        if not (always or self.b.get("allow_force_off")):
            raise Refused(f"{name}: {why}. Not forced off (forced power-offs are off: shut it down by hand, or run "
                          "again with --allow-force-off). Run the shutdown again to resume.")
        self.job.log(f"{name}: {why}, forcing power off" + (f" (now on {now})" if now != ip else ""))
        self.gh(now, "vm.power", "-off", "-force", "/ha-datacenter/vm/" + name, timeout=300)
        if not always:
            self.job.add_forced(f"{name}: {why}")

    def vc_guest_shutdown(self, name, ip, seconds=900):
        """A host sometimes refuses a guest shutdown ("A general system error occurred"); retry once through the
        domain's vCenter. True if the VM went off."""
        dom = self.dom_of(ip)
        if not dom or not self.sdk_up(self.vc_ip(dom)):
            return False
        try:
            paths = [x for x in self.gv(dom, "find", "/", "-type", "m", "-name", name, timeout=60).splitlines() if x]
            if not paths:
                return False
            self.gv(dom, "vm.power", "-s", paths[0], timeout=300)
            self.job.log(f"{name}: host refused the guest shutdown, vCenter accepted it")
        except Exception as e:
            self.job.log(f"{name}: guest shutdown through vCenter also refused ({str(e)[-100:]})")
            return False
        try:
            self.wait_for(f"{name} to shut down", lambda: self.locate(name, ip)[1] in (None, "poweredOff"), seconds, 15)
            return True
        except RuntimeError:
            return False

    def stop_vms(self, vms, seconds=900):
        """Guest shutdown in parallel, then wait for power-off. A VM without VMware Tools that is an NSX appliance or
        edge is shut down through the NSX API (a hard stop has torn its Corfu database before)."""
        from . import nsx

        def one(v):
            ip, state = self.locate(v["name"], v["host"])
            if ip is None:
                self.job.log(f"{v['name']}: not on any lab host any more, nothing to stop")
                return
            if ip != v["host"]:
                self.job.log(f"{v['name']}: now on {ip} (recorded on {v['host']})")
                v["host"] = ip
            if state != "poweredOn":
                return
            if v.get("guest", "").startswith("crx"):
                self.force_off(ip, v["name"], "vSphere pod", always=True)
                return
            if not v.get("tools"):
                if nsx.api_shutdown(self, v["name"]):
                    self.job.log(f"{v['name']}: VMware Tools not running, shut down through the NSX API")
                    try:
                        self.wait_for(f"{v['name']} to shut down", lambda: self.power_state(ip, v["name"]) == "poweredOff", 900, 15)
                        return
                    except RuntimeError:
                        pass
                self.force_off(ip, v["name"], "VMware Tools not running")
                return
            try:
                self.gh(ip, "vm.power", "-s", "/ha-datacenter/vm/" + v["name"], timeout=300)
            except Exception as e:
                if self.locate(v["name"], ip)[1] in (None, "poweredOff"):
                    return
                if self.vc_guest_shutdown(v["name"], ip, seconds):
                    return
                self.force_off(ip, v["name"], f"guest shutdown refused ({str(e)[-120:]})")
                return
            try:
                self.wait_for(f"{v['name']} to shut down", lambda: self.power_state(ip, v["name"]) == "poweredOff", seconds)
            except RuntimeError:
                self.force_off(ip, v["name"], f"still on after {seconds} s")
        self._parallel(one, vms, 8)

    def _parallel(self, fn, items, workers):
        """Run fn on every item; the first error is raised after all have finished (nothing is abandoned midway)."""
        errs = []
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for f in [ex.submit(fn, x) for x in items]:
                try:
                    f.result()
                except Exception as e:
                    errs.append(e)
        if errs:
            raise errs[0]

    def power_on(self, ip, name, wait=900):
        """Power on through the host. A VM that hostd registered as inaccessible while vSAN objects were still coming
        back is reloaded, and the power-on is retried until vSAN makes it usable."""
        p, t0 = "/ha-datacenter/vm/" + name, time.time()
        while True:
            r = (json.loads(self.gh(ip, "vm.info", "-json", p, timeout=60) or "{}").get("virtualMachines") or [{}])[0]
            conn = (r.get("runtime") or {}).get("connectionState")
            if (r.get("runtime") or {}).get("powerState") == "poweredOn":   # HA got there first (cold start)
                return ""
            if conn not in (None, "connected"):
                self.job.log(f"{name}: registration is {conn}, reloading it on {ip}")
                try:
                    self.host_ssh(ip, f"vim-cmd vmsvc/getallvms 2>/dev/null | awk '$2==\"{name}\"{{print $1}}' | "
                                      "while read id; do vim-cmd vmsvc/reload $id; done", timeout=180)
                except Exception as e:
                    self.job.log(f"{name}: reload did not finish ({str(e)[-100:]})")
            else:
                try:
                    return self.gh(ip, "vm.power", "-on", p, timeout=600)
                except RuntimeError as e:
                    if "current state" not in str(e) and "inaccessible" not in str(e):
                        raise
                    self.job.log(f"{name}: power-on refused ({str(e)[-80:]}), vSAN may still be rebuilding; retrying")
            if time.time() - t0 > wait:
                raise RuntimeError(f"{name}: still not usable after {wait // 60} min (registration {conn}); check vSAN objects")
            time.sleep(30)

    def start_vms(self, vms, seconds=GUEST_UP_S, workers=8):
        from . import nsx

        def one(v):
            ip, state = self.locate(v["name"], v["host"])
            if ip is None:   # replaced since the shutdown (runtime nodes are rebuilt with new names)
                self.job.log(f"{v['name']}: no longer exists on any lab host, skipped")
                return
            if ip != v["host"]:
                self.job.log(f"{v['name']}: now on {ip} (recorded on {v['host']})")
            if state != "poweredOn":
                self.power_on(ip, v["name"])
            if v.get("tools") is False:   # recorded without VMware Tools: powered on is all that can be checked
                nsx.ready(self, v["name"])
                return
            try:
                def tools_up():
                    at = self.locate(v["name"], ip)[0] or ip   # DRS may move it right after the power-on
                    r = json.loads(self.gh(at, "vm.info", "-json", "/ha-datacenter/vm/" + v["name"]) or "{}")["virtualMachines"] or [{}]
                    return r[0].get("guest", {}).get("toolsRunningStatus") == "guestToolsRunning"
                self.wait_for(f"{v['name']} tools", tools_up, seconds)
            except RuntimeError as e:
                self.job.log(f"{v['name']}: powered on, but {e}")
                self.job.add_error(v["name"], "powered on, VMware Tools not running")
            nsx.ready(self, v["name"])
        self._parallel(one, vms, workers)

    def vm_ips(self, prefix, dom=None):
        """[(vm name, management address)] of powered-on VMs whose name starts with prefix, from the domain's vCenter
        (one vm.info call). The address is the one in the vCenter's /24 when there is one."""
        dom = dom or self.mgmt()
        names = [x for x in self.gv(dom, "find", "/", "-type", "m", "-name", prefix + "*", timeout=120).split("\n") if x]
        if not names:
            return []
        net = ipaddress.ip_network(self.vc_ip(dom) + "/24", strict=False)
        out = json.loads(self.gv(dom, "vm.info", "-json", *names, timeout=180) or "{}")
        ips = []
        for v in sorted(out.get("virtualMachines") or [], key=lambda v: v.get("name") or ""):
            if (v.get("runtime") or {}).get("powerState") != "poweredOn":
                continue
            g = v.get("guest") or {}
            cand = [a for a in [g.get("ipAddress")] + [a for n in g.get("net") or [] for a in n.get("ipAddress") or []]
                    if a and ":" not in a]
            ip = next((a for a in cand if ipaddress.ip_address(a) in net), cand[0] if cand else None)
            if ip:
                ips.append((v["name"], ip))
        return ips

    # ---------------------------------------------------------------- outer side
    def outer_vm(self, name):
        return self.outer.vm(name) if self.outer else None

    def hosts_off(self, dom):
        return all((self.outer_vm(n) or {}).get("state") == "poweredOff" for n in self.outer_names(dom))

    def live_domains(self):
        return [d for d in self.domains() if not self.hosts_off(d)]

    def leaves_router(self):
        """'' when the tool powers the holorouter off and on, else why it leaves it alone."""
        if util.is_local(self.router()):
            return "the tool runs on the holorouter"
        if (self.cfg.get("behaviour") or {}).get("leave_router"):
            return "leave_router is set"
        return ""

    def router_vms(self):
        """The holorouter VMs this tool may power off and on: none when it leaves the router alone."""
        if self.leaves_router():
            return []
        return [v for v in self.outer.vms(self.cfg["lab"]["router_vms"])] if self.outer else []

    def require_router(self):
        """With the router left alone, it has to be running already."""
        why = self.leaves_router()
        if why and not util.tcp_up(self.router(), 53):
            raise Refused(f"the holorouter {self.router()} does not answer DNS and is left alone ({why}): start it first")

    def extra_vms(self):
        pf = self.cfg["lab"].get("extra_vms") or []
        return [v for v in self.outer.vms(pf)] if self.outer and pf else []

    def ensure_router(self):
        """The nested hosts are reached only through the holorouter."""
        if util.tcp_up(self.router(), 53):
            return
        self.require_router()
        net = [x for x in self.router_vms() if x["state"] != "poweredOn"]
        self.job.step(f"starting the router ({len(net)}) to reach the nested hosts")
        self.outer.power([x["path"] for x in net], "on")
        self.wait_for("DNS on the router", lambda: util.tcp_up(self.router(), 53), 600)

    # ---------------------------------------------------------------- state files
    def path(self, name):
        return os.path.join(self.state_dir, name)

    def load(self, name, default=None):
        return load_json(self.path(name), default)

    def save(self, name, d):
        save_json(self.path(name), d)

    def load_record(self):
        return self.load(RECORD, {}) or {}

    def save_record(self, rec):
        self.save(RECORD, rec)
