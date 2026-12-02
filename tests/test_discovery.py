import unittest

from hss import discovery
from tests.helpers import inventory, resolve, sddc


class Build(unittest.TestCase):
    def setUp(self):
        self.domains, self.runtimes, self.sd, self.warn = discovery.build(sddc(), resolve)
        self.by = {d["name"]: d for d in self.domains}

    def test_order_workload_first_management_last(self):
        self.assertEqual([d["name"] for d in self.domains][-1], "mgmt-a")
        self.assertEqual({d["type"] for d in self.domains[:-1]}, {"VI"})

    def test_hosts_mapped_through_clusters(self):
        self.assertEqual([h["ip"] for h in self.by["mgmt-a"]["hosts"]], ["10.1.1.101", "10.1.1.102", "10.1.1.103", "10.1.1.104"])
        self.assertEqual(len(self.by["wld01-a"]["hosts"]), 3)

    def test_vcenter_off_domain_uses_dns(self):
        # recorded with wld03-a's vCenter off: SDDC Manager gave no cluster name and no host management address
        w3 = self.by["wld03-a"]
        self.assertIsNone(w3["cluster"]["name"])
        self.assertEqual(sorted(h["ip"] for h in w3["hosts"]), ["10.1.1.111", "10.1.1.112", "10.1.1.113"])
        self.assertTrue(w3["managed"], w3["why"])

    def test_runtimes_from_vsp_clusters(self):
        self.assertEqual({(r["name"], r["tier"], r["prefix"]) for r in self.runtimes},
                         {("vsp-01a", "VCF management services", "vsp-01a-"), ("auto-platform-a", "VCF Automation", "auto-platform-a-")})

    def test_nsx_nodes_and_sddc(self):
        self.assertEqual([n["fqdn"] for n in self.by["wld01-a"]["nsx"]["nodes"]], ["nsx-wld01-01a.site-a.vcf.lab"])
        self.assertEqual(self.by["wld01-a"]["nsx"]["nodes"][0]["ip"], "10.1.1.25")
        self.assertEqual(self.sd["ip"], "10.1.1.5")

    def test_vsan_flag(self):
        self.assertTrue(all(d["cluster"]["vsan"] for d in self.domains))

    def test_two_clusters_not_managed(self):
        s = sddc()
        extra = dict(s["/v1/clusters"][0], id="other", name="second")
        s["/v1/clusters"].append(extra)
        doms, *_ = discovery.build(s, resolve)
        d = next(x for x in doms if x["id"] == extra["domain"]["id"])
        self.assertFalse(d["managed"])
        self.assertIn("2 clusters", d["why"])

    def test_no_management_domain(self):
        s = sddc()
        s["/v1/domains"] = [d for d in s["/v1/domains"] if d["type"] != "MANAGEMENT"]
        with self.assertRaises(discovery.DiscoveryError):
            discovery.build(s, resolve)


class Matching(unittest.TestCase):
    def test_match_vm_by_address_then_name(self):
        vms = [{"name": "vCenter-A", "ips": ["10.1.1.10"]}, {"name": "nsx-mgmt-01a", "ips": []}]
        self.assertEqual(discovery.match_vm("vc-mgmt-a.site-a.vcf.lab", "10.1.1.10", vms), "vCenter-A")
        self.assertEqual(discovery.match_vm("nsx-mgmt-01a.site-a.vcf.lab", "10.9.9.9", vms), "nsx-mgmt-01a")
        self.assertIsNone(discovery.match_vm("ops-a.site-a.vcf.lab", None, vms))

    def test_match_outer_host(self):
        ovms = [{"name": "holo-esx-01a", "ips": []}, {"name": "my-esx-02a", "ips": []}, {"name": "x", "ips": ["10.1.1.103"]}]
        self.assertEqual(discovery.match_outer_host({"fqdn": "esx-01a.site-a.vcf.lab", "ip": "10.1.1.101"}, ovms), "holo-esx-01a")
        self.assertEqual(discovery.match_outer_host({"fqdn": "esx-02a.site-a.vcf.lab", "ip": None}, ovms), "my-esx-02a")
        self.assertEqual(discovery.match_outer_host({"fqdn": "esx-03a.site-a.vcf.lab", "ip": "10.1.1.103"}, ovms), "x")

    def test_edges_from_transport_nodes(self):
        tn = [{"display_name": "vna-mgmt-01a", "id": "1", "node_deployment_info": {"resource_type": "VirtualNetworkAppliance"}},
              {"display_name": "edge-01", "id": "2", "node_deployment_info": {"resource_type": "EdgeNode"}},
              {"display_name": "esx-01a", "id": "3", "node_deployment_info": {"resource_type": "HostNode"}}]
        self.assertEqual([e["name"] for e in discovery.edges_from(tn)], ["vna-mgmt-01a", "edge-01"])


class Report(unittest.TestCase):
    def test_report_lines(self):
        inv = inventory()
        inv["domains"][-1]["supervisor"]["status"] = "RUNNING/READY"
        inv["unmanaged"].append({"name": "nsx-gm-01a", "why": "NSX Federation Global Manager"})
        txt = "\n".join(discovery.report(inv))
        self.assertIn("Management domain   mgmt-a", txt)
        self.assertIn("Supervisor: yes (RUNNING/READY)", txt)
        self.assertIn("Supervisor: no", txt)
        self.assertIn("started only when start_automation is on", txt)
        self.assertIn("nsx-gm-01a", txt)
        self.assertTrue(txt.splitlines()[0].startswith("Management domain"))

    def test_diff(self):
        a, b = inventory(), inventory()
        b["domains"][1]["supervisor"]["present"] = True   # wld03-a
        b["domains"] = b["domains"][:2] + [dict(b["domains"][2], name="mgmt-b")]
        d = discovery.diff(a, b)
        self.assertIn("new domain mgmt-b", d)
        self.assertIn("domain mgmt-a is gone", d)
        self.assertTrue(any("Supervisor" in x for x in d))
        self.assertEqual(discovery.diff(a, inventory()), [])


if __name__ == "__main__":
    unittest.main()
