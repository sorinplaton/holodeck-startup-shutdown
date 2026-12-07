"""The VCF 9.1 documented procedure: vSAN method per domain, the Shutdown/Restart Cluster wizard path, the VCF
Operations UI step for VCF Automation, the Supervisor control plane powered on from its host, and the menu."""
import builtins
import json
import unittest
from unittest import mock

from hss import backup, health, menu, power, runtime, util, vsan
from tests.test_power import lab_up


class Method(unittest.TestCase):
    def test_documented(self):
        lab = lab_up()
        with mock.patch.object(vsan, "have_pyvmomi", return_value=True):
            self.assertEqual(vsan.method(lab, "mgmt-a"), "wizard")     # management domain: wizard
            self.assertEqual(vsan.method(lab, "wld01-a"), "manual")    # workload domain with Supervisor: reboot_helper
            self.assertEqual(vsan.method(lab, "wld03-a"), "wizard")    # workload domain without Supervisor: wizard

    def test_overrides_and_no_pyvmomi(self):
        lab = lab_up(behaviour={"vsan_method": "manual"})
        with mock.patch.object(vsan, "have_pyvmomi", return_value=True):
            self.assertEqual(vsan.method(lab, "mgmt-a"), "manual")
        lab = lab_up()
        with mock.patch.object(vsan, "have_pyvmomi", return_value=False):
            self.assertEqual(vsan.method(lab, "mgmt-a"), "manual")


class ShutdownFlow(unittest.TestCase):
    def test_wizard_for_mgmt_reboot_helper_for_supervisor_wld(self):
        lab = lab_up(behaviour={"backups": False})
        calls, stopped = [], []
        p = power.Power(lab)
        real_gv = lab.gv
        lab.stop_vms = lambda vs, *a, **k: stopped.extend(v["name"] for v in vs)
        pt = [mock.patch.object(vsan, "have_pyvmomi", return_value=True),
              mock.patch.object(util, "tcp_up", return_value=True),
              mock.patch.object(type(lab), "sdk_up", return_value=True),
              mock.patch.object(type(lab), "ensure_router"),
              mock.patch.object(type(lab), "vc_shell", return_value="rc=0"),
              mock.patch.object(type(lab), "gv", lambda self, d, *a, **k: json.dumps([{"val": True}]) if a[0] == "object.collect"
                                else real_gv(d, *a, **k)),
              mock.patch.object(power.Power, "preflight", return_value=[]),
              mock.patch.object(power.Power, "vsan_gate"),
              mock.patch.object(power.Power, "clusters", return_value={"mgmt-a": "/dc/host/m", "wld01-a": "/dc/host/w"}),
              mock.patch.object(power.Power, "vks_cordon", return_value=None),
              mock.patch.object(power.Power, "vks_pause"),
              mock.patch.object(power.Power, "set_ha", lambda self, d, c, on: calls.append(("ha", d, on))),
              mock.patch.object(power.Power, "stop_workloads"),
              mock.patch.object(power.Power, "runtime_graceful"),
              mock.patch.object(power.Power, "settle_off"),
              mock.patch.object(power.Power, "ops_offline"),
              mock.patch.object(power.Power, "stop_outer_rest"),
              mock.patch.object(vsan, "repair_timer_raise"),
              mock.patch.object(backup, "recent", return_value=1),
              mock.patch.object(vsan, "park", lambda lab_, d, rec: calls.append(("park", d))),
              mock.patch.object(vsan, "wizard_off", lambda lab_, d, rec, infra: calls.append(("wizard", d, list(infra))))]
        for x in pt:
            x.start()
        try:
            p.shutdown()
        finally:
            for x in pt:
                x.stop()
        self.assertIn(("park", "wld01-a"), calls)
        self.assertIn(("wizard", "mgmt-a", ["vc-mgmt-a"]), calls)
        self.assertLess(calls.index(("park", "wld01-a")), calls.index(("wizard", "mgmt-a", ["vc-mgmt-a"])))
        self.assertEqual([c for c in calls if c[0] == "ha"], [("ha", "wld01-a", False)])   # the wizard handles HA
        self.assertNotIn("vc-mgmt-a", stopped)                     # stopped by the wizard, not by the tool
        self.assertLess(stopped.index("nsx-wld01-01a"), stopped.index("vc-wld01-a"))
        rec = lab.load_record()
        self.assertEqual(rec["domains"]["mgmt-a"]["vsan_method"], "wizard")
        self.assertEqual(rec["domains"]["wld01-a"]["vsan_method"], "manual")
        self.assertTrue(rec["shutdown_done"])


