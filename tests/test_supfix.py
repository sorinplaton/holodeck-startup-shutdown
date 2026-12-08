import unittest
from unittest import mock

from hss import health, nsx, power, supfix
from hss.lab import Refused
from tests.test_power import lab_up

CP = "SupervisorControlPlaneVM (1)"


def patched(p, nsx_state="STABLE", wcp="STARTED", cp_on=True, cp_down=(), status=("RUNNING", "READY", []), edges_on=True, ha=("master",),
            place_warn=(), keys=(), gap=None):
    vms = [{"name": CP, "on": cp_on, "down": list(cp_down), "ref": "VirtualMachine:vm-1"},
           {"name": "mon-np-1", "on": True, "down": [], "ref": "VirtualMachine:vm-2"}]
    return [mock.patch.object(type(p.lab), "sdk_up", return_value=True),
            mock.patch.object(nsx, "cluster_status", return_value=nsx_state),
            mock.patch.object(supfix, "wcp_state", return_value=wcp),
            mock.patch.object(supfix, "edges_off", return_value=(False, []) if edges_on else (True, ["vna-mgmt-01a (poweredOff)"])),
            mock.patch.object(power.Power, "stuck_host_tasks", return_value={}),
            mock.patch.object(power.Power, "cp_without_keys", return_value=list(keys)),
            mock.patch.object(power.Power, "catalog_gap", return_value=gap),
            mock.patch.object(power.Power, "clusters", return_value={"mgmt-a": "/dc/host/c"}),
            mock.patch.object(power.Power, "ha_states", return_value=list(ha)),
            mock.patch.object(power.Power, "nsx_nic_vms", return_value=vms),
            mock.patch.object(health, "supervisor_status", return_value=status),
            mock.patch.object(power.Power, "sup_placement", return_value={
                "vms": [{"name": CP, "host": "esx-02a", "host_cpu_pct": 40, "ready_pct": 1.0}], "warn": list(place_warn)})]


class Diagnose(unittest.TestCase):
    def run_diag(self, **kw):
        p = power.Power(lab_up())
        ps = patched(p, **kw)
        for x in ps:
            x.start()
        try:
            return {r["check"]: r for r in supfix.diagnose(p, "mgmt-a")}, p
        finally:
            for x in ps:
                x.stop()

    def test_cp_waiting_for_key_catalog(self):   # 2026-12-07: vCenter 9.1.2, Supervisor vsc9.1.1.0 not in its catalog
        rows, _ = self.run_diag(keys=["SupervisorControlPlaneVM (953)"], gap="v1.34.9+vmware.1-vsc9.1.1.0-25712839")
        r = rows["control plane key"]
        self.assertEqual(r["status"], "block")
        self.assertIn("not in the vCenter catalog", r["detail"])
        self.assertIn("no restart fixes it", r["fix"])

    def test_cp_waiting_for_key_other(self):
        rows, _ = self.run_diag(keys=["SupervisorControlPlaneVM (953)"])
        self.assertEqual(rows["control plane key"]["status"], "bad")

    def test_healthy(self):
        rows, _ = self.run_diag()
        self.assertEqual({r["status"] for r in rows.values()}, {"ok"})

    def test_placement_warning(self):
        rows, _ = self.run_diag(place_warn=["mgmt-a: Supervisor control plane on esx-07a: host CPU 98%"])
        self.assertEqual(rows["control plane placement"]["status"], "warn")
        self.assertIn("esx-07a", rows["control plane placement"]["detail"])

    def test_findings(self):
        rows, _ = self.run_diag(wcp="STOPPED", cp_down=["ethernet-1"], ha=("master", "uninitialized"),
                                status=("ERROR", "READY", ["Failed to reconcile ifaces network setting"]))
        self.assertEqual(rows["wcp service"]["status"], "bad")
        self.assertEqual(rows["control plane NSX adapters"]["detail"], f"{CP}: ethernet-1")
        self.assertEqual(rows["HA agents"]["status"], "bad")
        self.assertIn("Failed to reconcile", rows["Supervisor status"]["detail"])

    def test_kubelet_points_to_spherelet(self):
        rows, _ = self.run_diag(status=("RUNNING", "ERROR", ["Kubelet stopped posting node status"]))
        self.assertIn("spherelet", rows["Supervisor status"]["fix"])

    def test_no_root_shell_blocks_instead_of_wcp_fix(self):
        rows, _ = self.run_diag(wcp="no root shell")
        self.assertEqual(rows["vCenter root shell"]["status"], "block")
        self.assertNotIn("wcp service", rows)

    def test_some_edges_off_is_info(self):
        p = power.Power(lab_up())
        with mock.patch.object(supfix, "edge_states", return_value={"vna-1": "poweredOn", "edge-old": "poweredOff"}):
            self.assertEqual(supfix.edges_off(p.lab, "mgmt-a"), (False, ["edge-old (poweredOff)"]))
        with mock.patch.object(supfix, "edge_states", return_value={"vna-1": "poweredOff"}):
            self.assertTrue(supfix.edges_off(p.lab, "mgmt-a")[0])

    def test_no_supervisor(self):
        p = power.Power(lab_up())
        rows = supfix.diagnose(p, "wld03-a")
        self.assertEqual(rows[0]["status"], "info")


