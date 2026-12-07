"""hss.vim, the standard-library vSphere/vSAN client: requests are byte-for-byte what pyVmomi 9.0 sends (versionId
attributes aside: they carry no meaning for the server), answers parse to the shapes govc printed."""
import json
import re
import unittest
import xml.etree.ElementTree as ET

from hss import vim

ENV_HEAD = ('<?xml version="1.0" encoding="UTF-8"?>\n<soapenv:Envelope xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/" '
            'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n<soapenv:Body>')
ENV_TAIL = '</soapenv:Body>\n</soapenv:Envelope>'

# captured from pyVmomi 9.0.0.0 SoapStubAdapter.SerializeRequest (offline), 2026-12-07
PYVMOMI = {
    "power_off": '<PerformClusterPowerAction xmlns="urn:vsan"><_this type="VsanClusterPowerSystem">vsan-cluster-power-system</_this>'
                 '<cluster type="ClusterComputeResource">domain-c10</cluster><spec><targetPowerStatus>clusterPoweredOff'
                 '</targetPowerStatus><powerOffReason>r</powerOffReason><infraVMs type="VirtualMachine">vm-42</infraVMs></spec>'
                 '</PerformClusterPowerAction>',
    "update": '<UpdateClusterPowerStatus xmlns="urn:vsan"><_this type="VsanClusterPowerSystem">vsan-cluster-power-system</_this>'
              '<cluster type="ClusterComputeResource">domain-c10</cluster><status>vcVMPoweredOn</status></UpdateClusterPowerStatus>',
    "context": '<QueryClusterPowerContext xmlns="urn:vsan"><_this type="VsanClusterPowerSystem">vsan-cluster-power-system</_this>'
               '<cluster type="ClusterComputeResource">domain-c10</cluster></QueryClusterPowerContext>',
    "get_config": '<VsanClusterGetConfig xmlns="urn:vsan"><_this type="VsanVcClusterConfigSystem">vsan-cluster-config-system</_this>'
                  '<cluster type="ClusterComputeResource" xmlns="urn:vim25">domain-c10</cluster></VsanClusterGetConfig>',
    "reconfig": '<VsanClusterReconfig xmlns="urn:vsan"><_this type="VsanVcClusterConfigSystem">vsan-cluster-config-system</_this>'
                '<cluster type="ClusterComputeResource" xmlns="urn:vim25">domain-c10</cluster><vsanReconfigSpec xmlns="urn:vim25">'
                '<modify>false</modify><extendedConfig xmlns="urn:vsan"><objectRepairTimer>1440</objectRepairTimer></extendedConfig>'
                '</vsanReconfigSpec></VsanClusterReconfig>',
    "ha": '<ReconfigureComputeResource_Task xmlns="urn:vim25"><_this type="ClusterComputeResource">domain-c10</_this>'
          '<spec xsi:type="ClusterConfigSpecEx"><dasConfig><enabled>true</enabled></dasConfig></spec><modify>true</modify>'
          '</ReconfigureComputeResource_Task>',
}


def canon(s):
    """Attribute order and versionId do not matter to the server: compare elements, attributes sorted."""
    s = re.sub(r' versionId="[^"]*"', "", s)

    def walk(e):
        return (e.tag, sorted(e.attrib.items()), (e.text or "").strip(), [walk(k) for k in e])
    wrapped = f'<w xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">{s}</w>'
    return walk(ET.fromstring(wrapped))


def resp(inner, ns="urn:vim25"):
    return ET.fromstring(ENV_HEAD.replace("<soapenv:Body>", "") + f'<soapenv:Body>{inner}</soapenv:Body></soapenv:Envelope>')


class Recorder(vim.Client):
    """A client whose transport records the request body and answers from a list."""

    def __init__(self, answers, **kw):
        super().__init__("vc.test", "u", "p", **kw)
        self.sent, self.answers = [], list(answers)

    def _post(self, body, timeout=None):
        self.sent.append(body)
        a = self.answers.pop(0)
        root = resp(a)
        r = list(list(root)[0])[0]
        if r.tag.endswith("Fault"):
            fs = r.find("faultstring")
            d = list(r.find("detail"))[0]
            raise vim.Fault(fs.text, (d.get(f"{{{vim.XSI}}}type") or "").replace("Fault", ""))
        return r


