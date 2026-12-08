"""Ordered shutdown and start of a Holodeck VCF lab.

Order (Broadcom VCF 9.1 "Shutdown and Startup", KB 446899, KB 322144):
  shutdown: each workload domain completely (VKS cordon, wcp stop, VKS pause, workloads, edges, its NSX Manager, its
            hosts and vSAN, its vCenter last), then the management domain tier by tier, then the Holodeck VMs and the
            router. Workload domain vCenters and NSX Managers run in the management domain but stop with their domain.
  start:    the reverse: router, management domain (hosts, vSAN, vCenter, HA, appliances, NSX, edges, Supervisor), then
            each workload domain (its vCenter, hosts and vSAN, its NSX Manager, edges, Supervisor), then the checks.

power-record.json records what ran and how far the shutdown got; a shutdown that stopped part way resumes from it,
and the start reverses only what it says was done.
"""
import concurrent.futures as cf
import json
import re
import subprocess
import threading
import time

from . import backup, clocks, discovery, health, runtime, services, util, vim, vks, vsan
from .lab import (EARLY_TIERS, GUEST_UP_S, NOT_RECORDED, TIER_WORKERS, TIERS, TIMEOUT, STOP_TIMEOUT, VC_TIERS, VC_UP_S,
                  Refused)

SETTLE_S, SETTLE_ROUNDS = 180, 4
SETTLE_TIERS = ("VCF management services", "VCF Automation")   # runtimes whose Cluster API powers nodes back on
VSP_TIER = "VCF management services"
UI_TIERS = ("VCF Automation", "Ops for networks")   # VCF 9.1: powered off and on in the VCF Operations UI
VSP_CP_WAIT_S, VSP_CP_MIN_S = 300, 120      # KB 440862: control plane nodes, up to 5 min, then the workers
VSP_RECOVER_MIN = 25
APPLIANCE_WAIT_MIN = 15
SERVICES_SETTLE_MIN = 10   # final check of a start: how long a VCF runtime service may take to pass its own checks
RETRY_WAIT_S = 180
STUCK_TASKS = ("HostPowerMode::maintenance", "com.vmware.wcp.node.entermm")
_TRANSIENT = ("timed out", "timeout", "connection refused", "connection reset", "503", "service unavailable",
              "temporarily unavailable", "remote end closed", "broken pipe", "no route to host", "eof occurred",
              "handshake", "network is unreachable", "a general system error occurred")


def transient(e):
    """Errors worth one automatic retry (network or API glitches); the tool's own refusals are final."""
    if isinstance(e, Refused):
        return False
    m = str(e).lower()
    return isinstance(e, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)) or any(t in m for t in _TRANSIENT)


