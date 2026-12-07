import copy
import json
import os
import unittest
from unittest import mock

from hss import health, services
from tests.helpers import FIX

REC = json.load(open(os.path.join(FIX, "vsp_services_9.1.2.json")))


def parsed(rec=REC):
    return (services.components(rec["components"]), services.checks(rec["health"]),
            services.nodes(rec["nodes"]))


def rows(rec=REC):
    return services.rows("vsp-01a", *parsed(rec))


class RecordedTest(unittest.TestCase):
    """The answers of a VCF 9.1.2 management services runtime: 11 services Running, 43 checks with one noncritical
    failing (fluentd), 8 nodes Ready."""

    def test_parse(self):
        comps, chks, nds = parsed()
        self.assertEqual(len(comps), 11)
        self.assertTrue(all(c["status"] == "Running" for c in comps))
        self.assertEqual(len(chks), 43)
        self.assertEqual([k["name"] for k in chks if not k["ok"]], ["platform-statefulsets-fluentd-core"])
        self.assertEqual(len(nds), 8)
        self.assertTrue(all(n["ready"] and not n["problems"] for n in nds))

    def test_noncritical_failure_is_a_warning(self):
        r = rows()
        self.assertEqual(r["service vsp-01a/vsp"]["state"], "warn")
        self.assertIn("fluentd", r["service vsp-01a/vsp"]["detail"])
        self.assertEqual({n: x["state"] for n, x in r.items() if x["state"] != "ok"}, {"service vsp-01a/vsp": "warn"})
        self.assertEqual(health.down(r), {})
        self.assertEqual(list(health.warnings(r)), ["service vsp-01a/vsp"])

    def test_recovered_check_with_last_error_counts_as_ok(self):
        # most recorded checks passed but still carry the error of an earlier failure
        self.assertTrue(any(x["ok"] and x["lastError"] for x in REC["health"]["checks"]))
        self.assertEqual(rows()["service vsp-01a/vidb"]["state"], "ok")

    def test_checks_without_component_go_to_the_service_they_are_named_after(self):
        comps, chks, _ = parsed()
        names = {c["name"] for c in comps}
        pg = [k for k in chks if k["name"].startswith("vcf-fleet-lcm-db-health")]
        self.assertEqual([services.owner(k, names) for k in pg], ["vcf-fleet-lcm"])
        self.assertEqual(services.owner({"name": "platform-deployments-core", "component": None}, names), "vsp")

    def test_summary(self):
        self.assertEqual(services.summary(*parsed()),
                         "11/11 services Running, 42/43 checks pass (0 critical, 1 noncritical failing), 8/8 nodes healthy")


class FailureTest(unittest.TestCase):
    def setUp(self):
        self.rec = copy.deepcopy(REC)

    def test_service_not_running_is_down(self):
        next(c for c in self.rec["components"]["components"] if c["name"] == "vidb")["status"] = "Failed"
        r = rows(self.rec)
        self.assertEqual(r["service vsp-01a/vidb"]["state"], "down")
        self.assertIn("status Failed", r["service vsp-01a/vidb"]["detail"])
        self.assertIn("service vsp-01a/vidb", health.down(r))

    def test_critical_check_failing_is_down(self):
        k = next(x for x in self.rec["health"]["checks"] if x["name"].startswith("vcf-sddc-lcm-db-health"))
        k.update(ok=False, contiguousFailures=3, lastError="cluster health check failed: no PostgreSQL pods found")
        r = rows(self.rec)
        self.assertEqual(r["service vsp-01a/vcf-sddc-lcm"]["state"], "down")
        self.assertIn("no PostgreSQL pods found", r["service vsp-01a/vcf-sddc-lcm"]["detail"])

    def test_node_problem_condition_is_down(self):
        n = self.rec["nodes"]["nodes"][2]
        next(c for c in n["status"]["conditions"] if c["type"] == "DiskPressure")["status"] = "True"
        r = rows(self.rec)
        self.assertEqual(r["service vsp-01a/nodes"]["state"], "down")
        self.assertIn(f"{n['name']} DiskPressure", r["service vsp-01a/nodes"]["detail"])

    def test_node_not_ready_is_down(self):
        n = self.rec["nodes"]["nodes"][0]
        next(c for c in n["status"]["conditions"] if c["type"] == "Ready")["status"] = "False"
        self.assertEqual(rows(self.rec)["service vsp-01a/nodes"]["state"], "down")

    def test_no_nodes_is_down(self):
        self.rec["nodes"]["nodes"] = []
        self.assertEqual(rows(self.rec)["service vsp-01a/nodes"]["state"], "down")


