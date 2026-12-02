"""Supervisor placement check (read-only), against canned vCenter answers."""
import json
import unittest
from unittest import mock

from hss import power
from tests.test_power import lab_up


def host(ref, name, mhz, cores, used):
    return {"self": {"type": "HostSystem", "value": ref},
            "summary": {"config": {"name": name + ".site-a.vcf.lab"}, "hardware": {"cpuMhz": mhz, "numCpuCores": cores},
                        "quickStats": {"overallCpuUsage": used}, "runtime": {"connectionState": "connected"}}}


def answers(used_07, ready_ms):
    hosts = {"hostSystems": [host("host-19", "esx-05a", 2694, 8, 6000), host("host-23", "esx-07a", 2100, 8, used_07)]}
    cp = {"virtualMachines": [{"name": "SupervisorControlPlaneVM (1)", "self": {"type": "VirtualMachine", "value": "vm-1"},
                               "runtime": {"powerState": "poweredOn", "host": {"type": "HostSystem", "value": "host-23"}},
                               "config": {"hardware": {"numCPU": 4}}}]}
    metric = {"sample": [{"value": [{"instance": "0", "value": [1]}, {"instance": "", "value": [ready_ms] * 15}]}]}

    def gv(dom, *args, timeout=120):
        if args[:3] == ("find", "/", "-type") and args[3] == "h":
            return "/dc/host/c/esx-05a\n/dc/host/c/esx-07a"
        if args[0] == "find":
            return "/dc/vm/SupervisorControlPlaneVM (1)"
        if args[0] == "host.info":
            return json.dumps(hosts)
        if args[0] == "vm.info":
            return json.dumps(cp)
        if args[0] == "metric.sample":
            return json.dumps(metric)
        raise AssertionError(args)
    return gv


class Placement(unittest.TestCase):
    def test_busy_small_host_warns(self):
        lab = lab_up()
        with mock.patch.object(type(lab), "gv", lambda self, d, *a, **k: answers(16556, 9000)(d, *a, **k)):
            r = power.Power(lab).sup_placement("wld01-a")
        self.assertEqual(r["vms"], [{"name": "SupervisorControlPlaneVM (1)", "host": "esx-07a", "host_cpu_pct": 99, "ready_pct": 11.2}])
        self.assertEqual(len(r["warn"]), 1)
        w = r["warn"][0]
        for part in ("esx-07a (a smaller host)", "host CPU 99%", "CPU ready 11.2%", "esx-05a is at 28%"):
            self.assertIn(part, w)

    def test_quiet_host_no_warning(self):
        lab = lab_up()
        with mock.patch.object(type(lab), "gv", lambda self, d, *a, **k: answers(5000, 400)(d, *a, **k)):
            r = power.Power(lab).sup_placement("wld01-a")
        self.assertEqual(r["warn"], [])
        self.assertEqual(r["vms"][0]["ready_pct"], 0.5)


class PowerOnRace(unittest.TestCase):
    def test_power_on_skips_a_vm_ha_already_started(self):
        lab = lab_up()
        calls = []
        real = lab.gh

        def gh(ip, *args, **k):
            calls.append(args[0])
            return real(ip, *args, **k)
        with mock.patch.object(lab, "gh", gh):
            lab.power_on("10.1.1.101", "vc-mgmt-a")   # replayed as poweredOn
        self.assertNotIn("vm.power", calls)


if __name__ == "__main__":
    unittest.main()