class RestartCluster(unittest.TestCase):
    def test_restart_waits_for_vcenter_then_restarts(self):
        lab = lab_up()
        rec = {"clusters": {"mgmt-a": "/dc/host/m"}, "domains": {"mgmt-a": {"vsan_method": "wizard", "wizard_off": True}}}
        seen = []
        lab.start_vms = lambda vs, *a, **k: seen.append(("start", [v["name"] for v in vs]))
        with mock.patch.object(type(lab), "wait_for"), mock.patch.object(type(lab), "sdk_up", return_value=True), \
                mock.patch.object(vsan, "wizard_on", lambda lab_, d, r, ensure_ha=None: seen.append(("restart", d))), \
                mock.patch.object(power.Power, "exit_mm", lambda self, d: seen.append(("exit_mm", d))):
            power.Power(lab).restart_cluster("mgmt-a", rec, {"Management vCenter": [{"name": "vc-mgmt-a", "host": "10.1.1.101"}]})
        self.assertEqual(seen, [("start", ["vc-mgmt-a"]), ("restart", "mgmt-a"), ("exit_mm", "mgmt-a")])


class WizardOn(unittest.TestCase):
    def run_on(self, status):
        lab = lab_up()
        calls = []

        class PS:
            def __init__(self):
                self.status = status

            def QueryClusterPowerContext(self, cl):
                return mock.Mock(currentClusterPowerStatus=self.status)

            def UpdateClusterPowerStatus(self, cl, st):
                calls.append(("update", st))
                self.status = st
                return True

            def PerformClusterPowerAction(self, cl, spec):
                calls.append(("perform", spec.targetPowerStatus))
                return mock.Mock(_moId="task-1")
        ps = PS()
        rec = {"domains": {"mgmt-a": {"wizard_off": True}}}
        fake_vim = mock.MagicMock()
        fake_vim.cluster.PerformClusterPowerActionSpec = lambda **k: mock.Mock(**k)
        with mock.patch.object(vsan, "_power_system", return_value=(mock.Mock(), ps, "cl")), \
                mock.patch.object(vsan, "power_status", side_effect=lambda lab_, d: ps.status), \
                mock.patch("pyVim.connect.Disconnect"), mock.patch("pyVim.task.WaitForTask"), \
                mock.patch("pyVmomi.vim", fake_vim):
            ok = vsan.wizard_on(lab, "mgmt-a", rec)
        return ok, calls, rec

    def test_host_steps_stopped_short(self):
        ok, calls, rec = self.run_on("vsanMemberShipUpdateEnabled")
        self.assertTrue(ok)
        self.assertEqual(calls, [("update", "vcVMPoweredOn"), ("perform", "clusterPoweredOn")])
        self.assertFalse(rec["domains"]["mgmt-a"]["wizard_off"])

    def test_from_powered_off(self):
        ok, calls, _ = self.run_on("clusterPoweredOff")
        self.assertEqual(calls, [("perform", "clusterPoweredOn")])

    def test_already_on(self):
        ok, calls, _ = self.run_on("clusterPoweredOn")
        self.assertTrue(ok)
        self.assertEqual(calls, [])


