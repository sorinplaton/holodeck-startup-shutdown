import json
import os
import struct
import tempfile
import tomllib
import unittest

from hss import config, nsx, power, runtime, util, vks, vsan
from hss.creds import HOLODECK_DEFAULT, Creds
from hss.lab import Refused
from tests.helpers import FIX


class CredsTest(unittest.TestCase):
    def setUp(self):
        self.c = Creds([os.path.join(FIX, "passwords_example.json")])

    def test_exact_short_alias_default(self):
        self.assertEqual(self.c.get("vc-mgmt-a.site-a.vcf.lab", "root"), ("root", "fake-vc-root"))
        self.assertEqual(self.c.get("vc-mgmt-a", "administrator"), ("administrator@vsphere.local", "fake-vc-admin"))
        self.assertEqual(self.c.get("nsx-mgmt-01a.site-a.vcf.lab", "admin", aliases=["nsx-mgmt-a.site-a.vcf.lab"]), ("admin", "fake-nsx-admin"))
        self.assertEqual(self.c.get("esx-05a.site-a.vcf.lab", "root"), ("root", HOLODECK_DEFAULT))

    def test_candidates_labels_hold_no_password(self):
        cands = self.c.candidates("vc-wld01-a.site-a.vcf.lab", "administrator@vsphere.local", extra=["vc-mgmt-a.site-a.vcf.lab"])
        self.assertEqual([x[0] for x in cands], ["file:vc-mgmt-a", "default"])
        self.assertEqual(self.c.by_label("file:vc-mgmt-a", "vc-wld01-a", "administrator@vsphere.local")[1], "fake-vc-admin")
        self.assertEqual(self.c.by_label("default", "vc-wld01-a", "root")[1], HOLODECK_DEFAULT)

    def test_secrets(self):
        self.assertIn("fake-nsx-root", self.c.secrets())
        self.assertEqual(util.redact("pw fake-ops here", self.c.secrets()), "pw *** here")


class ConfigTest(unittest.TestCase):
    def test_round_trip(self):
        cfg = config.merge(config.DEFAULTS, {"outer": {"url": 'a"b\\c'}, "lab": {"passwords": ["/x/p.json"]}})
        back = tomllib.loads(config.dumps(cfg))
        self.assertEqual(back["outer"]["url"], 'a"b\\c')
        self.assertEqual(back["lab"]["passwords"], ["/x/p.json"])
        self.assertIs(back["behaviour"]["allow_force_off"], False)
        self.assertEqual(back["web"]["port"], 8765)

    def test_no_password_keys(self):
        txt = config.dumps(config.DEFAULTS)
        self.assertNotIn("password =", txt)