class FakeApi:
    ip = "10.1.1.141"

    def __init__(self, rec):
        self.rec = rec

    def call(self, method, path, body=None, timeout=20):
        return {"/api/v1/components": self.rec["components"], "/api/v1/system/health": self.rec["health"],
                "/api/v1/system/inventory/nodes": self.rec["nodes"]}[path]


class FakeLab:
    def __init__(self, ips):
        self.ips = ips
        self.creds = mock.Mock()
        self.creds.get.return_value = ("vmware-system-user", "fake-pw")

    def vm_ips(self, prefix):
        return [(f"{prefix}{i}", ip) for i, ip in enumerate(self.ips)]


RT = {"name": "vsp-01a", "fqdn": "vsp-01a.site-a.vcf.lab", "prefix": "vsp-01a-", "tier": "VCF management services"}


class ReportTest(unittest.TestCase):
    def test_report_from_the_api(self):
        with mock.patch("hss.runtime.connect", return_value=FakeApi(REC)):
            rep = services.report(FakeLab(["10.1.1.141"]), RT)
        self.assertEqual(rep["state"], "warn")
        self.assertEqual(rep["api"], "10.1.1.141")
        self.assertEqual(len(rep["rows"]), 12)    # 11 services + nodes

    def test_off_when_no_node_is_on(self):
        rep = services.report(FakeLab([]), RT)
        self.assertEqual(rep["state"], "off")
        self.assertEqual(services.health_rows(FakeLab([]), RT), {})

    def test_api_error_is_down_and_redacted(self):
        with mock.patch("hss.runtime.connect", side_effect=RuntimeError("login refused for fake-pw")):
            rep = services.report(FakeLab(["10.1.1.141"]), RT)
        self.assertEqual(rep["state"], "down")
        self.assertNotIn("fake-pw", rep["detail"])
        self.assertEqual(list(services.health_rows(FakeLab(["10.1.1.141"]), RT)), ["service vsp-01a"])


class AfterStartTest(unittest.TestCase):
    """The last check of a start waits for runtime services only; warnings never become errors."""

    def run_check(self, answers):
        from hss import power
        me = mock.Mock()
        with mock.patch("hss.health.check_all", side_effect=answers), mock.patch("hss.power.time.sleep"):
            power.Power.health_after_start(me)
        return me.job

    def test_waits_for_a_service_then_reports_the_warning(self):
        down = {"service vsp-01a/vidb": {"state": "down", "detail": "check failing"}}
        fine = {"service vsp-01a/vidb": {"state": "ok", "detail": ""},
                "service vsp-01a/vsp": {"state": "warn", "detail": "noncritical check failing"}}
        job = self.run_check([down, fine])
        job.add_error.assert_not_called()
        job.add_warning.assert_called_once()
        self.assertIn("service vsp-01a/vsp", job.add_warning.call_args[0][0])

    def test_other_problems_are_not_waited_for(self):
        job = self.run_check([{"vcenter mgmt-a": {"state": "down", "detail": "SDK not answering"},
                               "service vsp-01a/vidb": {"state": "down", "detail": "x"}}])
        self.assertEqual(job.add_error.call_count, 2)


if __name__ == "__main__":
    unittest.main()