class RuntimeHealth(unittest.TestCase):
    R = {"name": "vsp-01a", "fqdn": "vsp-01a.site-a.vcf.lab", "prefix": "vsp-01a-"}

    def run_health(self, api):
        lab = lab_up()
        lab.vm_ips = lambda prefix: [("vsp-01a-a", "10.1.1.148"), ("vsp-01a-b", "10.1.1.141")]
        with mock.patch.object(util, "tcp_up", lambda ip, port, t=3: ip == "10.1.1.148"), \
                mock.patch.object(runtime, "Api", return_value=api):
            return health.runtime_health(lab, self.R)

    def test_api_answers(self):
        api = mock.Mock()
        api.login.return_value = api
        api.version.return_value = "9.1.0"
        api.nodes.return_value = [{}, {}]
        h = self.run_health(api)
        self.assertEqual(h["state"], "ok")
        self.assertIn("2 node(s)", h["detail"])

    def test_login_ok_but_404(self):   # 2026-12-01: Kubernetes down behind the API
        api = mock.Mock()
        api.login.return_value = api
        api.version.side_effect = RuntimeError("HTTP Error 404: Not Found")
        h = self.run_health(api)
        self.assertEqual(h["state"], "down")
        self.assertIn("KB 440862", h["detail"])
        self.assertIn("10.1.1.141: port closed", h["detail"])

    def test_deep_still_recovering(self):
        api = mock.Mock()
        api.login.return_value = api
        api.version.return_value = "9.1.1"
        api.nodes.return_value = [{}]
        lab = lab_up()
        lab.vm_ips = lambda prefix: [("auto-a", "10.1.1.73")]
        x = {"node": "10.1.1.73", "nodes": 1, "not_ready": [], "cordoned": [], "marker": True, "pods_not_running": 3}
        with mock.patch.object(util, "tcp_up", return_value=True), mock.patch.object(runtime, "Api", return_value=api), \
                mock.patch.object(runtime, "recovery", return_value=x):
            h = health.runtime_health(lab, self.R, deep=True)
        self.assertEqual(h["state"], "down")
        self.assertIn("power-off-marker", h["detail"])

    def test_no_node_on(self):
        lab = lab_up()
        lab.vm_ips = lambda prefix: []
        self.assertEqual(health.runtime_health(lab, self.R)["state"], "off")