class Power:
    def __init__(self, lab):
        self.lab, self.job = lab, lab.job
        self.background = []

    # ---------------------------------------------------------------- helpers
    PLACE_HOST_CPU = 85     # % of the nested host's CPU in use
    PLACE_READY = 5         # % CPU ready per vCPU of a Supervisor control plane VM (last 5 min, 20 s samples)

    def sup_placement(self, dom):
        """Read-only. Where each running Supervisor control plane VM is, and a warning when its host is overloaded or
        the VM waits for CPU. 2026-11-30: a workload domain's only control plane VM sat on the slowest nested host at 98%
        host CPU and ~11% CPU ready; its Cluster API controllers lost their leases and crash-looped, so no VKS machine
        could be replaced. vCenter refuses to move a Supervisor VM, so this only reports.
        {"vms": [{name, host, host_cpu_pct, ready_pct}], "hosts": {name: {...}}, "warn": [text]}"""
        lab = self.lab
        hs = [p for p in lab.gv(dom, "find", "/", "-type", "h").splitlines() if p]
        h = json.loads(lab.gv(dom, "host.info", "-json", *hs) or "{}") if hs else {}
        hosts = {}
        for x in h.get("hostSystems") or h.get("HostSystems") or []:
            s = x["summary"]
            hw, q = s["hardware"], s.get("quickStats") or {}
            cap = hw["cpuMhz"] * hw["numCpuCores"]
            hosts[x["self"]["value"]] = {"name": s["config"]["name"].split(".")[0], "cap_mhz": cap,
                                         "cpu_pct": round(100 * (q.get("overallCpuUsage") or 0) / cap) if cap else None,
                                         "up": (s.get("runtime") or {}).get("connectionState") == "connected"}
        out = {"vms": [], "hosts": {v["name"]: v for v in hosts.values()}, "warn": []}
        cps = [p for p in lab.gv(dom, "find", "/", "-type", "m", "-name", "SupervisorControlPlaneVM*").splitlines() if p]
        if not cps:
            return out
        biggest = max((v["cap_mhz"] for v in hosts.values() if v["up"]), default=0)
        for v in json.loads(lab.gv(dom, "vm.info", "-json", *cps) or "{}").get("virtualMachines") or []:
            if (v.get("runtime") or {}).get("powerState") != "poweredOn":
                continue
            hv = hosts.get(((v["runtime"].get("host")) or {}).get("value"), {})
            ncpu, ready = v["config"]["hardware"].get("numCPU") or 1, None
            try:
                m = json.loads(lab.gv(dom, "metric.sample", "-json", "-n", "15", f"VirtualMachine:{v['self']['value']}",
                                      "cpu.ready.summation"))
                tot = [x for x in m["sample"][0]["value"] if x.get("instance") == ""][0]["value"]
                ready = round(sum(tot) / len(tot) / 20000 / ncpu * 100, 1)
            except Exception:
                pass
            out["vms"].append({"name": v["name"], "host": hv.get("name"), "host_cpu_pct": hv.get("cpu_pct"), "ready_pct": ready})
            why = []
            if (hv.get("cpu_pct") or 0) >= self.PLACE_HOST_CPU:
                why.append(f"host CPU {hv['cpu_pct']}%")
            if (ready or 0) >= self.PLACE_READY:
                why.append(f"CPU ready {ready}% per vCPU")
            if not why:
                continue
            small = bool(hv.get("cap_mhz")) and hv["cap_mhz"] < biggest
            idle = min((x for x in hosts.values() if x["up"] and x["name"] != hv.get("name")),
                       key=lambda x: x["cpu_pct"] or 0, default=None)
            out["warn"].append(f"{dom}: Supervisor control plane {v['name']} runs on {hv.get('name')}"
                               + (" (a smaller host)" if small else "") + f": {', '.join(why)}"
                               + (f"; {idle['name']} is at {idle['cpu_pct']}%" if idle else "")
                               + ". vCenter does not let it be moved: give the host more CPU or move other VMs off it")
        return out

    def own_vms(self, dom, groups):
        """(vCenter VMs, NSX Manager VMs) of a workload domain among the management domain's VMs ({tier: [vm]})."""
        d = self.lab.D(dom)
        if d["type"] == "MANAGEMENT" or not groups:
            return [], []
        vc = (d.get("vcenter") or {}).get("vm")
        nodes = {n.get("vm") for n in (d.get("nsx") or {}).get("nodes") or []}
        return ([v for v in groups.get("Workload vCenter", []) if v["name"] == vc],
                [v for v in groups.get("NSX Manager", []) if v["name"] in nodes])

    def sup(self, dom):
        try:
            ip, pw = vks.access(lambda c: self.lab.vc_shell(dom, c))
        except Exception as e:   # the transcript holds the Supervisor root password: never pass its text on
            raise RuntimeError(f"the {dom} vCenter gave no Supervisor address and password ({type(e).__name__})") from None
        return vks.Sup(ip, pw, self.lab._ssh)

    def vks_cordon(self, dom, quiet=False):
        """Cordon every VKS node while the Supervisor still runs; returns the session for vks_pause (None if down).
        Never raises: a Supervisor that is down must not stop a shutdown."""
        self.job.step(f"{dom}: cordoning the VKS cluster nodes")
        try:
            s = self.sup(dom)
            bad = vks.cordon(self.lab, dom, s)
        except Exception as e:
            s, bad = None, [str(e)[-160:]]
        if bad:
            self.job.log(f"{dom}: VKS nodes not all cordoned: {'; '.join(bad)[:300]}")
            if not quiet:
                self.job.add_error(f"{dom} VKS preparation", "nodes not cordoned: " + "; ".join(bad)[:250])
        return s

    def vks_pause(self, dom, s, quiet=False):
        if s is None:
            return
        self.job.step(f"{dom}: pausing the VKS clusters")
        try:
            bad = vks.pause(self.lab, dom, s)
        except Exception as e:
            bad = [str(e)[-160:]]
        if bad and not quiet:
            self.job.add_error(f"{dom} VKS preparation", "clusters not paused: " + "; ".join(bad)[:250])

    def vks_resume(self, dom, wait_s, final=False):
        if not vks.pending(self.lab, dom):
            return
        self.job.step(f"{dom}: reactivating the VKS clusters (unpause, uncordon)")
        try:
            left = vks.resume(self.lab, dom, self.sup(dom), wait_s)
        except Exception as e:
            left = str(e)[-160:]
        if not left:
            self.job.log(f"{dom}: VKS clusters unpaused and their nodes uncordoned")
        elif final:
            self.job.add_error(f"{dom} VKS", f"{left}. Retry with: holodeck-startup-shutdown vks-resume {dom}"[:300])
        else:
            self.job.log(f"{dom}: VKS not reactivated yet ({left}); tried again at the end of the start")

    def runtime_graceful(self, dom, tier, vms):
        """Broadcom KB 440874: the runtime scales its services down through its own API before the node VMs are
        guest-shut. False = not used (refused, API down, still recovering): the plain guest shutdown follows."""
        r = self.lab.runtime_of_tier(tier)
        if not r or not any(self.lab.locate(v["name"], v["host"])[1] == "poweredOn" for v in vms):
            return False
        self.job.step(f"{dom}: asking {tier} to shut its services down ({r['name']} runtime API, KB 440874)")
        pw = self.lab.creds.get(r["fqdn"], runtime.USER)[1]
        try:
            ips = [ip for _, ip in self.lab.vm_ips(r["prefix"])]
            ok, msg = runtime.shutdown(ips, pw, r["name"], self.job.log,
                                       ready=lambda: runtime.recovering(runtime.recovery(ips, pw, self.lab._ssh)))
        except Exception as e:
            ok, msg = False, str(e)[-150:]
        self.job.log(f"{dom}: {r['name']}: {msg}")
        if not ok:
            self.job.add_error(f"{tier} runtime shutdown", f"not used, nodes stopped with a guest shutdown instead: {msg}")
        return ok

    def settle_off(self, dom, vms, what):
        """A runtime's Cluster API controller can power nodes back on right after their guest shutdown: keep stopping
        whatever comes back until the tier stays off for SETTLE_S."""
        names = {v["name"] for v in vms}
        hosts = self.lab.hosts(dom)
        for rnd in range(1, SETTLE_ROUNDS + 1):
            back, end = [], time.time() + SETTLE_S
            while time.time() < end and not back:
                back = [v for ip in hosts if util.tcp_up(ip, 443, 2) for v in self.lab.host_vms(ip)
                        if v["name"] in names and v["state"] == "poweredOn"]
                if not back:
                    time.sleep(20)
            if not back:
                return []
            self.job.step(f"{dom}: {len(back)} {what} VM(s) powered back on, stopping again (round {rnd}): "
                          f"{', '.join(v['name'] for v in back)[:150]}")
            self.lab.stop_vms(back, 300)
        left = [v["name"] for ip in hosts for v in self.lab.host_vms(ip) if v["name"] in names and v["state"] == "poweredOn"]
        if left:
            self.job.add_error(f"{dom} {what}", f"still powered back on after {SETTLE_ROUNDS} rounds: {', '.join(left)}")
        return left

    def ops_call(self, body, timeout):
        ops = self.lab.inv["ops"]
        u, p = self.lab.creds.get(ops["fqdn"], "admin")
        import base64
        util.http(f"https://{ops['ip']}/casa/sysadmin/cluster/online_state", "POST",
                  {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}, body, timeout=timeout)

    def ops_offline(self, rec):
        """VCF Operations: take the cluster offline first, then shut the node down."""
        if not (self.lab.inv.get("ops") or {}).get("ip"):
            return
        st = health.ops_state(self.lab)
        if st != "ONLINE":
            self.job.log(f"VCF Operations: cluster state {st}, not taking it offline")
            return
        self.job.step("taking the VCF Operations cluster offline")
        try:
            self.ops_call({"online_state": "OFFLINE", "online_state_reason": "lab shutdown"}, 900)
        except Exception as e:
            self.job.log(f"VCF Operations: offline request failed ({str(e)[-120:]}), shutting it down anyway")
            return
        rec["ops_offline"] = True
        self.lab.save_record(rec)
        try:
            self.lab.wait_for("VCF Operations cluster OFFLINE", lambda: health.ops_state(self.lab) == "OFFLINE", 900, 20)
        except RuntimeError:
            self.job.log("VCF Operations: not OFFLINE after 15 min, shutting it down anyway")

    def ops_online(self, rec):
        if not rec.get("ops_offline"):
            return
        self.job.step("bringing the VCF Operations cluster online")
        try:
            self.lab.wait_for("VCF Operations API", lambda: health.ops_state(self.lab) is not None, 1800, 30)
            if health.ops_state(self.lab) != "ONLINE":
                self.ops_call({"online_state": "ONLINE", "online_state_reason": "lab start"}, 1800)
                self.lab.wait_for("VCF Operations cluster ONLINE", lambda: health.ops_state(self.lab) == "ONLINE", 1800, 30)
            rec.pop("ops_offline", None)
            self.lab.save_record(rec)
        except Exception as e:
            self.job.add_error("VCF Operations", f"cluster not online ({str(e)[-120:]}): Admin UI > Cluster Management > Bring Online")

    def stop_workloads(self, dom, groups):
        # Supervisor first: while it runs it restarts anything stopped below it (KB 446899)
        for g, what in (("Supervisor", "Supervisor control plane"), ("VKS worker", "VKS workers"),
                        ("VKS control plane", "VKS control planes"), ("Pod", "vSphere pods"), ("Other", "other VMs")):
            if groups.get(g):
                self.job.step(f"{dom}: shutting down {what} ({len(groups[g])})")
                self.lab.stop_vms(groups[g])

    def clusters(self, doms):
        out = {}
        for dom in doms:
            found = [c for c in self.lab.gv(dom, "find", "/", "-type", "c").splitlines() if c]
            want = self.lab.D(dom).get("cluster", {}).get("name")
            pick = [c for c in found if c.rsplit("/", 1)[-1] == want] or found
            if len(pick) != 1:
                raise Refused(f"{dom}: expected one cluster, found {found}")
            out[dom] = pick[0]
        return out

    def set_ha(self, dom, cluster, on):
        t0 = time.time()
        while True:   # right after a vCenter boots the HA change can fail with "License not available"
            try:
                return self.lab.gv(dom, "cluster.change", f"-ha-enabled={'true' if on else 'false'}", cluster, timeout=600)
            except RuntimeError as e:
                if "icense" not in str(e) or time.time() - t0 > 900:
                    raise
                self.job.log(f"{dom}: vCenter license service not ready yet, retrying the HA change in 30 s")
                time.sleep(30)

    def ha_states(self, dom, cluster):
        out = []
        for line in self.lab.gv(dom, "find", cluster, "-type", "h").splitlines():
            if line:
                v = json.loads(self.lab.gv(dom, "object.collect", "-json", line, "runtime.dasHostState", timeout=60))[0]["val"]
                out.append((v or {}).get("state"))
        return out

    def vpxd_restart(self, dom, why):
        if not self.lab.b.get("allow_repairs"):
            self.job.add_error(f"{dom} vCenter", f"{why}; a vpxd restart would clear it (repairs are off: run with "
                                                 "--allow-repairs, or restart vpxd by hand)")
            return False
        self.job.log(f"{dom}: {why}: restarting vpxd")
        self.lab.vc_shell(dom, "vmon-cli -r vpxd")
        time.sleep(60)
        self.lab.wait_for(f"{dom} vCenter after the vpxd restart",
                          lambda: self.lab.sdk_up(self.lab.vc_ip(dom)) and bool(self.lab.gv(dom, "find", "/", "-type", "c").strip()), 900, 20)
        return True

    def stuck_host_tasks(self, dom, older_s=300):
        """{host: [task]} of maintenance-mode tasks running for a while (vCenter then counts the host as not active)."""
        c, out = vsan.vc(self.lab, dom), {}
        now = vim.server_time(c)
        for h, name in vim.cluster_hosts(c, vsan.cluster(self.lab, dom, c)):
            for i in vim.recent_tasks(c, h):
                if i["state"] == "running" and i["descriptionId"] in STUCK_TASKS and i["startTime"] \
                        and vim.iso_seconds(i["startTime"], now) > older_s:
                    out.setdefault(name.split(".")[0], []).append(i["descriptionId"])
        return out

    def clear_mm_tasks(self, dom):
        """Hosts powered off in maintenance mode start a HostPowerMode::maintenance task at boot that can hang; it blocks
        the exit from maintenance mode and the HA agent install. Cancel it; a vpxd restart (a repair) if that fails."""
        if not self.lab.sdk_up(self.lab.vc_ip(dom)):
            return
        try:
            stuck = self.stuck_host_tasks(dom, 0)
        except Exception as e:
            self.job.log(f"{dom}: could not read host tasks ({str(e)[-100:]})")
            return
        if not stuck:
            return
        self.job.step(f"{dom}: maintenance-mode tasks left from the boot ({'; '.join(f'{h}: {t}' for h, t in stuck.items())}), clearing them")
        c = vsan.vc(self.lab, dom)
        for h, _ in vim.cluster_hosts(c, vsan.cluster(self.lab, dom, c)):
            for i in vim.recent_tasks(c, h):
                if i["state"] == "running" and i["descriptionId"] in STUCK_TASKS and i["cancelable"]:
                    try:
                        c.call("CancelTask", i["ref"])
                    except Exception as e:
                        self.job.log(f"{dom}: cancel of {i['descriptionId']} refused ({str(e)[-80:]})")
        time.sleep(20)
        if self.stuck_host_tasks(dom, 0):
            self.vpxd_restart(dom, "maintenance-mode tasks that cannot be cancelled")

    def ensure_ha(self, dom, cluster):
        """HA enabled but no agent on any host: admission control then refuses every power-on. Repair: hanging
        maintenance-mode tasks (vpxd restart, a repair), HA off/on, then Reconfigure for vSphere HA on each host."""
        ok = ("master", "connectedToMaster")
        agents = lambda: all(x in ok for x in self.ha_states(dom, cluster))   # noqa: E731
        try:
            self.lab.wait_for(f"{dom} HA agents", agents, 300, 20)
            return
        except RuntimeError:
            pass
        self.job.step(f"{dom}: HA agents not running ({self.ha_states(dom, cluster)}), repairing HA")
        try:
            stuck = self.stuck_host_tasks(dom, 120)
            if stuck:
                self.vpxd_restart(dom, f"maintenance-mode tasks hanging ({stuck})")
        except Exception as e:
            self.job.log(f"{dom}: could not read host tasks ({str(e)[-100:]})")
        self.set_ha(dom, cluster, False)
        time.sleep(20)
        self.set_ha(dom, cluster, True)
        try:
            self.lab.wait_for(f"{dom} HA agents", agents, 300, 20)
            return
        except RuntimeError:
            pass
        self.reconfigure_das_hosts(dom)
        self.lab.wait_for(f"{dom} HA agents", agents, 600, 20)

    def reconfigure_das_hosts(self, dom):
        c = vsan.vc(self.lab, dom)
        for h, name in vim.cluster_hosts(c, vsan.cluster(self.lab, dom, c)):
            try:
                c.wait_task(c.call("ReconfigureHostForDAS_Task", h), 900, 5)
                state = "success"
            except Exception as e:
                state = f"error ({str(e)[-100:]})"
            self.job.log(f"{dom}: {name.split('.')[0]} reconfigure for vSphere HA: {state}")

    def cp_vms_on(self, dom):
        paths = [p for p in self.lab.gv(dom, "find", "/", "-type", "m", "-name", "SupervisorControlPlaneVM*").splitlines() if p]
        return bool(paths) and all(json.loads(self.lab.gv(dom, "object.collect", "-json", p, "runtime.powerState"))[0]["val"] == "poweredOn" for p in paths)

    def wcp_started(self, dom):
        try:
            self.lab.vc_shell(dom, "vmon-cli -s wcp | grep -q 'RunState: STARTED'")
            return True
        except Exception:
            return False

    def supervisor_cp_on(self, dom, cluster, wait_s=900):
        """VCF 9.1 "Start the Supervisor Control Plane Nodes": power the control plane VMs on from the ESX host they are
        registered on (wcp, started just before, would also have EAM do it). When they still do not come up: stop wcp,
        clear hanging maintenance-mode tasks, HA off/on (clears failover holds on the control plane), start wcp, wait.
        True when they are on."""
        self.cp_power_on_from_host(dom)
        self.job.step(f"{dom}: waiting for the Supervisor control plane VM")
        try:
            self.lab.wait_for(f"{dom} Supervisor control plane", lambda: self.cp_vms_on(dom), wait_s, 30)
            self.job.log(f"{dom}: Supervisor control plane is powered on")
            return True
        except RuntimeError:
            pass
        self.job.step(f"{dom}: Supervisor control plane still off after {wait_s // 60} min, repairing")
        self.lab.vc_shell(dom, "vmon-cli -k wcp")
        try:
            try:
                stuck = self.stuck_host_tasks(dom)
                if stuck:
                    self.vpxd_restart(dom, f"maintenance-mode tasks hanging ({stuck})")
            except Exception as e:
                self.job.log(f"{dom}: could not read host tasks ({str(e)[-100:]})")
            time.sleep(120)
            self.job.step(f"{dom}: reconfiguring HA (clears failover holds on the control plane)")
            self.set_ha(dom, cluster, False)
            time.sleep(30)
            self.set_ha(dom, cluster, True)
            self.ensure_ha(dom, cluster)
        except Exception as e:
            self.job.add_error(f"{dom} HA", f"HA repair for the Supervisor failed: {str(e)[-150:]}")
        finally:   # wcp is never left stopped
            self.job.step(f"{dom}: starting the Supervisor service (wcp) again")
            self.lab.vc_shell(dom, "vmon-cli -r wcp")
        try:
            self.lab.wait_for(f"{dom} Supervisor control plane", lambda: self.cp_vms_on(dom), wait_s, 30)
            return True
        except RuntimeError:
            self.job.add_error(f"{dom} Supervisor", "control plane VM still off after the automatic repair")
            return False

    VC_SVC_LIST = ("for s in $(service-control --status 2>/dev/null | sed -n '/^Stopped:/{n;p}'); do "
                   "t=$(vmon-cli -s ${s#vmware-} 2>/dev/null | grep -i -m1 starttype | tr -d ' '); echo \"SVC $s $t\"; done")

    def vc_services(self, dom, wait_s=600):
        """2026-12-01: after a slow boot vc-wld01-a left four services that start automatically stopped
        (certificateauthority, certificatemanagement, infraprofile, topologysvc); wcp then stayed CONFIGURING ("Unable
        to get TLS certificate for vCenter HTTP Reverse Proxy ... 503"). Start them (in the background on the vCenter:
        a start can take minutes) and wait until they run."""
        lab, job = self.lab, self.job
        try:
            out = lab.vc_shell(dom, self.VC_SVC_LIST)
        except Exception as e:
            job.log(f"{dom}: vCenter services not listed ({str(e)[-100:]})")
            return
        # wcp is left out: the start stops it on purpose and starts it itself, after the NSX ports (nsx_ports_before_wcp)
        stopped = sorted({line.split()[1] for line in out.splitlines()
                          if line.startswith("SVC ") and "AUTOMATIC" in line.upper() and len(line.split()) > 1} - {"wcp", "vmware-wcp"})
        if not stopped:
            return
        job.step(f"{dom}: vCenter services that start automatically are stopped, starting them: {', '.join(stopped)}")
        lab.vc_shell(dom, f"nohup service-control --start {' '.join(stopped)} > /tmp/hss-svc-start.out 2>&1 & true")
        end = time.time() + wait_s
        while time.time() < end:
            time.sleep(30)
            try:
                st = lab.vc_shell(dom, f"service-control --status {' '.join(stopped)} 2>/dev/null")
            except Exception:
                continue
            if "Running:" in st and all(x in st.split("Running:", 1)[1].split("Stopped:")[0].split("StartPending:")[0] for x in stopped):
                job.log(f"{dom}: vCenter services running again: {', '.join(stopped)}")
                return
        job.add_error(f"{dom} vCenter services", f"still not running after {wait_s // 60} min: {', '.join(stopped)} "
                                                 "(service-control --start on the vCenter)")

    def supervisor_up(self, dom):
        try:
            if not self.cp_vms_on(dom):
                return False
            s = health.supervisor_status(self.lab, dom)
            return bool(s) and (s[0], s[1]) == ("RUNNING", "READY")
        except Exception:
            return False

    def cp_power_on_from_host(self, dom):
        lab = self.lab
        try:
            cps = [v for ip in lab.hosts(dom) for v in lab.host_vms(ip)
                   if v["name"].startswith("SupervisorControlPlaneVM") and v["state"] != "poweredOn"]
        except Exception as e:
            self.job.log(f"{dom}: control plane VMs not listed on the hosts ({str(e)[-100:]})")
            return
        if not cps:
            return
        self.job.step(f"{dom}: powering on the Supervisor control plane VM(s) from their host "
                      f"({', '.join(v['name'] for v in cps)}; VCF 9.1 'Start the Supervisor Control Plane Nodes')")
        for v in cps:
            try:
                lab.power_on(v["host"], v["name"])
            except Exception as e:
                self.job.log(f"{v['name']}: power-on from the host refused ({str(e)[-120:]}); waiting for EAM")

    def restart_cluster(self, dom, rec, vms):
        """Start side of the vSAN wizard path (VCF 9.1 "Start vSAN and the ESX Hosts" / "Restart the vSAN Clusters"):
        the hosts are on; the management vCenter comes back by itself on its host (vms: the management domain's record,
        to power it on if it does not); then Restart Cluster, then hosts out of maintenance mode if any are left in it."""
        lab, job, ds = self.lab, self.job, rec["domains"][dom]
        job.step(f"{dom}: waiting for the hosts")
        for ip in lab.hosts(dom):
            lab.wait_for(f"{ip} to answer", lambda: lab.gh(ip, "about", timeout=20) is not None, 1500, 15)
        mvc = vms.get("Management vCenter") or []
        if mvc:
            job.step(f"{dom}: waiting for the management vCenter to start on its own (vSAN wizard restart)")
            try:
                lab.wait_for("management vCenter VM", lambda: all(lab.locate(v["name"], v["host"])[1] == "poweredOn" for v in mvc),
                             1200, 30)
            except RuntimeError:
                job.log(f"{dom}: the management vCenter did not start on its own in 20 min, powering it on")
            lab.start_vms(mvc, VC_UP_S)
        job.step(f"{dom}: waiting for the vCenter API")
        lab.wait_for(f"{dom} vCenter API", lambda: lab.sdk_up(lab.vc_ip(dom)), VC_UP_S, 20)
        if ds.get("wizard_off", True):
            cl = rec["clusters"].get(dom) or self.clusters([dom])[dom]
            vsan.wizard_on(lab, dom, rec, ensure_ha=lambda: self.ensure_ha(dom, cl))
        self.exit_mm(dom)

    UI_STEPS = {"VCF Automation": "VCF Automation", "Ops for networks": "VCF Operations for networks"}

    def ui_power(self, dom, tier, vms, op):
        """VCF 9.1 documents VCF Automation and VCF Operations for networks power-off and power-on only in the VCF
        Operations UI, with no API. At a terminal (behaviour.interactive) the tool asks the user to do it there and then
        checks the VMs; True when it was done that way. Without a terminal (web page) False: the caller uses its own
        method (VCF Automation: the runtime API, KB 440874; Ops for networks: guest shutdown / power-on)."""
        lab, job = self.lab, self.job
        if not lab.b.get("interactive"):
            job.log(f"{dom}: {tier}: no terminal for the VCF Operations UI step, using the tool's method")
            return False
        want = "poweredOff" if op == "off" else "poweredOn"
        name = self.UI_STEPS.get(tier, tier)
        ops = (lab.inv.get("ops") or {}).get("fqdn") or "<VCF Operations>"
        job.step(f"{dom}: {name}: power {op} in the VCF Operations UI (VCF 9.1 documented method)")
        while True:
            print(f"\n  In VCF Operations (https://{ops}), as an administrator:\n"
                  f"    Build > Lifecycle > VCF Management Components > Components > {name}\n"
                  f"    Actions > State management > Power {op}; confirm, and wait for the task to finish.\n"
                  f"  VMs: {', '.join(v['name'] for v in vms)}", flush=True)
            ans = input("  Press Enter when the task has finished, or type 'tool' to let this tool do it: ").strip().lower()
            if ans == "tool":
                job.log(f"{dom}: {name}: the user chose the tool's method")
                return False
            states = {v["name"]: lab.locate(v["name"], v["host"])[1] for v in vms}
            left = [n for n, st in states.items() if st not in (want, None)]
            if not left:
                job.log(f"{dom}: {name}: powered {op} through VCF Operations")
                return True
            print(f"  Not done yet: {', '.join(left)} still {'on' if op == 'off' else 'off'}.", flush=True)

    def supervisor_ready(self, dom):
        """Wait for RUNNING / READY; a spherelet restart (a repair) when the nodes stopped posting status."""
        try:
            self.lab.wait_for(f"{dom} Supervisor RUNNING", lambda: health.supervisor_status(self.lab, dom)[0] == "RUNNING", 1500, 30)
            self.lab.wait_for(f"{dom} Supervisor READY", lambda: health.supervisor_status(self.lab, dom)[1] == "READY", 300, 30)
            self.job.log(f"{dom}: Supervisor RUNNING / READY")
            return
        except RuntimeError:
            pass
        try:
            cs, ks, msgs = health.supervisor_status(self.lab, dom) or (None, None, ["no Supervisor found"])
        except Exception as e:
            self.job.add_error(f"{dom} Supervisor", f"status not readable: {str(e)[-150:]}")
            return
        if cs == "RUNNING" and any("Kubelet stopped posting" in m for m in msgs):
            # the hosts' spherelet kept talking to the old control plane; a restart fixes it within a minute
            if self.lab.b.get("allow_repairs"):
                self.job.step(f"{dom}: restarting spherelet on the hosts (nodes not posting status)")
                for ip in self.lab.hosts(dom):
                    self.lab.host_ssh(ip, "/etc/init.d/spherelet restart", timeout=180)
                try:
                    self.lab.wait_for(f"{dom} Supervisor READY", lambda: health.supervisor_status(self.lab, dom)[1] == "READY", 600, 30)
                    return
                except RuntimeError:
                    try:
                        cs, ks, msgs = health.supervisor_status(self.lab, dom) or (cs, ks, msgs)
                    except Exception:
                        pass
            else:
                msgs = ["nodes not posting status: '/etc/init.d/spherelet restart' on each host fixes it (or --allow-repairs)"] + msgs
        self.job.add_error(f"{dom} Supervisor", f"{cs} / {ks}: {'; '.join(msgs)[:220]}")

    # ---------------------------------------------------------------- NSX ports (2026-11-30 finding)
    def nsx_nic_vms(self, dom):
        """VMs with an adapter on an NSX segment (the adapter carries the VIF id as externalId), pods left out."""
        out = []
        for o in util.json_stream(self.lab.gv(dom, "object.collect", "-json", "-type", "m", "/", "name", "runtime.powerState",
                                              "config.guestId", "config.hardware.device", timeout=300)):
            v = {c["name"]: c.get("val") for c in o.get("changeSet") or []}
            devs = v.get("config.hardware.device") or []
            devs = (devs.get("_value") or []) if isinstance(devs, dict) else devs
            nics = [x for x in devs if x.get("externalId") and "macAddress" in x]
            if not nics or not v.get("name") or str(v.get("config.guestId") or "").startswith("crx"):
                continue
            down = [f"ethernet-{x['unitNumber'] - 7}" for x in nics if x.get("unitNumber") is not None
                    and (x.get("connectable") or {}).get("startConnected") and not (x.get("connectable") or {}).get("connected")]
            out.append({"name": v["name"], "ref": f"{o['obj']['type']}:{o['obj']['value']}",
                        "on": v.get("runtime.powerState") == "poweredOn", "down": down})
        return out

    def nsx_port_reload(self, dom, names):
        """`vim-cmd vmsvc/reload` on the hosts for these VMs. A VM adapter on an NSX segment needs a host port tied to
        its VIF; hostd asks the NSX agent for it at register, vMotion, reload and hostd start, NOT at a power-on. At a lab
        start the hosts boot before any NSX Manager runs, the request fails and is dropped for good, and every later
        power-on starts the adapter disconnected. A reload with the NSX Manager up creates the port in under a second."""
        names, done = set(names), []
        for ip in self.lab.hosts(dom):
            if not names - set(done):
                break
            try:
                rows = re.findall(r"^(\d+)\s+(.+?)\s+\[[^\]]+\] ", self.lab.host_ssh(ip, "vim-cmd vmsvc/getallvms 2>/dev/null"), re.M)
                ids = [(i, n) for i, n in rows if n in names and n not in done]
                if ids:
                    self.lab.host_ssh(ip, "; ".join(f"vim-cmd vmsvc/reload {i}" for i, _ in ids), timeout=60 + 10 * len(ids))
                    done += [n for _, n in ids]
            except Exception as e:
                self.job.log(f"{ip}: NSX port reload failed ({str(e)[-120:]})")
        return done

    def nsx_ports_before_wcp(self, dom):
        try:
            todo = [v["name"] for v in self.nsx_nic_vms(dom) if not v["on"]]
            if not todo:
                return
            self.job.step(f"{dom}: asking the hosts for the NSX ports of {len(todo)} powered-off VM(s) before the Supervisor starts")
            done = self.nsx_port_reload(dom, todo)
            self.job.log(f"{dom}: NSX ports requested for {len(done)} of {len(todo)} VM(s)")
            time.sleep(15)
        except Exception as e:
            self.job.log(f"{dom}: NSX port request before the Supervisor start skipped ({str(e)[-120:]})")

    def cp_nics_down(self, dom):
        return {v["name"]: v["down"] for v in self.nsx_nic_vms(dom) if v["on"] and v["down"] and v["name"].startswith("SupervisorControlPlaneVM")}

    def fix_nsx_nics(self, dom):
        """Running VMs other than the Supervisor control plane (VKS nodes accept a connect) with a disconnected NSX
        adapter: reload on the host, then connect the adapter."""
        try:
            bad = [v for v in self.nsx_nic_vms(dom) if v["on"] and v["down"] and not v["name"].startswith("SupervisorControlPlaneVM")]
            if not bad:
                return
            self.job.step(f"{dom}: {len(bad)} running VM(s) with a disconnected NSX adapter, reconnecting")
            self.nsx_port_reload(dom, [v["name"] for v in bad])
            time.sleep(15)
            for v in bad:
                for a in v["down"]:
                    try:
                        self.lab.gv(dom, "device.connect", "-vm", v["ref"], a)
                    except Exception as e:
                        self.job.log(f"{v['name']}: connecting {a} refused ({str(e)[-100:]})")
            time.sleep(15)
            left = {v["name"]: v["down"] for v in self.nsx_nic_vms(dom) if v["on"] and v["down"] and v["name"] in {b["name"] for b in bad}}
            if left:
                self.job.add_error(f"{dom} NSX adapters", "still disconnected: " + "; ".join(f"{n}: {', '.join(a)}" for n, a in left.items())[:250])
        except Exception as e:
            self.job.add_error(f"{dom} NSX adapters", f"check or repair failed: {str(e)[-150:]}")

    def fix_supervisor_nics(self, dom):
        """A Supervisor control plane VM that started with a disconnected NSX adapter (config ERROR "Failed to
        reconcile ifaces"): it cannot be connected or moved by hand. Repair (needs allow_repairs): stop wcp, guest
        shutdown, reload on its host, start wcp; EAM powers it on with the port in place."""
        try:
            time.sleep(30)
            bad = self.cp_nics_down(dom)
            if not bad:
                return
            what = "; ".join(f"{n}: {', '.join(a)}" for n, a in bad.items())
            if not self.restart_cp(dom, list(bad), f"started with a disconnected NSX adapter ({what})"):
                return
            time.sleep(60)
            left = self.cp_nics_down(dom)
            if left:
                self.job.add_error(f"{dom} Supervisor", "control plane VM adapter still disconnected after the restart")
        except Exception as e:
            self.job.add_error(f"{dom} Supervisor", f"adapter check or repair failed: {str(e)[-150:]}")

    def restart_cp(self, dom, names, why):
        """Restart Supervisor control plane VMs the way wcp expects (needs allow_repairs): stop wcp, guest shutdown,
        reload on the host, start wcp; EAM powers them on and wcp hands them their keys. True when it ran."""
        if not self.lab.b.get("allow_repairs"):
            self.job.add_error(f"{dom} Supervisor", f"control plane VM {why}; run with --allow-repairs to restart it through wcp")
            return False
        self.job.step(f"{dom}: Supervisor control plane VM {why}, restarting it through wcp")
        self.lab.vc_shell(dom, "vmon-cli -k wcp")
        try:
            self.lab.stop_vms([v for ip in self.lab.hosts(dom) for v in self.lab.host_vms(ip) if v["name"] in names and v["state"] == "poweredOn"])
            self.nsx_port_reload(dom, names)
            time.sleep(15)
        finally:   # wcp is never left stopped, even when the guest shutdown was refused
            self.lab.vc_shell(dom, "vmon-cli -r wcp")
        self.lab.wait_for(f"{dom} Supervisor control plane", lambda: self.cp_vms_on(dom), 900, 30)
        return True

    def cp_without_keys(self, dom):
        """Running control plane VMs still waiting for their key: hypercrypt waits ("Keys not present in
        /dev/shm/secret"), so kubelet, etcd and the API never start, the Supervisor stays CONFIGURING and its VIP is
        down. Read on each VM's own address."""
        _, pw = vks.access(lambda c: self.lab.vc_shell(dom, c))
        out = []
        for name, ip in self.lab.vm_ips("SupervisorControlPlaneVM", dom):
            rc, txt = self.lab._ssh(ip, "root", pw, "echo kubelet=$(systemctl is-active kubelet); "
                                    "journalctl -b -u hypercrypt --no-pager 2>/dev/null | tail -3", timeout=60)
            if "kubelet=active" not in txt and "Keys not present" in txt:
                out.append(name)
        return out

    def catalog_gap(self, dom):
        """The Supervisor version wcp cannot find in the vCenter's catalog, or None. After a vCenter upgrade without a
        Supervisor upgrade, wcp aborts every sync on it before it uploads the control plane's key, so a control plane
        that boots (any cold start) waits for its key forever. Seen 2026-10-16 (wld01-a, vCenter 9.1.1) and 2026-12-07
        (mgmt-a, vCenter 9.1.2, Supervisor vsc9.1.1.0). Restarting wcp, EAM or vpxd, or the VM, does not help."""
        out = self.lab.vc_shell(dom, "tail -n 20000 /var/log/vmware/wcp/wcpsvc.log | grep 'not found in catalog' | tail -1")
        m = re.search(r"supervisor version (\S+) not found in catalog", out)
        return m.group(1) if m else None

    def supervisor_keys_stuck(self, dom):
        """True (and a job error saying why and what to do) when the control plane waits for a key wcp will not send."""
        try:
            waiting = self.cp_without_keys(dom)
            if not waiting:
                return False
            gap = self.catalog_gap(dom)
            why = (f"Supervisor version {gap} is not in the vCenter's catalog (vCenter upgraded without the Supervisor): wcp "
                   "aborts every sync before it hands over the control plane key, and no restart changes that"
                   if gap else "wcp has not handed over the control plane key")
            self.job.add_error(f"{dom} Supervisor", f"{', '.join(waiting)} waiting for its key: {why}. See docs/lessons-learned.md")
            return True
        except Exception as e:
            self.job.log(f"{dom}: control plane key check not possible ({str(e)[-120:]})")
            return False

    # ---------------------------------------------------------------- maintenance mode, placement
    def in_mm(self, ip):
        return json.loads(self.lab.gh(ip, "host.info", "-json", timeout=60))["hostSystems"][0]["runtime"]["inMaintenanceMode"]

    def exit_mm(self, dom):
        """Out of maintenance mode through vCenter when it answers (so vCenter and wcp see the change), else esxcli."""
        hosts = [ip for ip in self.lab.hosts(dom) if self.in_mm(ip)]
        if not hosts:
            return
        self.job.step(f"{dom}: exiting maintenance mode ({len(hosts)})")
        if self.lab.sdk_up(self.lab.vc_ip(dom)):
            fq = {ip: self.lab.host_fqdn.get(ip, ip) for ip in hosts}
            for line in self.lab.gv(dom, "find", "/", "-type", "h").splitlines():
                name = line.rsplit("/", 1)[-1]
                for ip in hosts:
                    if name in (ip, fq[ip]) or name.split(".")[0] == fq[ip].split(".")[0]:
                        try:
                            self.lab.gv(dom, "host.maintenance.exit", "-timeout", "600", line, timeout=660)
                        except RuntimeError as e:
                            if "not in maintenance mode" not in str(e):
                                raise
        for ip in hosts:
            if self.in_mm(ip):
                self.lab.host_ssh(ip, "esxcli system maintenanceMode set -e false", timeout=600)

    def fix_placement(self, dom, rec):
        """vCenter outer target: vMotion each nested host back to the physical host it ran on at shutdown (DRS can place
        it elsewhere at power-on), keeping its vApp / resource pool."""
        o = self.lab.outer
        if not o or o.kind != "vcenter" or not self.lab.cfg["outer"].get("keep_placement", True):
            return
        for name in self.lab.outer_names(dom):
            want = dict((rec.get("outer_hosts") or {}).get(name) or {})
            v = o.vm(name)
            if not v or v["state"] != "poweredOn":
                continue
            why = "where it ran before"
            try:
                rule = o.rule_hosts(v.get("ref"), v.get("host"))
            except Exception:
                rule = []
            if rule:   # a DRS VM-to-host rule wins over the host it happened to run on at shutdown
                if v.get("host_ref") in rule:
                    continue
                want["host"], why = o.host_path(rule[0]), "its DRS VM-to-host rule"
            if not want.get("host") or v["host"] == want["host"]:
                continue
            self.job.step(f"{dom}: moving {name} from {v['host'].rsplit('/', 1)[-1]} to {want['host'].rsplit('/', 1)[-1]} ({why})")
            try:
                o.migrate(v["path"], want["host"], v.get("pool") or want.get("pool"))
            except Exception as e:
                self.job.add_error(f"placement {name}", f"not moved back ({str(e)[-150:]})")

    # ---------------------------------------------------------------- gates
    def preflight(self, doms):
        """Problems that must stop a shutdown before anything is touched."""
        bad = []
        for dom in doms:
            vc = self.lab.D(dom)["vcenter"]
            if not self.lab.sdk_up(vc["ip"]):
                bad.append(f"{dom} vCenter {vc['fqdn']} API is not up")
            if not vc.get("auth"):
                bad.append(f"{dom}: no working administrator password for {vc['fqdn']} (run init again)")
            sup = self.lab.D(dom).setdefault("supervisor", {})
            if sup.get("present") is None and vc.get("auth") and self.lab.sdk_up(vc["ip"]):
                try:   # discovery could not tell: a Supervisor control plane VM in the inventory answers it
                    sup["present"] = bool(self.lab.gv(dom, "find", "/", "-type", "m", "-name", "SupervisorControlPlaneVM*").strip())
                except Exception:
                    pass
            if sup.get("present") is None:
                bad.append(f"{dom}: whether it has a Supervisor is unknown ({sup.get('status') or 'not discovered'}); run discover")
            if self.lab.has_supervisor(dom) and not vc.get("root_auth"):
                bad.append(f"{dom}: no working root password for {vc['fqdn']} (needed to stop wcp)")
            for ip in self.lab.hosts(dom):
                try:
                    self.lab.gh(ip, "about", timeout=20)
                except Exception as e:
                    bad.append(f"host {ip}: {str(e)[-120:]}")
        return bad

    def vsan_gate(self, rec):
        doms = [d for d in self.lab.live_domains() if self.lab.D(d).get("cluster", {}).get("vsan", True)
                and not ((rec.get("domains") or {}).get(d, {}).get("prepared") or (rec.get("domains") or {}).get(d, {}).get("ignore_set"))]
        for d in doms:
            self.job.step(f"{d}: checking vSAN is quiet before the shutdown")
            bad = vsan.wait_quiet(self.lab, d, "the shutdown")
            if bad:
                raise Refused(f"{d}: vSAN not quiet after {vsan.GATE_MIN} min, nothing was stopped: {'; '.join(bad)}")

    # ---------------------------------------------------------------- shutdown
    def recheck(self, discover):
        """Quick re-discovery before a shutdown: warn on changes and use the fresh inventory."""
        try:
            new, warns = discover()
        except Exception as e:
            self.job.log(f"re-check skipped, using the saved inventory ({str(e)[-150:]})")
            return
        discovery.keep_known(self.lab.inv, new)
        changes = discovery.diff(self.lab.inv, new)
        for c in changes + warns:
            self.job.log(f"WARNING inventory: {c}")
        if changes:
            self.job.update(warnings=changes[:20])
        self.lab.set_inventory(new)
        self.lab.save("inventory.json", new)

    def shutdown(self, discover=None):
        lab, job = self.lab, self.job
        for u in lab.inv.get("unmanaged") or []:
            if u["name"] in (lab.inv["outer"]["vms"] or {}) or u["why"].startswith("nested ESXi host in no domain"):
                job.log(f"not handled: {u['name']} ({u['why']})")
        rec = lab.load_record()
        resume = bool(rec.get("domains"))
        fresh = not resume
        if rec.get("shutdown_done"):
            if not lab.live_domains():
                raise Refused("the lab is already shut down: run start first")
            resume, fresh = True, True
            rec["shutdown_done"] = False
            job.step("the lab is recorded as shut down but some domain hosts still run: shutting those down")
        lab.ensure_router()
        if discover and not resume:
            self.recheck(discover)
        self.vsan_gate(rec)
        if lab.b.get("backups", True) and fresh:
            age = backup.recent(lab)
            if age is not None:
                job.log(f"backups skipped: the last complete NSX + SDDC Manager backup is {age} h old")
            else:
                job.step("backing up NSX Managers and SDDC Manager before the shutdown")
                backup.run(lab)
        live = lab.live_domains()
        if resume:
            job.step("resuming the shutdown that stopped part way (power-record.json)")
            # what still runs is read from the hosts; a vCenter already off cannot say which VMs are VKS nodes: they
            # are then stopped as "other VMs"
            owned = [n for d in live if util.tcp_up(lab.vc_ip(d), 443) for n in lab.managed(d)]
            lay = lab.layout(owned, live)
            for d in live:
                rec["domains"].setdefault(d, self.new_domain_record(lay[d]))
                if d not in rec["clusters"] and lab.sdk_up(lab.vc_ip(d)):
                    rec["clusters"].update(self.clusters([d]))
            lab.save_record(rec)
        else:
            bad = self.preflight(live)
            if bad:
                raise Refused("not starting the shutdown: " + "; ".join(bad))
            job.step(f"recording what is running ({', '.join(live)})")
            owned = [n for d in live for n in lab.managed(d)]
            lay = lab.layout(owned, live)
            outer_vms = lab.outer.vms() if lab.outer else []
            ours = set(lab.inv["outer"]["vms"]) | {n for d in live for n in lab.outer_names(d)}
            rec = {"time": time.time(), "clusters": self.clusters(live),
                   "outer_on": [v["name"] for v in outer_vms if v["state"] == "poweredOn" and v["name"] in ours],
                   "outer_hosts": {v["name"]: {"host": v["host"], "pool": v["pool"]} for v in outer_vms if v["name"] in ours},
                   "domains": {d: self.new_domain_record(lay[d]) for d in live}}
            lab.save_record(rec)
        doms = [d for d in lab.domains() if d in rec["domains"]]
        for d in doms:
            if not lab.has_supervisor(d) or lab.hosts_off(d) or not lab.sdk_up(lab.vc_ip(d)):
                continue
            s = self.vks_cordon(d, quiet=resume)
            job.step(f"{d}: stopping the Supervisor service (wcp)")
            try:
                lab.vc_shell(d, "vmon-cli -k wcp")
            except Exception as e:
                if not resume:
                    raise
                job.log(f"{d}: wcp stop skipped on resume ({str(e)[-120:]})")
            self.vks_pause(d, s, quiet=resume)
        for d in doms:   # VCF 9.1: the vSAN wizard handles HA itself; the manual (reboot_helper) path turns it off first
            rec["domains"][d].setdefault("vsan_method", vsan.method(lab, d))
        lab.save_record(rec)
        for d in doms:
            if rec["domains"][d]["vsan_method"] == "wizard":
                continue
            if rec["domains"][d]["ha_off"] or lab.hosts_off(d) or not lab.sdk_up(lab.vc_ip(d)) or d not in rec["clusters"]:
                continue
            was_on = json.loads(lab.gv(d, "object.collect", "-json", rec["clusters"][d], "configuration.dasConfig.enabled"))[0]["val"]
            if not was_on:
                job.log(f"{d}: HA was already off, it stays off after the start")
                rec["domains"][d]["ha_off"] = "was-off"
                lab.save_record(rec)
                continue
            self.set_ha(d, rec["clusters"][d], False)
            rec["domains"][d]["ha_off"] = True
            lab.save_record(rec)
        vsan.repair_timer_raise(lab, doms)
        early, m = set(), lab.mgmt()
        for d in doms:
            if lab.hosts_off(d):
                continue
            g = lay.get(d, {})
            self.stop_workloads(d, g)
            wizard = rec["domains"][d].get("vsan_method") == "wizard"
            for t in [t for t, _ in TIERS if d == m or t not in VC_TIERS]:
                vs = [v for v in g.get(t, []) if v["name"] not in early]
                if not vs:
                    continue
                if t == "Management vCenter" and wizard:
                    continue   # the vSAN Shutdown Cluster wizard shuts it down with the hosts (VCF 9.1)
                if t in UI_TIERS and self.ui_power(d, t, vs, "off"):
                    continue
                if t == "VCF Operations":
                    self.ops_offline(rec)
                if lab.runtime_of_tier(t) and t in SETTLE_TIERS:
                    self.runtime_graceful(d, t, vs)
                job.step(f"{d}: shutting down {t} ({len(vs)})")
                lab.stop_vms(vs, STOP_TIMEOUT.get(t, TIMEOUT.get(t, 900)))
                if t in SETTLE_TIERS:
                    self.settle_off(d, vs, t)
            own_vc, own_nsx = self.own_vms(d, lay.get(m, {}))
            if own_nsx:
                job.step(f"{d}: shutting down its NSX Manager ({', '.join(v['name'] for v in own_nsx)}, runs in {m})")
                lab.stop_vms(own_nsx, 900)
                early |= {v["name"] for v in own_nsx}
            if wizard:
                infra = [v["name"] for v in g.get("Management vCenter", [])] if d == m else []
                vsan.wizard_off(lab, d, rec, infra)
            else:
                vsan.park(lab, d, rec)
            if own_vc:
                job.step(f"{d}: shutting down its vCenter ({', '.join(v['name'] for v in own_vc)}, runs in {m})")
                lab.stop_vms(own_vc, 900)
                early |= {v["name"] for v in own_vc}
        self.stop_outer_rest()
        job.step("checking that every lab VM and nested host is off")
        still = [n for d in lab.domains() for n in lab.outer_names(d) if (lab.outer_vm(n) or {}).get("state") == "poweredOn"]
        still += [v["name"] for v in lab.router_vms() + lab.extra_vms() if v["state"] == "poweredOn"]
        if still:
            job.add_error("still on after shutdown", ", ".join(sorted(set(still))))
        rec["shutdown_done"] = True
        lab.save_record(rec)

    def new_domain_record(self, groups):
        return {"vms": {g: vs for g, vs in groups.items() if g not in NOT_RECORDED}, "ha_off": False, "prepared": False, "ignore_set": False}

    def stop_outer_rest(self):
        """The Holodeck VMs left after the nested hosts: extras (installer) first, the router last."""
        o = self.lab.outer
        rest = [v for v in self.lab.extra_vms() if v["state"] == "poweredOn"] + \
               [v for v in self.lab.router_vms() if v["state"] == "poweredOn"]
        for v in rest:
            self.job.step(f"stopping {v['name']}")
            try:
                o.govc("vm.power", "-s", v["path"], timeout=120)
                self.lab.wait_for(v["name"], lambda: o.state(v["name"]) == "poweredOff", 300, 10)
            except Exception as e:
                if self.lab.b.get("allow_force_off"):
                    o.govc("vm.power", "-off", "-force", v["path"], timeout=120)
                    self.job.add_forced(f"{v['name']}: guest shutdown did not finish")
                else:
                    self.job.add_error(v["name"], f"still on: guest shutdown did not finish ({str(e)[-100:]}); "
                                                  "power it off by hand (nothing in the lab depends on it now)")

    # ---------------------------------------------------------------- start
    def start_vsp(self, dom, want):
        """Control plane nodes first (the VMs with the least CPU and memory), up to 5 minutes, then the workers."""
        lab, secs, n = self.lab, TIMEOUT.get(VSP_TIER, GUEST_UP_S), TIER_WORKERS.get(VSP_TIER, 8)
        # KB 440862: power on ALL the runtime's node VMs. 2026-12-01: its Cluster API created vsp-01a-v5l62 during the
        # shutdown, after the record was taken; left off, it stayed NotReady and the runtime's recovery waited forever.
        rt = lab.runtime_of_tier(VSP_TIER)
        if rt:
            have = {v["name"] for v in want}
            extra = {v["name"]: v for ip in lab.hosts(dom) for v in lab.host_vms(ip)
                     if v["name"].startswith(rt["prefix"]) and v["name"] not in have and v["state"] != "poweredOn"}
            if extra:
                self.job.log(f"{dom}: {VSP_TIER}: also starting node VM(s) not in the record: {', '.join(extra)}")
                want = want + list(extra.values())
        if all(lab.locate(v["name"], v["host"])[1] == "poweredOn" for v in want):   # a resumed start
            self.job.log(f"{dom}: {VSP_TIER}: every node is already on")
            return
        size = {}
        try:
            for v in want:
                ip = lab.locate(v["name"], v["host"])[0]
                if ip:
                    r = json.loads(lab.gh(ip, "vm.info", "-json", "/ha-datacenter/vm/" + v["name"]) or "{}").get("virtualMachines") or [{}]
                    hw = (r[0].get("config") or {}).get("hardware") or {}
                    size[v["name"]] = (hw.get("numCPU") or 0, hw.get("memoryMB") or 0)
        except Exception as e:
            self.job.log(f"{dom}: could not read node sizes ({str(e)[-100:]}), starting them together")
            size = {}
        cp = [v for v in want if size and len(set(size.values())) > 1 and size.get(v["name"]) == min(size.values())]
        workers = [v for v in want if v not in cp]
        if not cp:
            self.job.step(f"{dom}: starting {VSP_TIER} ({len(want)})")
            lab.start_vms(want, secs, n)
            return
        self.job.step(f"{dom}: starting {VSP_TIER} control plane ({len(cp)}): {', '.join(v['name'] for v in cp)}")
        lab.start_vms(cp, secs, n)
        pw = lab.creds.get(rt["fqdn"], runtime.USER)[1] if rt else ""
        t0 = time.time()
        time.sleep(VSP_CP_MIN_S)
        while time.time() - t0 < VSP_CP_WAIT_S:
            try:
                ips = [ip for nm, ip in lab.vm_ips(rt["prefix"]) if nm in {v["name"] for v in cp}]
                x = runtime.recovery(ips, pw, lab._ssh) if ips else {"error": "no address"}
                if not x.get("error") and x.get("nodes", 0) >= 1 and not x.get("not_ready"):
                    break
            except Exception:
                pass
            time.sleep(20)
        vsan.pace(lab, dom, VSP_TIER + " workers")
        self.job.step(f"{dom}: starting {VSP_TIER} workers ({len(workers)})")
        lab.start_vms(workers, secs, n)

    def start_domain(self, dom, rec, defer=()):
        """Hosts, vSAN, HA, the recorded VMs tier by tier, then wcp. defer (management domain): the vCenter and NSX
        Manager VMs of workload domains, which start with their own domain."""
        lab, job = self.lab, self.job
        ds = rec["domains"][dom]
        mg = lab.mgmt()
        vms = {t: [v for v in vs if v["name"] not in defer] for t, vs in ds["vms"].items()}
        own_vc, own_nsx = self.own_vms(dom, (rec["domains"].get(mg) or {}).get("vms"))
        off = [v["path"] for v in (lab.outer_vm(n) for n in lab.outer_names(dom)) if v and v["state"] != "poweredOn"]
        wcp, hold = lab.has_supervisor(dom), None
        if own_vc:
            vsan.pace(lab, mg, f"the {dom} vCenter")
            job.step(f"{dom}: starting its vCenter ({', '.join(v['name'] for v in own_vc)}, runs in {mg})")
            lab.start_vms(own_vc, VC_UP_S)
            job.step(f"{dom}: waiting for the vCenter API")
            lab.wait_for(f"{dom} vCenter API", lambda: lab.sdk_up(lab.vc_ip(dom)), VC_UP_S, 20)
            if off and wcp:   # a stop sent before vmon has started wcp does not hold
                try:
                    lab.wait_for(f"{dom} wcp service", lambda: self.wcp_started(dom), 900, 30)
                except RuntimeError:
                    job.log(f"{dom}: wcp not started 15 min after the vCenter API answered, going on")
        if off and wcp and lab.sdk_up(lab.vc_ip(dom)):
            job.step(f"{dom}: stopping the Supervisor service (wcp) while the hosts come back")
            lab.vc_shell(dom, "vmon-cli -k wcp")
        if off:
            job.step(f"{dom}: powering on hosts ({len(off)})")
            errs = lab.outer.power(off, "on")
            if errs:
                raise RuntimeError(f"{dom}: host power-on failed: {errs}")
        self.fix_placement(dom, rec)
        if ds.get("vsan_method") == "wizard":
            self.restart_cluster(dom, rec, vms if dom == mg else {})
        else:
            vsan.unpark(lab, dom, rec, self.exit_mm)
        if lab.D(dom).get("cluster", {}).get("vsan", True):
            job.step(f"{dom}: checking vSAN congestion before starting VMs")
            bad = vsan.wait_quiet(lab, dom, "starting VMs", vsan.START_MIN, resync_zero=False, reduced_ok=True)
            if bad:
                job.add_error(f"vsan {dom} start", "started with vSAN not settled: " + "; ".join(bad))
        if dom == mg:
            for t in VC_TIERS[::-1]:
                if vms.get(t):
                    vsan.pace(lab, dom, t)
                    job.step(f"{dom}: starting {t} ({len(vms[t])})")
                    lab.start_vms(vms[t], VC_UP_S)
        job.step(f"{dom}: waiting for the vCenter API")
        lab.wait_for(f"{dom} vCenter API", lambda: lab.sdk_up(lab.vc_ip(dom)), VC_UP_S, 20)
        for t in EARLY_TIERS:
            if vms.get(t):
                vsan.pace(lab, dom, t)
                job.step(f"{dom}: starting {t} ({len(vms[t])}) before HA")
                lab.start_vms(vms[t], TIMEOUT.get(t, GUEST_UP_S), TIER_WORKERS.get(t, 8))
        if dom == mg and wcp:
            # its own vCenter starts wcp at boot, and wcp powers the control plane VM on before NSX runs and before the
            # hosts could get its NSX port: stop wcp as soon as vmon has started it, start it after the NSX ports
            def held():
                try:
                    try:
                        lab.wait_for(f"{dom} wcp service", lambda: self.wcp_started(dom), 600, 10)
                    except RuntimeError:
                        job.log(f"{dom}: wcp not started 10 min after the vCenter API answered, sending the stop anyway")
                    lab.vc_shell(dom, "vmon-cli -k wcp")
                    job.log(f"{dom}: Supervisor service (wcp) held until NSX and the edges are up")
                except Exception as e:
                    job.log(f"{dom}: could not hold wcp ({str(e)[-120:]}), going on")
            try:
                if not self.cp_vms_on(dom):
                    job.step(f"{dom}: holding the Supervisor service (wcp) until NSX and the edges are up (in the background)")
                    hold = threading.Thread(target=held, name="wcp-hold", daemon=True)
                    hold.start()
            except Exception as e:
                job.log(f"{dom}: could not hold wcp ({str(e)[-120:]}), going on")
        cl = rec["clusters"].get(dom) or self.clusters([dom])[dom]
        self.clear_mm_tasks(dom)
        ha_wanted = ds.get("ha_off") != "was-off"
        if ds.get("ha_off") is True:
            job.step(f"{dom}: enabling HA")
            self.set_ha(dom, cl, True)
            ds["ha_off"] = False
            lab.save_record(rec)
        if ha_wanted:
            self.ensure_ha(dom, cl)
        if own_nsx:
            vsan.pace(lab, mg, f"the {dom} NSX Manager")
            job.step(f"{dom}: starting its NSX Manager ({', '.join(v['name'] for v in own_nsx)}, runs in {mg})")
            lab.start_vms(own_nsx, TIMEOUT.get("NSX Manager", GUEST_UP_S), TIER_WORKERS.get("NSX Manager", 8))
        order = [t for t, _ in reversed(TIERS) if t not in VC_TIERS + EARLY_TIERS]
        for t in order + ["Other"]:
            want = vms.get(t) or []
            if not want:
                continue
            if t == "VCF Automation" and not lab.b.get("start_automation"):
                job.log(f"{dom}: not starting {t} ({len(want)} VMs): start_automation is off")
                continue
            vsan.pace(lab, dom, t)
            if t in UI_TIERS and self.ui_power(dom, t, want, "on"):
                continue
            if t == VSP_TIER:
                self.start_vsp(dom, want)
                continue
            job.step(f"{dom}: starting {t} ({len(want)})")
            lab.start_vms(want, TIMEOUT.get(t, GUEST_UP_S), TIER_WORKERS.get(t, 8))
            if t == "VCF Operations":
                self.ops_online(rec)
        # edges carry the Supervisor's networking: when NONE of the domain's edges was running at shutdown (they had
        # crashed), start them anyway. When some were recorded, the others were off on purpose (2026-12-01: two NSX
        # Federation edges, kept off by the user, were started by this rule): leave them off.
        have = {v["name"] for g in vms.values() for v in g}
        known = lab.known_names()
        edges = {} if vms.get("NSX Edge / VNA") else \
            {v["name"]: v for ip in lab.hosts(dom) for v in lab.host_vms(ip)
             if lab.classify(v, [], known) == "NSX Edge / VNA" and v["state"] != "poweredOn" and v["name"] not in have}
        if edges:
            job.step(f"{dom}: starting NSX Edge / VNA that was off at shutdown ({len(edges)})")
            for v in edges.values():
                v["tools"] = False
            lab.start_vms(list(edges.values()))
        if hold:
            hold.join(660)
        if wcp:
            self.vc_services(dom)
        if wcp and self.supervisor_up(dom):   # a resumed start: it already came back, do not restart wcp
            job.log(f"{dom}: Supervisor already RUNNING / READY with its control plane on, wcp left as it is")
            # a vSAN Restart Cluster powers the control plane VM on itself, possibly before NSX ran: check its adapters
            self.fix_supervisor_nics(dom)
            self.fix_nsx_nics(dom)
            if dom == mg:
                t = threading.Thread(target=self.vks_resume, args=(dom, 600), name=f"vks-resume-{dom}", daemon=True)
                t.start()
                self.background.append(t)
            else:
                self.vks_resume(dom, 600)
        elif wcp:
            self.nsx_ports_before_wcp(dom)
            job.step(f"{dom}: starting the Supervisor service (wcp)")
            lab.vc_shell(dom, "vmon-cli -r wcp")
            if self.supervisor_cp_on(dom, cl):
                self.fix_supervisor_nics(dom)   # before the RUNNING wait: an adapter fault never reaches RUNNING
                if not self.supervisor_keys_stuck(dom):   # nor does a control plane without its key: no wait
                    self.supervisor_ready(dom)
            self.fix_nsx_nics(dom)
            if dom == mg:   # do not hold the workload domains back for it; joined before the final pass
                t = threading.Thread(target=self.vks_resume, args=(dom, 600), name=f"vks-resume-{dom}", daemon=True)
                t.start()
                self.background.append(t)
            else:
                self.vks_resume(dom, 600)
        for ip in lab.hosts(dom):
            try:
                lab.gh(ip, "host.service", "stop", "TSM-SSH")
            except Exception:
                pass

    def start(self):
        lab, job = self.lab, self.job
        rec = lab.load_record()
        if rec.get("outage"):
            job.step("cold start from the last start's record " + ("(resumed)" if rec.get("outage_started") else
                     f"({util.local_time(rec.get('time'))}): the lab stopped without a shutdown"))
            rec["outage_started"] = True
            lab.save_record(rec)
        if not rec.get("domains"):
            raise Refused("no shutdown record (power-record.json), so there is no list of what ran. For a lab that was "
                          "not shut down by this tool (a power cut, a host crash) use 'start --cold'.")
        if not rec.get("shutdown_done"):
            raise Refused("the last shutdown did not finish: run shutdown again to finish it, then start")
        outer_now = {v["name"]: v for v in lab.outer.vms()}
        want = [n for n in rec.get("outer_on") or [] if n in outer_now]
        lab.require_router()
        net = [n for n in want if n.startswith(tuple(lab.cfg["lab"]["router_vms"])) and outer_now[n]["state"] != "poweredOn"
               and not lab.leaves_router()]
        if net:
            job.step(f"starting the router ({len(net)})")
            lab.outer.power([outer_now[n]["path"] for n in net], "on")
        lab.wait_for("DNS on the router", lambda: util.tcp_up(lab.router(), 53), 600)
        mg = lab.mgmt()
        doms = [mg] + [d for d in reversed(lab.domains()) if d != mg and d in rec["domains"]]
        doms = [d for d in doms if d in rec["domains"]]
        mvms = (rec["domains"].get(mg) or {}).get("vms")
        defer = {v["name"] for d in doms if d != mg for vs in self.own_vms(d, mvms) for v in vs}
        for d in doms:
            self.start_domain(d, rec, defer if d == mg else ())
        hosts = {n for d in lab.domains() for n in lab.outer_names(d)}
        rest = [outer_now[n]["path"] for n in want if n not in net and n not in hosts and outer_now[n]["state"] != "poweredOn"]
        if rest:
            job.step(f"starting the other Holodeck VMs ({len(rest)})")
            lab.outer.power(rest, "on")
        job.step("checking appliance clocks")
        skip = [r["name"] for r in lab.inv.get("runtimes") or [] if r["tier"] == "VCF Automation" and not lab.b.get("start_automation")]
        clocks.fix_clocks(lab, 20, skip=skip, doms=doms)
        self.vsan_after_start(doms)
        vsan.repair_timer_restore(lab, doms)
        self.appliances_after_start()
        self.runtime_after_start(rec)
        for t in self.background:
            t.join(900)
        for d in doms:
            if lab.has_supervisor(d):
                self.fix_nsx_nics(d)
                self.vks_resume(d, 900, final=True)
        self.health_after_start()
        for d in doms:
            if lab.has_supervisor(d):
                try:
                    for w in self.sup_placement(d)["warn"]:
                        job.add_warning(w)
                except Exception as e:
                    job.log(f"{d}: Supervisor placement not checked ({str(e)[-120:]})")
        rec.pop("outage_started", None)
        rec["started"] = time.time()
        lab.save("power-record.last.json", rec)
        lab.save_record({})

    def outage_record(self):
        """A start record for a lab that stopped without a shutdown, built from the one the last start used
        (power-record.last.json: what normally runs, per domain and tier). Nothing was prepared, HA was never turned
        off, VCF Operations was not taken offline. None when there is no usable record."""
        t = self.lab.load("power-record.last.json") or {}
        if not isinstance(t, dict) or not t.get("domains") or not t.get("outer_on"):
            return None
        doms = {k: {"vms": v.get("vms") or {}, "ha_off": False, "prepared": False, "ignore_set": False}
                for k, v in t["domains"].items() if k in self.lab.domains()}
        return {"time": t.get("time"), "clusters": t.get("clusters") or {}, "outer_on": t["outer_on"], "domains": doms,
                "shutdown_done": True, "outage": time.time()} if doms else None

    def start_cold(self):
        """No shutdown record (a power cut, a host crash). With the record of the last start (power-record.last.json):
        the full ordered start from it, like 'start': hosts, vSAN, HA, VMs tier by tier, NSX ports, Supervisor, VKS,
        checks. VMs HA restarted are left running. 2026-11-30: a power cut left HA to restart the VMs in no order and
        the Supervisor checks never ran. Without that record: router, then the nested hosts, management first, out of
        maintenance mode; HA restarts what it protects and what is still off is reported."""
        lab, job = self.lab, self.job
        if lab.load_record().get("domains"):
            raise Refused("there is a shutdown record: use 'start' (without --cold), which replays it")
        rec = self.outage_record()
        if rec:
            lab.save_record(rec)   # a cold start that stops part way is resumed by 'start'
            return self.start()
        lab.require_router()
        routers = [v for v in lab.router_vms() if v["state"] != "poweredOn"]
        if routers:
            job.step(f"starting the router ({len(routers)})")
            lab.outer.power([v["path"] for v in routers], "on")
        lab.wait_for("DNS on the router", lambda: util.tcp_up(lab.router(), 53), 600)
        mg = lab.mgmt()
        for d in [mg] + [x for x in reversed(lab.domains()) if x != mg]:
            off = [v["path"] for v in (lab.outer_vm(n) for n in lab.outer_names(d)) if v and v["state"] != "poweredOn"]
            if off:
                job.step(f"{d}: powering on hosts ({len(off)})")
                lab.outer.power(off, "on")
            for ip in lab.hosts(d):
                lab.wait_for(f"{ip} to answer", lambda: lab.gh(ip, "about", timeout=20) is not None, 1500, 15)
            self.exit_mm(d)
        job.step("cold start done: the hosts run. VMs that HA did not restart stay off; start them in the vSphere Client "
                 "in Broadcom's order, or run a shutdown and a start once the lab is up")

    def vsan_after_start(self, doms):
        doms = [d for d in doms if self.lab.D(d).get("cluster", {}).get("vsan", True)]
        if not doms:
            return
        with cf.ThreadPoolExecutor(max_workers=max(1, len(doms))) as ex:
            res = dict(zip(doms, ex.map(lambda d: self._post(d), doms)))
        for d, bad in res.items():
            if bad:
                self.job.add_error(f"vsan {d}", "; ".join(bad))
            else:
                self.job.log(f"{d}: vSAN after start: no congestion, cache destaged, nothing inaccessible")

    def _post(self, d):
        try:
            return vsan.post_start(self.lab, d)
        except Exception as e:
            return [f"vSAN check failed: {str(e)[-150:]}"]

    def appliances_after_start(self):
        self.job.step("checking the appliances answer (vCenter, Supervisor, NSX, VCF Operations, SDDC Manager)")
        try:
            bad = health.wait_ok(self.lab, APPLIANCE_WAIT_MIN)
        except Exception as e:
            bad = {"appliance check": f"failed: {str(e)[-150:]}"}
        for n, d in bad.items():
            self.job.add_error(f"appliance {n}", d[:200])
        if not bad:
            self.job.log("appliances: every powered-on appliance answers")

    def runtime_after_start(self, rec):
        """KB 440862 / KB 454795: after its clean shutdown a runtime (VCF management services; VCF Automation when it was
        started) must scale its services back up by itself; look (read-only, in parallel) and report."""
        mvms = rec["domains"].get(self.lab.mgmt(), {}).get("vms") or {}
        rts = [r for r in self.lab.inv.get("runtimes") or [] if mvms.get(r["tier"])
               and (r["tier"] != "VCF Automation" or self.lab.b.get("start_automation"))]
        if not rts:
            return
        self.job.step("checking the VCF runtimes recovered (nodes Ready, none cordoned, no power-off marker): "
                      + ", ".join(r["name"] for r in rts))

        def one(r):
            pw = self.lab.creds.get(r["fqdn"], runtime.USER)[1]
            end, why, x = time.time() + VSP_RECOVER_MIN * 60, "", {}
            while True:
                try:
                    x = runtime.recovery([ip for _, ip in self.lab.vm_ips(r["prefix"])], pw, self.lab._ssh)
                except Exception as e:
                    x = {"error": str(e)[-120:]}
                why = runtime.recovering(x)
                if not why or time.time() > end:
                    break
                time.sleep(60)
            label = f"{r['tier']} runtime ({r['name']})"
            if x.get("error"):
                self.job.add_error(label, f"could not be checked: {x['error']}")
            elif why:
                self.job.add_error(label, f"not recovered {VSP_RECOVER_MIN} min after the start: {why}. See Broadcom KB "
                                          "440862; etcd crash-looping: docs/lessons-learned.md")
            else:
                self.job.log(f"{label}: {x['nodes']} nodes Ready, none cordoned, no power-off marker")
        with cf.ThreadPoolExecutor(max_workers=len(rts)) as ex:
            list(ex.map(one, rts))

    def health_after_start(self):
        """Last word of a start: every appliance, VCF runtime and VKS cluster that is on must answer."""
        self.job.step("final health check (appliances, Supervisors, VCF runtimes and their services, VKS clusters)")
        end, res = time.time() + SERVICES_SETTLE_MIN * 60, {}
        while True:
            try:
                res = health.check_all(self.lab, vks=True)
                bad = health.down(res)
            except Exception as e:
                bad = {"health check": f"failed: {str(e)[-150:]}"}
            # a runtime's own checks can lag its recovery by a few minutes: only service rows are waited for
            if not bad or time.time() >= end or any(not n.startswith(services.SERVICE_PREFIX) for n in bad):
                break
            self.job.step("waiting for VCF runtime services: " + "; ".join(f"{n} ({d[:50]})" for n, d in bad.items())[:220])
            time.sleep(60)
        for n, d in bad.items():
            self.job.add_error(f"health {n}", d[:250])
        for n, d in health.warnings(res).items():
            self.job.add_warning(f"health {n}: {d[:250]}")
        if not bad:
            self.job.log("final health check: everything that is on answers")


