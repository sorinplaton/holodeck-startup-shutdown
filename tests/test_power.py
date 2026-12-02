"""Shutdown ordering and the safety defaults, against a replayed lab (no network)."""
import unittest
from unittest import mock

from hss import power, util, vsan
from hss.lab import Refused
from tests.helpers import make_lab, vm

WCP = "com.vmware.vcenter.wcp"
MGMT_HOST = "10.1.1.101"
WLD_HOST = "10.1.1.105"
HOSTS = {
    MGMT_HOST: [vm("vc-mgmt-a"), vm("vc-wld01-a"), vm("nsx-mgmt-01a", tools=False), vm("nsx-wld01-01a"), vm("sddcmanager-a"),
                vm("ops-a"), vm("vsp-01a-abcde"), vm("auto-platform-a-xyz"), vm("vna-mgmt-01a", tools=False),
                vm("SupervisorControlPlaneVM (1)"), vm("vCLS-1"), vm("license-01a"), vm("nsx-gm-01a"),
                vm("mon-mgmt-np-1", managed_by=WCP), vm("mon-mgmt-cp-1", managed_by=WCP),
                vm("harbor-pod", guest="crxPod1Guest"), vm("old-vm", state="poweredOff")],
    WLD_HOST: [vm("vna-wld01-01a"), vm("tiny-01"), vm("SupervisorControlPlaneVM (2)")],
}
VC = {"10.1.1.10": {"cluster": "/dc/host/cluster-mgmt-01a",
                    "vms": [vm("mon-mgmt-np-1", managed_by=WCP), vm("mon-mgmt-cp-1", managed_by=WCP)]},
      "10.1.1.11": {"cluster": "/dc/host/cluster-wld01-01a", "vms": []}}


def lab_up(**kw):
    # only one host per domain answers in this replay; the others hold nothing
    hosts = {**HOSTS, **{f"10.1.1.10{i}": [] for i in (2, 3, 4, 6, 7)}}
    states = {f"holo-esx-0{i}a": "poweredOn" for i in range(1, 8)}
    states.update({f"holo-esx-1{i}a": "poweredOff" for i in (1, 2, 3)}, holorouter="poweredOn")
    return make_lab(hosts, VC, states, **kw)


class Layout(unittest.TestCase):
    def test_classify(self):
        lab = lab_up()
        owned = lab.managed("mgmt-a")
        lay = lab.layout(owned, ["mgmt-a"])["mgmt-a"]
        names = {g: sorted(v["name"] for v in vs) for g, vs in lay.items()}
        self.assertEqual(names["Management vCenter"], ["vc-mgmt-a"])
        self.assertEqual(names["Workload vCenter"], ["vc-wld01-a"])
        self.assertEqual(names["NSX Manager"], ["nsx-gm-01a", "nsx-mgmt-01a", "nsx-wld01-01a"])
        self.assertEqual(names["VCF management services"], ["vsp-01a-abcde"])
        self.assertEqual(names["VCF Automation"], ["auto-platform-a-xyz"])
        self.assertEqual(names["VKS worker"], ["mon-mgmt-np-1"])
        self.assertEqual(names["VKS control plane"], ["mon-mgmt-cp-1"])
        self.assertEqual(names["Pod"], ["harbor-pod"])
        self.assertEqual(names["NSX Edge / VNA"], ["vna-mgmt-01a"])
        self.assertEqual(names["License server"], ["license-01a"])
        self.assertNotIn("old-vm", str(names))

    def test_own_vms(self):
        lab = lab_up()
        lay = lab.layout([], ["mgmt-a"])["mgmt-a"]
        vc, nsx = power.Power(lab).own_vms("wld01-a", lay)
        self.assertEqual(([v["name"] for v in vc], [v["name"] for v in nsx]), (["vc-wld01-a"], ["nsx-wld01-01a"]))
        self.assertEqual(power.Power(lab).own_vms("mgmt-a", lay), ([], []))