class VksHealth(unittest.TestCase):
    def test_node_health_parse(self):
        from hss import vks
        out = json.dumps({"items": [
            {"metadata": {"name": "n1"}, "spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "n2"}, "spec": {"unschedulable": True}, "status": {"conditions": [{"type": "Ready", "status": "False"}]}}]})
        self.assertEqual(vks.parse_node_health(out), {"n1": {"ready": True, "cordoned": False}, "n2": {"ready": False, "cordoned": True}})

    def test_cluster_states(self):
        lab = lab_up()
        sup = mock.Mock()
        sup.clusters.return_value = [{"ns": "a", "name": "good", "paused": False, "phase": "Provisioned"},
                                     {"ns": "a", "name": "bad", "paused": True, "phase": "Provisioned"}]
        sup.node_health.side_effect = lambda ns, n: {"x": {"ready": True, "cordoned": False}} if n == "good" else \
            {"y": {"ready": False, "cordoned": True}}
        with mock.patch.object(power.Power, "sup", return_value=sup):
            r = health.vks_health(lab, "wld01-a")
        self.assertEqual(r["vks a/good"]["state"], "ok")
        self.assertEqual(r["vks a/bad"]["state"], "down")
        self.assertIn("paused", r["vks a/bad"]["detail"])
        self.assertIn("cordoned: y", r["vks a/bad"]["detail"])


class DrsPlacement(unittest.TestCase):
    CFG = [{"val": {"group": [{"name": "phys-5", "host": [{"value": "host-5"}]}, {"name": "phys-6", "host": [{"value": "host-6"}]},
                              {"name": "m12", "vm": [{"value": "vm-1"}, {"value": "vm-2"}]}],
                    "rule": [{"name": "m12-on-5", "enabled": True, "vmGroupName": "m12", "affineHostGroupName": "phys-5"},
                             {"name": "off", "enabled": False, "vmGroupName": "m12", "affineHostGroupName": "phys-6"}]}}]

    def outer(self):
        from hss.outer import Outer
        o = Outer.__new__(Outer)
        o.kind, o.url, o._host_names, o._rules = "vcenter", "x", {"host-5": "/dc/host/c/10.0.6.5"}, {}
        o.govc = lambda *a, **k: json.dumps(self.CFG)
        return o

    def test_rule_hosts(self):
        o = self.outer()
        self.assertEqual(o.rule_hosts("vm-2", "/dc/host/c/10.0.6.6"), ["host-5"])   # the disabled rule is ignored
        self.assertEqual(o.rule_hosts("vm-9", "/dc/host/c/10.0.6.6"), [])

    def test_placement_follows_the_rule(self):
        lab = lab_up()
        o = self.outer()
        o.vm = lambda name: {"name": name, "path": f"/dc/vm/{name}", "state": "poweredOn", "host": "/dc/host/c/10.0.6.6",
                             "host_ref": "host-6", "ref": "vm-2", "pool": "ResourcePool:rp-1"} if name == "holo-esx-02a" else None
        moved = []
        o.migrate = lambda path, host, pool: moved.append((path, host))
        lab.outer = o
        rec = {"outer_hosts": {"holo-esx-02a": {"host": "/dc/host/c/10.0.6.6", "pool": "ResourcePool:rp-1"}}}
        power.Power(lab).fix_placement("mgmt-a", rec)
        self.assertEqual(moved, [("/dc/vm/holo-esx-02a", "/dc/host/c/10.0.6.5")])   # the rule, not "where it ran"


class VcServices(unittest.TestCase):
    def test_starts_stopped_automatic_services(self):
        lab = lab_up()
        sent = []
        answers = iter(["SVC vmcam Starttype:MANUAL\nSVC wcp Starttype:AUTOMATIC\nSVC vmware-certificatemanagement Starttype:AUTOMATIC\n"
                        "SVC vmware-vcha Starttype:DISABLED\nSVC vmware-topologysvc Starttype:AUTOMATIC",
                        "rc=0", "Running:\n vmware-certificatemanagement vmware-topologysvc\n"])

        def vc_shell(dom, cmd):
            sent.append(cmd)
            return next(answers)
        lab.vc_shell = vc_shell
        with mock.patch("time.sleep"):
            power.Power(lab).vc_services("wld01-a")
        self.assertIn("service-control --start vmware-certificatemanagement vmware-topologysvc >", sent[1])   # not wcp
        self.assertNotIn("errors", {k for k, v in lab.job.get().items() if v})

    def test_nothing_stopped(self):
        lab = lab_up()
        lab.vc_shell = lambda dom, cmd: "SVC vmcam Starttype:MANUAL"
        power.Power(lab).vc_services("wld01-a")
        self.assertFalse(lab.job.get().get("steps"))


class StartVsp(unittest.TestCase):
    def test_control_plane_first_and_unrecorded_node(self):
        lab = lab_up()
        nodes = {"vsp-01a-cp": (4, 16384), "vsp-01a-w1": (12, 24576), "vsp-01a-new": (12, 24576)}
        lab.runtime_of_tier = lambda t: {"name": "vsp-01a", "fqdn": "vsp-01a.site-a.vcf.lab", "prefix": "vsp-01a-"}
        lab.host_vms = lambda ip: [{"name": "vsp-01a-new", "host": ip, "state": "poweredOff"}] if ip == "10.1.1.101" else []
        lab.locate = lambda n, h: (h, "poweredOff")
        lab.gh = lambda ip, *a, **k: json.dumps({"virtualMachines": [{"config": {"hardware": {
            "numCPU": nodes[a[-1].rsplit("/", 1)[-1]][0], "memoryMB": nodes[a[-1].rsplit("/", 1)[-1]][1]}}}]})
        started = []
        lab.start_vms = lambda vs, *a, **k: started.append([v["name"] for v in vs])
        lab.vm_ips = lambda prefix: []
        want = [{"name": "vsp-01a-cp", "host": "10.1.1.101"}, {"name": "vsp-01a-w1", "host": "10.1.1.101"}]
        with mock.patch("time.sleep"), mock.patch.object(power, "VSP_CP_WAIT_S", 0), mock.patch.object(vsan, "pace"):
            power.Power(lab).start_vsp("mgmt-a", want)
        self.assertEqual(started, [["vsp-01a-cp"], ["vsp-01a-w1", "vsp-01a-new"]])


class UiStep(unittest.TestCase):
    VMS = [{"name": "auto-platform-a-xyz", "host": "10.1.1.101"}]

    def test_no_terminal_uses_the_tool(self):
        lab = lab_up()
        self.assertFalse(power.Power(lab).ui_power("mgmt-a", "VCF Automation", self.VMS, "off"))

    def test_terminal_waits_until_off(self):
        lab = lab_up(behaviour={"interactive": True})
        states = iter(["poweredOn", "poweredOff"])
        with mock.patch.object(builtins, "input", return_value=""), mock.patch.object(builtins, "print"), \
                mock.patch.object(type(lab), "locate", lambda self, n, h: (h, next(states))):
            self.assertTrue(power.Power(lab).ui_power("mgmt-a", "VCF Automation", self.VMS, "off"))

    def test_terminal_can_hand_back(self):
        lab = lab_up(behaviour={"interactive": True})
        with mock.patch.object(builtins, "input", return_value="tool"), mock.patch.object(builtins, "print"):
            self.assertFalse(power.Power(lab).ui_power("mgmt-a", "VCF Automation", self.VMS, "off"))


class SupervisorFromHost(unittest.TestCase):
    def test_off_control_plane_powered_on_from_its_host(self):
        lab = lab_up()
        lab.host_vms = lambda ip: [{"name": "SupervisorControlPlaneVM (2)", "host": ip, "state": "poweredOff"}] if ip == "10.1.1.105" else []
        on = []
        lab.power_on = lambda ip, name, **k: on.append((ip, name))
        power.Power(lab).cp_power_on_from_host("wld01-a")
        self.assertEqual(on, [("10.1.1.105", "SupervisorControlPlaneVM (2)")])


class Menu(unittest.TestCase):
    def run_menu(self, answers, cfg=True):
        calls = []
        it = iter(answers)
        with mock.patch.object(builtins, "input", lambda *a: next(it)), mock.patch.object(builtins, "print"), \
                mock.patch.object(menu, "_cfg", return_value={"outer": {"password_env": "X", "user": "u", "url": "o"}} if cfg else None), \
                mock.patch.object(menu, "load_json", return_value={"domains": [{"name": "mgmt-a", "supervisor": {"present": True}}]}), \
                mock.patch.object(menu.config, "state_dir", return_value="/tmp"), \
                mock.patch.object(menu, "_outer_password_once"):
            menu.run(lambda argv: calls.append(argv))
        return calls

    def test_shutdown_shows_plan_then_asks(self):
        calls = self.run_menu(["2", "y", "", "n", "", "", "q"])   # health gate: default yes; router: default power off
        self.assertEqual(calls, [["shutdown"], ["shutdown", "--execute", "--require-healthy"]])

    def test_shutdown_can_leave_the_router_running(self):
        calls = self.run_menu(["2", "y", "", "n", "", "y", "q"])
        self.assertEqual(calls[-1], ["shutdown", "--execute", "--require-healthy", "--leave-router"])

    def test_shutdown_declined_runs_plan_only(self):
        self.assertEqual(self.run_menu(["2", "n", "q"]), [["shutdown"]])

    def test_cold_start_with_automation(self):
        calls = self.run_menu(["4", "y", "y", "n", "q"])
        self.assertEqual(calls, [["start", "--cold"], ["start", "--execute", "--cold", "--with-automation"]])

    def test_supervisor_check(self):
        self.assertEqual(self.run_menu(["6", "1", "n", "q"]), [["supervisor-fix", "mgmt-a"]])

    def test_first_run_offers_setup(self):
        calls = self.run_menu(["n"], cfg=False)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