class UtilTest(unittest.TestCase):
    def test_dns_parse(self):
        q = util._dns_query("vc-mgmt-a.site-a.vcf.lab", 77)
        ans = q[:2] + struct.pack(">HHHHH", 0x8180, 1, 1, 0, 0) + q[12:] + b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + bytes([10, 1, 1, 10])
        self.assertEqual(util.dns_parse(ans, 77), ["10.1.1.10"])
        self.assertEqual(util.dns_parse(ans, 78), [])

    def test_json_stream(self):
        self.assertEqual(util.json_stream('{"a":1}\n{"b":2} '), [{"a": 1}, {"b": 2}])

    def test_wait_for(self):
        t = [0]
        with self.assertRaises(RuntimeError):
            util.wait_for("x", lambda: False, 30, 10, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
        util.wait_for("y", lambda: True, 30)


class VsanParse(unittest.TestCase):
    RESYNC = "Resyncing Objects: 3\n   GB Left To Resync: 12.50\n"
    OBJECTS = "Health Status                                     Number Of Objects\n   healthy                                             812\n   reduced-availability-with-no-rebuild                 4\n   inaccessible                                         0\n"
    OVERVIEW = ("UUID Name Owner Ver DiskGroup Tier SSD Metadata Ops Congestion CMMDS VSI Capacity Used\n"
                "52a0c1aa-1111-2222-3333-444455556666 mpx.vmhba0 esx-02a.site-a.vcf.lab 19 dg1 Cache true green green yes true true 0 0\n")

    def test_parsers(self):
        self.assertEqual(vsan.parse_resync(self.RESYNC), (3, 12.5))
        self.assertIsNone(vsan.parse_resync((1, "'list' object has no attribute 'get'")))
        self.assertEqual(vsan.parse_objects(self.OBJECTS)["reduced"], 4)
        self.assertEqual(vsan.parse_overview(self.OVERVIEW)["52a0c1aa-1111-2222-3333-444455556666"]["congestion"], "yes")

    def test_problems(self):
        h = {"objects": {"inaccessible": 0, "reduced": 4}, "resync_objects": 3, "resync_gb": 12.5, "congested": [],
             "hosts": {"10.1.1.102": {"backlog_gb": 6.9, "elevator": [{"t": "02:20:00Z", "what": "Stuck elevator detection triggered", "disk": ""}]}}}
        p = vsan.problems(h)
        self.assertTrue(any("resync 3" in x for x in p))
        self.assertTrue(any("6.9 GB" in x for x in p))
        self.assertTrue(any("stuck elevator" in x for x in p))
        self.assertEqual([x for x in vsan.problems(h, resync_zero=False, reduced_ok=True) if "resync" in x or "reduced" in x], [])
        self.assertEqual(vsan.problems({"off": True}), [])
        self.assertIn("object health unknown", vsan.problems({"hosts": {}, "congested": []}))


class RuntimeParse(unittest.TestCase):
    def test_recovery(self):
        out = ("vsp-01a-cp-1 Ready control-plane 9d v1.30\nvsp-01a-w-1 Ready,SchedulingDisabled <none> 9d v1.30\n"
               "---MARKER\npower-off-marker 1 9d\n---PODS\n7\n")
        r = runtime.parse_recovery(out, "10.1.1.132")
        self.assertEqual((r["nodes"], r["cordoned"], r["marker"], r["pods_not_running"]), (2, ["vsp-01a-w-1"], True, 7))
        self.assertIn("cordoned", runtime.recovering(r))
        ok = runtime.parse_recovery("a Ready x\n---MARKER\nError from server (NotFound)\n---PODS\n0\n")
        self.assertEqual(runtime.recovering(ok), "")


class NsxCorfu(unittest.TestCase):
    def test_torn_tail(self):
        segs = nsx.parse_segments("SEG /config/corfu/log/9.log 5000 10 -1 \nSEG /config/corfu/log/10.log 900 4 -1 3,700\n")
        self.assertEqual(nsx.torn_tail(segs), 700)
        self.assertIsNone(nsx.torn_tail(nsx.parse_segments("SEG a 900 4 -1 1,100\n")))       # not the last record
        self.assertIsNone(nsx.torn_tail(nsx.parse_segments("SEG a 900 4 -1 1,1\nSEG b 9 4 -1 3,5\n")))  # older segment bad
        self.assertEqual(nsx.torn_tail(nsx.parse_segments("SEG b 990 4 950 3,700\n")), 700)    # plus a half record


class FakeSup:
    def __init__(self):
        self.cl = [{"ns": "demo", "name": "c1", "paused": False}, {"ns": "demo", "name": "c2", "paused": True}]
        self.cordoned = {"c1": {"n1": False, "n2": True}, "c2": {"m1": False}}

    def clusters(self):
        return [dict(c) for c in self.cl]

    def nodes(self, ns, name):
        return dict(self.cordoned[name])

    def in_cluster(self, ns, name, script, timeout=150):
        verb, *nodes = script.replace("$K ", "").replace(" 2>&1", "").split()
        for n in nodes:
            self.cordoned[name][n] = verb == "cordon"
        return 0, ""

    def set_paused(self, ns, name, on):
        next(c for c in self.cl if c["name"] == name)["paused"] = on


class VksRecord(unittest.TestCase):
    def test_only_what_this_shutdown_changed_is_undone(self):
        from tests.helpers import make_lab
        lab = make_lab({})
        s = FakeSup()
        self.assertEqual(vks.cordon(lab, "wld01-a", s), [])
        self.assertEqual(vks.pause(lab, "wld01-a", s), [])
        rec = vks.pending(lab, "wld01-a")
        c1 = next(c for c in rec["clusters"] if c["name"] == "c1")
        c2 = next(c for c in rec["clusters"] if c["name"] == "c2")
        self.assertEqual((c1["paused"], c1["cordoned"]), (True, ["n1"]))       # n2 was cordoned already
        self.assertEqual((c2["paused"], c2["cordoned"]), (False, ["m1"]))      # c2 was paused already
        self.assertEqual(vks.resume(lab, "wld01-a", s, wait_s=0, sleep=lambda x: None), "")
        self.assertEqual(s.cordoned["c1"], {"n1": False, "n2": True})
        self.assertTrue(next(c for c in s.cl if c["name"] == "c2")["paused"])
        self.assertIsNone(vks.pending(lab, "wld01-a"))

    def test_access_parse(self):
        self.assertEqual(vks.access(lambda c: "Cluster: x\nIP: 10.1.1.86\nPWD: s3cret\n"), ("10.1.1.86", "s3cret"))
        with self.assertRaises(RuntimeError):
            vks.access(lambda c: "nothing")

    def test_names_checked(self):
        s = vks.Sup("1.2.3.4", "pw", lambda *a, **k: (0, "{}"))
        with self.assertRaises(RuntimeError):
            s.in_cluster("demo;rm -rf /", "c1", "true")


class Transient(unittest.TestCase):
    def test_refusals_are_final(self):
        self.assertFalse(power.transient(Refused("vSAN not quiet ... timed out")))
        self.assertTrue(power.transient(RuntimeError("HTTP Error 503: Service Unavailable")))
        self.assertFalse(power.transient(RuntimeError("expected one cluster")))


class JobTest(unittest.TestCase):
    def test_lock_and_tail(self):
        from hss.job import Job
        d = tempfile.mkdtemp()
        a, b = Job(d, echo=False), Job(d, echo=False)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        self.assertTrue(b.busy())
        a.step("one")
        a.add_error("k", "boom")
        a.release()
        self.assertFalse(b.busy())
        text, off = b.tail(0)
        self.assertIn("one", text)
        self.assertEqual(b.tail(off)[0], "")
        j = json.load(open(os.path.join(d, "job.json")))
        self.assertEqual((j["step"], j["errors"]["k"]), ("one", "boom"))



class PromptSeen(unittest.TestCase):
    def test_own_error_is_not_a_prompt(self):
        self.assertFalse(util.prompt_seen("Type: vCenter Server\nno 'Command>' prompt", "Command>"))
        self.assertTrue(util.prompt_seen("Connected to service\nCommand> exit", "Command>"))


class OuterUrl(unittest.TestCase):
    def test_scheme_and_path_dropped(self):
        from hss.outer import Outer
        for u in ("10.0.6.21", "https://10.0.6.21", "HTTPS://10.0.6.21/sdk", " 10.0.6.21/ "):
            self.assertEqual(Outer("vcenter", u, "u", "p", runner=lambda a, t: "").url, "10.0.6.21")


if __name__ == "__main__":
    unittest.main()