class Plan(unittest.TestCase):
    def plan(self, **behaviour):
        lab = lab_up(behaviour=behaviour or None)
        out = []
        with mock.patch.object(util, "tcp_up", return_value=True), mock.patch.object(type(lab), "sdk_up", return_value=True), \
                mock.patch.object(vsan, "have_pyvmomi", return_value=True):
            power.plan_shutdown(lab, out.append)
        return "\n".join(out)

    def test_order(self):
        txt = self.plan()
        i = lambda s: txt.index(s)   # noqa: E731
        self.assertIn("Domains with hosts running: wld01-a, mgmt-a; off: wld03-a", txt)
        # workload domain first, with its own vCenter and NSX Manager, before anything in mgmt
        self.assertLess(i("its NSX Manager nsx-wld01-01a"), i("power off hosts holo-esx-05a"))
        self.assertLess(i("power off hosts holo-esx-05a"), i("its vCenter vc-wld01-a"))
        self.assertLess(i("its vCenter vc-wld01-a"), i("\nmgmt-a:"))
        # VCF 9.1: a workload domain with vSphere Supervisor uses reboot_helper.py
        self.assertIn("reboot_helper prepare (VCF 9.1, domain with vSphere Supervisor)", txt[:i("\nmgmt-a:")])
        # mgmt: Supervisor and VKS first, VCF Automation in the VCF Operations UI, runtime through its API, NSX, SDDC
        # Manager, then the vSAN Shutdown Cluster wizard, which also shuts down the management vCenter; then the router
        m = txt[i("\nmgmt-a:"):]
        order = [m.index(s) for s in ("VKS: cordon", "Supervisor:", "VKS worker", "Pod (forced off",
                                      "VCF Automation (in the VCF Operations UI", "VCF management services (runtime API",
                                      "VCF Operations (cluster offline", "NSX Edge / VNA", "NSX Manager:", "SDDC Manager",
                                      "vSAN Shutdown Cluster", "it also shuts down vc-mgmt-a")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("Management vCenter", m)
        self.assertNotIn("HA off", m)
        self.assertIn("last: holorouter", txt)
        self.assertIn("[no VMware Tools: NSX API or refuse]", txt)
        self.assertIn("Nothing was changed", txt)

    def test_manual_vsan_method(self):
        m = self.plan(vsan_method="manual")
        m = m[m.index("\nmgmt-a:"):]
        self.assertLess(m.index("Management vCenter"), m.index("reboot_helper prepare"))
        self.assertIn("HA off", m)
        self.assertNotIn("vSAN Shutdown Cluster", m)

    def test_workload_appliances_listed_once(self):
        txt = self.plan()
        self.assertEqual(txt.count("nsx-wld01-01a"), 1)
        self.assertEqual(txt.count("vc-wld01-a"), 1)
        self.assertNotIn("Workload vCenter", txt[txt.index("\nmgmt-a:"):])

    def test_settings_shown_off_by_default(self):
        txt = self.plan()
        self.assertIn("allow_force_off=off", txt)
        self.assertIn("allow_repairs=off", txt)


class Safety(unittest.TestCase):
    def test_force_off_refused_by_default(self):
        lab = lab_up()
        with mock.patch.object(util, "tcp_up", return_value=False):
            with self.assertRaises(Refused):
                lab.force_off(MGMT_HOST, "ops-a", "still on after 900 s")
        self.assertFalse(any(a[1][0] == "vm.power" for a in lab._govc.calls))

    def test_force_off_allowed_with_flag(self):
        lab = lab_up(behaviour={"allow_force_off": True})
        with mock.patch.object(util, "tcp_up", return_value=False):
            lab.force_off(MGMT_HOST, "ops-a", "still on after 900 s")
        self.assertIn((MGMT_HOST, ("vm.power", "-off", "-force", "/ha-datacenter/vm/ops-a")), lab._govc.calls)
        self.assertEqual(lab.job.get()["forced"], ["ops-a: still on after 900 s"])

    def test_pods_always_forced(self):
        lab = lab_up()
        with mock.patch.object(util, "tcp_up", return_value=False):
            lab.force_off(MGMT_HOST, "harbor-pod", "vSphere pod", always=True)
        self.assertNotIn("forced", lab.job.get())

    def test_vpxd_restart_needs_repairs(self):
        lab = lab_up()
        self.assertFalse(power.Power(lab).vpxd_restart("mgmt-a", "tasks hanging"))
        self.assertIn("--allow-repairs", lab.job.get()["errors"]["mgmt-a vCenter"])

    def test_start_without_record_refused(self):
        lab = lab_up()
        with self.assertRaises(Refused) as e:
            power.Power(lab).start()
        self.assertIn("--cold", str(e.exception))

    def test_start_after_partial_shutdown_refused(self):
        lab = lab_up()
        lab.save_record({"domains": {"mgmt-a": {}}, "shutdown_done": False})
        with self.assertRaises(Refused):
            power.Power(lab).start()

    def test_second_job_refused(self):
        lab = lab_up()
        self.assertTrue(lab.job.acquire())
        other = lab_up()
        other.job.dir = lab.job.dir
        other.job.lockfile = lab.job.lockfile
        with self.assertRaises(Refused):
            power.run(other, "start")
        lab.job.release()


if __name__ == "__main__":
    unittest.main()