# ---------------------------------------------------------------- plan (read-only)
def plan_shutdown(lab, out=print):
    """Print what a shutdown would do, in order. Reads the lab, changes nothing."""
    p = Power(lab)
    live = lab.live_domains()
    out(f"Domains with hosts running: {', '.join(live) or 'none'}; off: {', '.join(d for d in lab.domains() if d not in live) or 'none'}")
    for d in lab.inv["domains"]:
        if not d.get("managed"):
            out(f"Not managed: {d['name']} ({d['why']})")
    for u in lab.inv.get("unmanaged") or []:
        out(f"Not managed: {u['name']} ({u['why']})")
    if live and not util.tcp_up(lab.router(), 53):
        out("The router is off, so the hosts cannot be read; a shutdown starts it first.\nNothing was changed.")
        return
    rec = lab.load_record()
    if rec.get("domains") and not rec.get("shutdown_done"):
        out("A shutdown stopped part way: shutdown --execute resumes it from power-record.json.")
    bad = p.preflight(live)
    out("Preflight: " + ("OK" if not bad else "\n  BLOCKED: " + "\n  BLOCKED: ".join(bad)))
    for r in lab.inv.get("runtimes") or []:
        try:
            h = health.runtime_health(lab, r)
        except Exception as e:
            h = {"state": "unknown", "detail": str(e)[-100:]}
        if h["state"] in ("down", "unknown"):
            out(f"Note: {r['name']} runtime API not answering ({h['detail'][:160]}): its official shutdown cannot run, "
                "its nodes get a guest shutdown. Repair it first if you can (Broadcom KB 440862).")
    owned = []
    for d in live:
        try:
            owned += lab.managed(d)
        except Exception as e:
            out(f"  {d}: vCenter gave no Supervisor ownership data ({str(e)[-80:]}); those VMs show under Other")
    lay = lab.layout(owned, live)
    m = lab.mgmt()
    # a workload domain's vCenter and NSX Manager run in mgmt but stop with their domain, as the shutdown does
    early = {v["name"] for d in live if d != m for vs in p.own_vms(d, lay.get(m, {})) for v in vs}
    step = 0
    for d in live:
        out(f"\n{d}:")
        if lab.has_supervisor(d):
            step += 1
            out(f"  {step}. VKS: cordon nodes, stop wcp, pause clusters")
        meth = vsan.method(lab, d)
        step += 1
        out(f"  {step}. " + ("" if meth == "wizard" else "HA off; ") + f"vSAN object repair timer -> {lab.b.get('vsan_repair_minutes', 1440)} min")
        for g in ("Supervisor", "VKS worker", "VKS control plane", "Pod", "Other") + tuple(t for t, _ in TIERS):
            if g in VC_TIERS and d != m:
                continue
            if g == "Management vCenter" and meth == "wizard":
                continue
            vs = [v for v in lay[d].get(g) or [] if d != m or v["name"] not in early]
            if vs:
                step += 1
                how = " (in the VCF Operations UI when run at a terminal, else runtime API, KB 440874)" if g == "VCF Automation" else \
                      " (in the VCF Operations UI when run at a terminal)" if g in UI_TIERS else \
                      " (runtime API first, KB 440874)" if lab.runtime_of_tier(g) else \
                      " (cluster offline first)" if g == "VCF Operations" else \
                      " (forced off: pods have no guest OS)" if g == "Pod" else ""
                out(f"  {step}. {g}{how}: " + ", ".join(v["name"] + ("" if v.get("tools") or g == "Pod" else " [no VMware Tools: NSX API or refuse]") for v in vs))
        o_vc, o_nsx = p.own_vms(d, lay.get(m, {}))
        if o_nsx:
            step += 1
            out(f"  {step}. its NSX Manager {', '.join(v['name'] for v in o_nsx)} (runs in {m})")
        step += 1
        vs = lab.D(d).get("cluster", {}).get("vsan", True)
        if meth == "wizard":
            mvc = [v["name"] for v in lay[d].get("Management vCenter") or []] if d == m else []
            out(f"  {step}. vSAN: resync 0, then vSAN Shutdown Cluster (the vSphere Client wizard, VCF 9.1)"
                + (f"; it also shuts down {', '.join(mvc)}" if mvc else "") + "; hosts " + ", ".join(lab.outer_names(d)))
        else:
            out(f"  {step}. " + ("vSAN: resync 0, reboot_helper prepare (VCF 9.1, domain with vSphere Supervisor), " if vs else "")
                + "maintenance mode, " + ("cache destaged, " if vs else "") + "power off hosts " + ", ".join(lab.outer_names(d)))
        if o_vc:
            step += 1
            out(f"  {step}. its vCenter {', '.join(v['name'] for v in o_vc)} (runs in {m})")
    rest = [v["name"] for v in lab.extra_vms() + lab.router_vms() if v["state"] == "poweredOn"]
    out(f"\nlast: {', '.join(rest) or '-'}")
    if lab.leaves_router():
        out(f"The holorouter stays on: {lab.leaves_router()}.")
    flags = [f"{k}={'on' if lab.b.get(k) else 'off'}" for k in ("allow_force_off", "allow_repairs", "backups")]
    out(f"\nSettings: {', '.join(flags)}")
    out("\nNothing was changed. Run 'shutdown --execute' to do it.")


