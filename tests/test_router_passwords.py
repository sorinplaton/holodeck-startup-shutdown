import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from hss import power, pwexport
from hss.creds import Creds, problem
from hss.lab import Refused
from tests import REAL_IS_LOCAL
from tests.helpers import make_lab

ROUTER = {"holorouter-9.1": "poweredOn", "holo-vcfinstaller": "poweredOff"}

# the shape of SDDC Manager 9.1.2 GET /v1/credentials (fake passwords)
ELEMENTS = [
    {"username": "root", "password": "fake-esx", "credentialType": "SSH", "accountType": "USER",
     "resource": {"resourceName": "esx-01a.site-a.vcf.lab", "resourceType": "ESXI", "domainName": "mgmt-a"}},
    {"username": "svc-vcf-esx-01a", "password": "", "credentialType": "SSH", "accountType": "SERVICE",
     "resource": {"resourceName": "esx-01a.site-a.vcf.lab", "resourceType": "ESXI", "domainName": "mgmt-a"}},
    {"username": "root", "password": "fake-vc-root", "credentialType": "SSH", "accountType": "USER",
     "resource": {"resourceName": "vc-mgmt-a.site-a.vcf.lab", "resourceType": "VCENTER", "domainName": "mgmt-a"}},
    {"username": "administrator@vsphere.local", "password": "fake-sso", "credentialType": "SSO", "accountType": "SYSTEM",
     "resource": {"resourceName": "vc-mgmt-a.site-a.vcf.lab", "resourceType": "PSC", "domainName": "mgmt-a"}},
    {"username": "admin", "password": "fake-nsx", "credentialType": "API", "accountType": "SYSTEM",
     "resource": {"resourceName": "nsx-mgmt-a.site-a.vcf.lab", "resourceType": "NSXT_MANAGER", "domainName": "mgmt-a"}},
    {"username": "backup", "password": "fake-backup", "credentialType": "FTP", "accountType": "SYSTEM",
     "resource": {"resourceName": "sddcmanager-a.site-a.vcf.lab", "resourceType": "BACKUP", "domainName": "mgmt-a"}},
]


def tmpfile(data):
    fd, p = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    return p


class LeaveRouterTest(unittest.TestCase):
    def test_default_powers_the_router(self):
        lab = make_lab({}, outer_states=ROUTER)
        self.assertEqual(lab.leaves_router(), "")
        self.assertEqual([v["name"] for v in lab.router_vms()], ["holorouter-9.1"])

    def test_option_leaves_it_alone(self):
        lab = make_lab({}, outer_states=ROUTER, behaviour={"leave_router": True})
        self.assertEqual(lab.leaves_router(), "leave_router is set")
        self.assertEqual(lab.router_vms(), [])

    def test_running_on_the_router_leaves_it_alone(self):
        lab = make_lab({}, outer_states=ROUTER)
        with mock.patch("hss.util.is_local", return_value=True):
            self.assertEqual(lab.leaves_router(), "the tool runs on the holorouter")
            self.assertEqual(lab.router_vms(), [])

    def test_left_alone_and_down_is_refused(self):
        lab = make_lab({}, outer_states=ROUTER, behaviour={"leave_router": True})
        with mock.patch("hss.util.tcp_up", return_value=False):
            with self.assertRaises(Refused):
                lab.require_router()
        with mock.patch("hss.util.tcp_up", return_value=True):
            lab.require_router()

    def test_shutdown_leaves_the_router_on(self):
        lab = make_lab({}, outer_states=dict(ROUTER, **{"holo-vcfinstaller": "poweredOn"}), behaviour={"leave_router": True})
        stopped = []
        lab.outer.govc = lambda *a, **k: stopped.append(a[-1])
        with mock.patch.object(lab, "wait_for"):
            power.Power(lab).stop_outer_rest()
        self.assertEqual(stopped, ["/dc/vm/holo-vcfinstaller"])

    def test_start_plan_says_so(self):
        lab = make_lab({}, outer_states=ROUTER, behaviour={"leave_router": True})
        rec = {"domains": {"mgmt-a": {"vms": {}}}, "shutdown_done": True, "outer_on": ["holorouter-9.1"], "time": 0}
        out = []
        power.plan_start(lab, out.append, rec)
        self.assertTrue(any("router: left alone (leave_router is set)" in x for x in out), out[:3])

    def test_is_local(self):
        self.assertTrue(REAL_IS_LOCAL("127.0.0.1"))
        self.assertFalse(REAL_IS_LOCAL("192.0.2.1"))     # TEST-NET-1, never on this machine
        self.assertFalse(REAL_IS_LOCAL("not an address"))


class PasswordsTest(unittest.TestCase):
    def test_sddc_layout_is_read_as_is(self):
        p = tmpfile({"elements": ELEMENTS, "pageMetadata": {"totalPages": 1}})
        self.addCleanup(os.remove, p)
        c = Creds([p])
        self.assertEqual(c.get("vc-mgmt-a.site-a.vcf.lab", "root"), ("root", "fake-vc-root"))
        self.assertEqual(c.get("vc-mgmt-a", "administrator"), ("administrator@vsphere.local", "fake-sso"))
        self.assertEqual(c.get("esx-01a.site-a.vcf.lab", "root"), ("root", "fake-esx"))
        self.assertEqual([f for f, k in c.components() if k == "SDDC Manager"], ["sddcmanager-a.site-a.vcf.lab"])
        with open(p) as f:
            self.assertIsNone(problem(json.load(f)))

    def test_bad_file_is_named(self):
        self.assertIn("not a passwords file", problem({"foo": 1}))

    def test_layout_skips_service_accounts_and_adds_the_login(self):
        d = pwexport.layout(ELEMENTS, None, "admin@local", "fake-admin")
        esx = next(c for c in d["components"] if c["FQDN"] == "esx-01a.site-a.vcf.lab")
        self.assertEqual([x["user"] for x in esx["credentials"]], ["root"])
        sd = next(c for c in d["components"] if c["FQDN"] == "sddcmanager-a.site-a.vcf.lab")
        self.assertEqual(sd["componentName"], "SDDC Manager")
        self.assertEqual(sd["credentials"][0], {"type": "API", "user": "admin@local", "password": "fake-admin"})

    def test_export_writes_mode_600_and_never_overwrites(self):
        d = tempfile.mkdtemp()
        out = os.path.join(d, "p.json")
        with mock.patch("hss.pwexport.token", return_value="t"), \
                mock.patch("hss.util.http", return_value={"elements": ELEMENTS, "pageMetadata": {"totalPages": 1}}):
            path, nc, ncred = pwexport.export("10.1.1.5", "admin@local", "fake-admin", out)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual((nc, ncred), (4, 6))
            with self.assertRaises(FileExistsError):
                pwexport.export("10.1.1.5", "admin@local", "fake-admin", out)
            pwexport.export("10.1.1.5", "admin@local", "fake-admin", out, force=True)
        self.assertEqual(Creds([out]).get("sddcmanager-a.site-a.vcf.lab", "admin@local")[1], "fake-admin")

    def test_pages_are_all_read(self):
        pages = [{"elements": ELEMENTS[:3], "pageMetadata": {"totalPages": 2}},
                 {"elements": ELEMENTS[3:], "pageMetadata": {"totalPages": 2}}]
        with mock.patch("hss.util.http", side_effect=pages) as h:
            self.assertEqual(len(pwexport.fetch("10.1.1.5", "t")), len(ELEMENTS))
        self.assertIn("pageNumber=1", h.call_args_list[1][0][0])


if __name__ == "__main__":
    unittest.main()