CL = ("ClusterComputeResource", "domain-c10")


class Requests(unittest.TestCase):
    def check(self, key, fn, *args, answer="<R xmlns='urn:vsan'/>", ns="urn:vsan"):
        c = Recorder([answer], path="/vsanHealth" if ns == "urn:vsan" else "/sdk", ns=ns)
        fn(c, *args)
        self.assertEqual(canon(c.sent[0]), canon(PYVMOMI[key]))

    def test_vsan_power_off(self):
        self.check("power_off", vim.vsan_power_action, CL, "clusterPoweredOff", "r", [("VirtualMachine", "vm-42")])

    def test_vsan_update_status(self):
        self.check("update", vim.vsan_update_power_status, CL, "vcVMPoweredOn")

    def test_vsan_context(self):
        self.check("context", vim.vsan_power_context, CL)

    def test_vsan_config(self):
        self.check("get_config", vim.vsan_repair_timer, CL)
        self.check("reconfig", vim.vsan_set_repair_timer, CL, 1440)

    def test_ha(self):
        c = Recorder(["<R xmlns='urn:vim25'><returnval type='Task'>task-9</returnval></R>"])
        c.wait_task = lambda t, *a: None
        c._paths = (1e18, ({"/dc/host/c": CL}, {}, {}))
        vim.run(c, ["cluster.change", "-ha-enabled=true", "/dc/host/c"])
        self.assertEqual(canon(c.sent[0]), canon(PYVMOMI["ha"]))