def plan_cold(lab, out=print):
    rec = Power(lab).outage_record()
    if not rec:
        out("Cold start: no earlier start record (power-record.last.json), so: router, then the nested hosts of: "
            + ", ".join(lab.domains()) + "; out of maintenance mode. HA restarts the VMs it protects.")
        out("\nNothing was changed. Run 'start --cold --execute' to do it.")
        return
    out("Cold start: the lab stopped without a shutdown. The ordered start below replays the last start's record; "
        "VMs HA has already restarted are left running.\n")
    plan_start(lab, out, rec)


def plan_start(lab, out=print, rec=None):
    rec = rec if rec is not None else lab.load_record()
    if not rec.get("domains"):
        out("No shutdown record: there is nothing this tool would start. Nothing was changed.")
        return
    if not rec.get("shutdown_done"):
        out("The last shutdown did not finish: run 'shutdown --execute' to finish it first.")
    mg = lab.mgmt()
    doms = [mg] + [d for d in reversed(lab.domains()) if d != mg and d in rec["domains"]]
    out(f"Shutdown record from {util.local_time(rec.get('time'))}\n")
    if lab.leaves_router():
        out(f"1. router: left alone ({lab.leaves_router()}); it must be running")
    else:
        out("1. router: " + ", ".join(n for n in rec.get("outer_on") or [] if n.startswith(tuple(lab.cfg["lab"]["router_vms"]))))
    n = 1
    for d in [x for x in doms if x in rec["domains"]]:
        ds = rec["domains"][d]
        n += 1
        if ds.get("vsan_method") == "wizard":
            out(f"{n}. {d}: hosts {', '.join(lab.outer_names(d))}" + (", management vCenter starts on its own" if d == mg else "")
                + ", vSAN Restart Cluster, HA agents checked")
        else:
            out(f"{n}. {d}: hosts {', '.join(lab.outer_names(d))}, reboot_helper recover "
                f"({'prepared' if ds.get('prepared') else 'not prepared'}), HA on")
        for t in [t for t, _ in reversed(TIERS)] + ["Other"]:
            vs = (ds.get("vms") or {}).get(t)
            if vs:
                skip = t == "VCF Automation" and not lab.b.get("start_automation")
                out(f"     {t}: {', '.join(v['name'] for v in vs)}" + ("   (NOT started: start_automation is off)" if skip else ""))
        if lab.has_supervisor(d):
            out("     then: NSX ports, wcp, Supervisor control plane powered on from its host, VKS unpause and uncordon")
    out(f"{n + 1}. clocks, vSAN check, repair timer restored, appliance check, runtime recovery check, "
        "Supervisor placement check")
    out("\nNothing was changed. Run 'start " + ("--cold " if rec.get("outage") and not lab.load_record().get("domains") else "")
        + "--execute' to do it.")


