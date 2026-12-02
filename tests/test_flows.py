"""Whole start / cold-start flows end to end with every lab call stubbed, so a missing method or a wrong name in
the orchestration fails here instead of at the end of a two-hour start."""
import unittest
from unittest import mock

from hss import clocks, discovery, health, power, util, vsan
from hss.lab import Refused
from tests.helpers import inventory, make_lab
from tests.test_power import lab_up


class StartFlow(unittest.TestCase):
    def test_start_runs_to_the_end(self):
        lab = lab_up()
        rec = {"time": 1, "shutdown_done": True, "clusters": {}, "outer_on": ["holorouter", "holo-esx-01a"],
               "domains": {"mgmt-a": {"vms": {}, "ha_off": True}, "wld01-a": {"vms": {}, "ha_off": True}}}
        lab.save_record(rec)
        order = []
        p = power.Power(lab)
        lab.outer.power = mock.Mock(return_value={})
        with mock.patch.object(power.Power, "start_domain", lambda self, d, r, defer=(): order.append(d)), \
                mock.patch.object(util, "tcp_up", return_value=True), \
                mock.patch.object(clocks, "fix_clocks") as fc, \
                mock.patch.object(vsan, "post_start", return_value=[]), \
                mock.patch.object(vsan, "repair_timer_restore") as rt, \
                mock.patch.object(health, "wait_ok", return_value={}), \
                mock.patch.object(power.Power, "fix_nsx_nics"), mock.patch.object(power.Power, "health_after_start"), \
                mock.patch.object(power.Power, "vks_resume") as vr:
            p.start()
        self.assertEqual(order, ["mgmt-a", "wld01-a"])   # management first, then the workload domains
        self.assertEqual(fc.call_args.kwargs["doms"], ["mgmt-a", "wld01-a"])
        rt.assert_called_once()
        self.assertEqual({c.args[0] for c in vr.call_args_list}, {"mgmt-a", "wld01-a"})
        self.assertEqual(lab.load_record(), {})           # record cleared, kept as power-record.last.json
        self.assertTrue(lab.load("power-record.last.json")["shutdown_done"])

    def test_cold_start_runs_to_the_end(self):
        lab = lab_up()
        lab.outer.states["holorouter"] = "poweredOff"
        lab.outer.power = mock.Mock(return_value={})
        with mock.patch.object(util, "tcp_up", return_value=True), \
                mock.patch.object(power.Power, "exit_mm") as mm, \
                mock.patch.object(type(lab), "wait_for"):
            power.Power(lab).start_cold()
        self.assertEqual(lab.outer.power.call_args_list[0].args, (["/dc/vm/holorouter"], "on"))
        self.assertEqual([c.args[0] for c in mm.call_args_list], ["mgmt-a", "wld03-a", "wld01-a"])

    def test_cold_start_replays_the_last_start(self):
        lab = lab_up()
        last = {"time": 5, "shutdown_done": True, "clusters": {"mgmt-a": "/dc/host/c"}, "outer_on": ["holorouter"],
                "ops_offline": True,
                "domains": {"mgmt-a": {"vms": {"NSX Manager": [{"name": "nsx-mgmt-01a", "host": "10.1.1.101"}]},
                                       "ha_off": True, "prepared": True, "ignore_set": True},
                            "gone-a": {"vms": {}}}}
        lab.save("power-record.last.json", last)
        seen = []

        def fake_start(self):
            seen.append(self.lab.load_record())
        with mock.patch.object(power.Power, "start", fake_start):
            power.Power(lab).start_cold()
        rec = seen[0]
        self.assertTrue(rec["outage"] and rec["shutdown_done"])
        self.assertEqual(list(rec["domains"]), ["mgmt-a"])           # a domain no longer in the inventory is dropped
        ds = rec["domains"]["mgmt-a"]
        self.assertEqual((ds["ha_off"], ds["prepared"], ds["ignore_set"]), (False, False, False))   # nothing was done
        self.assertNotIn("ops_offline", rec)
        self.assertEqual(ds["vms"]["NSX Manager"][0]["name"], "nsx-mgmt-01a")

    def test_cold_start_record_is_resumed_by_start(self):
        lab = lab_up()
        lab.save_record({"time": 1, "shutdown_done": True, "outage": 2, "clusters": {}, "outer_on": ["holorouter"],
                         "domains": {"mgmt-a": {"vms": {}}}})
        order = []
        lab.outer.power = mock.Mock(return_value={})
        with mock.patch.object(power.Power, "start_domain", lambda self, d, r, defer=(): order.append(d)), \
                mock.patch.object(util, "tcp_up", return_value=True), \
                mock.patch.object(clocks, "fix_clocks"), mock.patch.object(vsan, "post_start", return_value=[]), \
                mock.patch.object(vsan, "repair_timer_restore"), mock.patch.object(health, "wait_ok", return_value={}), \
                mock.patch.object(power.Power, "fix_nsx_nics"), mock.patch.object(power.Power, "health_after_start"), mock.patch.object(power.Power, "vks_resume"), \
                mock.patch.object(power.Power, "sup_placement", return_value={"warn": ["mgmt-a: test warning"]}):
            power.Power(lab).start()
        self.assertEqual(order, ["mgmt-a"])
        self.assertEqual(lab.job.get()["warnings"], ["mgmt-a: test warning"])
        self.assertNotIn("errors", {k for k, v in lab.job.get().items() if v})
        self.assertNotIn("outage_started", lab.load("power-record.last.json"))

    def test_cold_start_refused_with_a_record(self):
        lab = lab_up()
        lab.save_record({"domains": {"mgmt-a": {}}})
        with self.assertRaises(Refused):
            power.Power(lab).start_cold()


class Unknowns(unittest.TestCase):
    def test_unknown_supervisor_blocks_preflight(self):
        inv = inventory()
        inv["domains"][0]["supervisor"] = {"present": None, "status": "unknown (vCenter not answering)"}
        lab = make_lab({"10.1.1.105": [], "10.1.1.106": [], "10.1.1.107": []}, inv=inv)
        with mock.patch.object(type(lab), "sdk_up", return_value=False):
            bad = power.Power(lab).preflight(["wld01-a"])
        self.assertTrue(any("Supervisor is unknown" in b for b in bad))

    def test_keep_known(self):
        old, new = inventory(), inventory()
        new["domains"][0]["supervisor"] = {"present": None}
        new["domains"][0]["vcenter"].pop("auth")
        discovery.keep_known(old, new)
        self.assertTrue(new["domains"][0]["supervisor"]["present"])
        self.assertEqual(new["domains"][0]["vcenter"]["auth"], "file:vc-mgmt-a")

    def test_keep_known_drops_a_root_label_that_failed_now(self):
        old, new = inventory(), inventory()
        new["domains"][0]["vcenter"].pop("root_auth", None)
        new["domains"][0]["vcenter"]["root_tested"] = True
        discovery.keep_known(old, new)
        self.assertNotIn("root_auth", new["domains"][0]["vcenter"])


if __name__ == "__main__":
    unittest.main()