class Answers(unittest.TestCase):
    def test_power_context(self):
        a = ("<R xmlns='urn:vsan' xmlns:xsi='http://www.w3.org/2001/XMLSchema-instance'><returnval>"
             "<currentClusterPowerStatus>vsanMemberShipUpdateEnabled</currentClusterPowerStatus>"
             "<orderedClusterPowerStatus>clusterPoweredOff</orderedClusterPowerStatus>"
             "<orderedClusterPowerStatus>hostsOutOfMM</orderedClusterPowerStatus>"
             "<lastErrorMessage><key>k</key><message>Invalid toAchievePowerStatus</message></lastErrorMessage>"
             "</returnval></R>")
        c = Recorder([a], path="/vsanHealth", ns="urn:vsan")
        self.assertEqual(vim.vsan_power_context(c, CL), {"currentClusterPowerStatus": "vsanMemberShipUpdateEnabled",
                                                         "lastErrorMessage": "Invalid toAchievePowerStatus", "trackingTask": None})

    def test_fault(self):
        """A SOAP fault (HTTP 500) becomes vim.Fault with the server's text: callers match on it ("current state")."""
        import io
        import urllib.error
        from unittest import mock
        body = (ENV_HEAD + "<soapenv:Fault><faultcode>ServerFaultCode</faultcode><faultstring>The attempted operation cannot "
                "be performed in the current state (Powered on).</faultstring><detail><InvalidPowerStateFault "
                "xmlns='urn:vim25' xsi:type='InvalidPowerState'/></detail></soapenv:Fault>" + ENV_TAIL).encode()
        err = urllib.error.HTTPError("https://h/sdk", 500, "Internal", {}, io.BytesIO(body))
        with mock.patch.object(vim.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(vim.Fault) as cm:
                vim.Client("h", cookie="c").call("PowerOnVM_Task", ("VirtualMachine", "vm-1"))
        self.assertIn("current state", str(cm.exception))
        self.assertEqual(cm.exception.kind, "InvalidPowerState")
        self.assertIsInstance(cm.exception, RuntimeError)

    def test_to_py(self):
        e = ET.fromstring(
            "<val xmlns:xsi='http://www.w3.org/2001/XMLSchema-instance' xsi:type='ArrayOfGuestNicInfo'>"
            "<GuestNicInfo><network>VM Network</network><ipAddress>10.1.1.5</ipAddress><ipAddress>fe80::1</ipAddress>"
            "<connected>true</connected></GuestNicInfo></val>")
        v = vim.to_py(e)
        self.assertEqual(v, [{"network": "VM Network", "ipAddress": ["10.1.1.5", "fe80::1"], "connected": "true"}])
        self.assertEqual(vim.to_py(ET.fromstring("<host type='HostSystem'>host-1</host>")), {"type": "HostSystem", "value": "host-1"})

    def test_vm_json_shape(self):
        o = {"obj": {"type": "VirtualMachine", "value": "vm-1"}, "props": {
            "name": "holorouter", "runtime.powerState": "poweredOn", "runtime.host": {"type": "HostSystem", "value": "host-7"},
            "config.hardware.memoryMB": "4096", "guest.ipAddress": "10.0.6.31",
            "guest.net": {"network": "x", "ipAddress": "10.1.1.1", "connected": "true"},
            "config.managedBy": {"extensionKey": "com.vmware.vcenter.wcp", "type": "x"}}}
        d = vim._vm_json(o)
        self.assertEqual(d["runtime"]["host"]["value"], "host-7")
        self.assertEqual(d["config"]["hardware"]["memoryMB"], 4096)
        self.assertEqual(d["guest"]["net"][0]["ipAddress"], ["10.1.1.1"])
        self.assertEqual(d["config"]["managedBy"]["extensionKey"], "com.vmware.vcenter.wcp")
        self.assertEqual(d["self"]["value"], "vm-1")
        json.dumps(d)


class Paths(unittest.TestCase):
    def test_vapp_under_resource_pool(self):
        """govc paths: a vApp's VMs sit under the vApp, the vApp under its resource pool (not its VM folder)."""
        rows = [
            ("Folder", "group-d1", "Datacenters", None),
            ("Datacenter", "dc-1", "DC1", ("Folder", "group-d1")),
            ("Folder", "group-h", "host", ("Datacenter", "dc-1")),
            ("ClusterComputeResource", "c-1", "Dell", ("Folder", "group-h")),
            ("ResourcePool", "rp-1", "Resources", ("ClusterComputeResource", "c-1")),
            ("VirtualApp", "va-1", "HoloDeck", ("ResourcePool", "rp-1")),
            ("VirtualMachine", "vm-1", "holorouter", None),
            ("Folder", "group-v", "vm", ("Datacenter", "dc-1")),
            ("VirtualMachine", "vm-2", "True-NAS", ("Folder", "group-v")),
        ]
        c = vim.Client("h")
        c._content = {"rootFolder": {"type": "Folder", "value": "group-d1"}}
        objs = []
        for t, v, n, par in rows:
            p = {"name": n}
            if par:
                p["parent"] = {"type": par[0], "value": par[1]}
            if v == "vm-1":
                p["parentVApp"] = {"type": "VirtualApp", "value": "va-1"}
            objs.append({"obj": {"type": t, "value": v}, "props": p})
        c.retrieve = lambda **k: objs
        by_path = c.paths(0)[0]
        self.assertIn("/DC1/host/Dell/Resources/HoloDeck/holorouter", by_path)
        self.assertIn("/DC1/vm/True-NAS", by_path)
        out = vim.run(c, ["find", "/", "-type", "m"])
        self.assertEqual(out, "/DC1/host/Dell/Resources/HoloDeck/holorouter\n/DC1/vm/True-NAS\n")
        self.assertEqual(vim.run(c, ["find", "/", "-type", "m", "-name", "holo*"]), "/DC1/host/Dell/Resources/HoloDeck/holorouter\n")
        self.assertEqual(vim.run(c, ["ls", "-L", "VirtualApp:va-1"]), "/DC1/host/Dell/Resources/HoloDeck\n")


if __name__ == "__main__":
    unittest.main()