def run(lab, op, discover=None, domain=None, fixes=None):
    """One job: lock, record, one automatic retry on a transient error."""
    job = lab.job
    if not job.acquire():
        raise Refused("another shutdown or start is running")
    t0 = time.time()
    job.update(op=op, running=True, started=t0, finished=None, step="checking", errors={}, forced=[], warnings=[],
               retried=None, steps=[], settings={k: lab.b.get(k) for k in ("allow_force_off", "allow_repairs", "start_automation")})
    p = Power(lab)
    try:
        job.log(f"{op} started")
        from . import supfix
        fn = {"shutdown": lambda: p.shutdown(discover), "start": p.start, "start-cold": p.start_cold,
              "supervisor-fix": lambda: supfix.repair(p, domain, fixes)}[op]
        try:
            fn()
        except Exception as e:
            if not transient(e):
                raise
            msg = util.redact(str(e), lab.secrets())
            job.log(f"{op} hit a transient error ({msg[-160:]}), retrying once in {RETRY_WAIT_S // 60} min")
            job.update(retried=msg[-200:], step=f"transient error, retrying in {RETRY_WAIT_S // 60} min")
            time.sleep(RETRY_WAIT_S)
            fn()
        errs = job.get().get("errors") or {}
        job.log(f"{op} finished in {round((time.time() - t0) / 60, 1)} min" + (f", errors: {errs}" if errs else ""))
        job.update(running=False, finished=time.time(), step="done with errors" if errs else "done")
        return 1 if errs else 0
    except Exception as e:
        job.log(f"{op} FAILED: {util.redact(str(e), lab.secrets())}")
        job.update(running=False, finished=time.time(), step=f"failed: {util.redact(str(e), lab.secrets())}"[:300])
        raise
    finally:
        job.release()