class Repair(unittest.TestCase):
    def test_refuses_without_prerequisites(self):
        p = power.Power(lab_up())
        ps = patched(p, nsx_state="DEGRADED", wcp="STOPPED")
        for x in ps:
            x.start()
        try:
            with self.assertRaises(Refused):
                supfix.repair(p, "mgmt-a")
        finally:
            for x in ps:
                x.stop()

    def run_repair(self, fixes=None, **kw):
        p = power.Power(lab_up())
        calls = []
        ps = patched(p, **kw)
        ps += [mock.patch.object(power.Power, n, lambda self, *a, n=n, **k: calls.append(n) or (True if n == "supervisor_cp_on" else None))
               for n in ("clear_mm_tasks", "ensure_ha", "nsx_ports_before_wcp", "supervisor_cp_on", "fix_supervisor_nics",
                         "supervisor_ready", "fix_nsx_nics", "vks_resume")]
        ps.append(mock.patch.object(type(p.lab), "vc_shell", lambda self, d, c: calls.append(c)))
        for x in ps:
            x.start()
        try:
            supfix.repair(p, "mgmt-a", fixes)
        finally:
            for x in ps:
                x.stop()
        return calls

    def test_suggested_order(self):
        calls = self.run_repair(wcp="STOPPED", cp_down=["ethernet-1"])
        self.assertEqual(calls, ["vmon-cli -r wcp", "supervisor_cp_on", "fix_supervisor_nics", "supervisor_ready"])

    def test_all_fixes_in_order(self):
        calls = self.run_repair(fixes=supfix.parse_fixes(["all"]))
        self.assertEqual(calls, ["clear_mm_tasks", "ensure_ha", "nsx_ports_before_wcp", "vmon-cli -r wcp", "supervisor_cp_on",
                                 "fix_supervisor_nics", "supervisor_ready", "fix_nsx_nics", "vks_resume"])

    def test_chosen_fixes_only(self):
        calls = self.run_repair(fixes=supfix.parse_fixes(["vks,ports"]), wcp="STOPPED")
        self.assertEqual(calls, ["nsx_ports_before_wcp", "vks_resume"])

    def test_healthy_does_nothing(self):
        self.assertEqual(self.run_repair(), [])

    def test_parse_fixes(self):
        self.assertEqual(supfix.parse_fixes(["status,ha", "wcp"]), ["ha", "wcp", "status"])
        with self.assertRaises(ValueError):
            supfix.parse_fixes(["ha,reboot"])

    def test_suggested(self):
        rows = [{"check": "VKS clusters", "status": "bad"}, {"check": "HA agents", "status": "bad"},
                {"check": "wcp service", "status": "ok"}]
        self.assertEqual(supfix.suggested(rows), ["ha", "cp", "status", "vks"])
        self.assertEqual(supfix.suggested([{"check": "NSX ports of powered-off VMs", "status": "warn"}]), [])

    def test_cp_restart_needs_allow_repairs(self):
        p = power.Power(lab_up())
        with mock.patch.object(power.Power, "cp_nics_down", return_value={CP: ["ethernet-1"]}), \
                mock.patch("time.sleep"), mock.patch.object(type(p.lab), "vc_shell") as sh:
            p.fix_supervisor_nics("mgmt-a")
        sh.assert_not_called()
        self.assertIn("--allow-repairs", p.job.get()["errors"]["mgmt-a Supervisor"])


if __name__ == "__main__":
    unittest.main()


class KeysCheck(unittest.TestCase):
    """cp_without_keys reads each control plane VM on its own address: kubelet down and hypercrypt waiting."""

    def check(self, txt):
        p = power.Power(lab_up())
        lab = p.lab
        with mock.patch.object(type(lab), "vc_shell", return_value="IP: 10.1.1.85\nPWD: secret\n"), \
                mock.patch.object(type(lab), "vm_ips", return_value=[("SupervisorControlPlaneVM (953)", "10.1.1.86")]), \
                mock.patch.object(lab, "_ssh", return_value=(0, txt)) as ssh:
            out = p.cp_without_keys("mgmt-a")
        self.assertEqual(ssh.call_args[0][:3], ("10.1.1.86", "root", "secret"))
        return out

    def test_waiting(self):
        self.assertEqual(self.check("kubelet=inactive\nhypercrypt.py[609]: INFO:__main__:Keys not present in /dev/shm/secret, "
                                    "will wait indefinitely...\n"), ["SupervisorControlPlaneVM (953)"])

    def test_running(self):
        self.assertEqual(self.check("kubelet=active\nhypercrypt.py[609]: INFO:__main__:Keys not present\n"), [])
