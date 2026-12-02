"""Shared test doubles: the recorded SDDC Manager answers, a Holodeck DNS, a govc replay and an outer target."""
import json
import os
import tempfile

from hss import config
from hss.creds import Creds
from hss.discovery import build
from hss.job import Job
from hss.lab import Lab

FIX = os.path.join(os.path.dirname(__file__), "fixtures")

# Holodeck's standard addresses (site A)
DNS = {
    "vc-mgmt-a": "10.1.1.10", "vc-wld01-a": "10.1.1.11", "vc-wld03-a": "10.1.1.13",
    "nsx-mgmt-a": "10.1.1.20", "nsx-mgmt-01a": "10.1.1.21", "nsx-wld01-a": "10.1.1.24", "nsx-wld01-01a": "10.1.1.25",
    "nsx-shared-a": "10.1.1.80", "nsx-shared-01a": "10.1.1.81", "sddcmanager-a": "10.1.1.5",
    "vsp-01a": "10.1.1.131", "auto-platform-a": "10.1.1.69",
    "esx-11a": "10.1.1.111", "esx-12a": "10.1.1.112", "esx-13a": "10.1.1.113",
}


def resolve(fqdn):
    return DNS.get((fqdn or "").split(".")[0])


def sddc():
    d = json.load(open(os.path.join(FIX, "sddc_holodeck_9.1.json")))
    d.pop("_note", None)
    return d


def inventory():
    """What discovery would save for the recorded lab, with the VM names it matches."""
    domains, runtimes, sd, _ = build(sddc(), resolve)
    for d in domains:
        d["vcenter"].update(vm=d["vcenter"]["fqdn"].split(".")[0], auth="file:vc-mgmt-a", root_auth="file:vc-mgmt-a",
                            sso_user="administrator@vsphere.local")
        for n in d["nsx"]["nodes"]:
            n["vm"] = n["name"]
        for h in d["hosts"]:
            h["outer_vm"] = "holo-" + h["fqdn"].split(".")[0]
        d["supervisor"] = {"present": d["name"] in ("mgmt-a", "wld01-a")}
        d["edges"] = [{"name": f"vna-{d['name'].split('-')[0]}-01a", "kind": "VirtualNetworkAppliance", "id": "x"}]
    sd["vm"] = "sddcmanager-a"
    for r in runtimes:
        r["vms"] = []
    return {"version": 1, "time": 0, "sddc": sd, "domains": domains, "runtimes": runtimes,
            "ops": {"fqdn": "ops-a.site-a.vcf.lab", "ip": "10.1.1.30", "vm": "ops-a"},
            "outer": {"kind": "vcenter", "url": "outer.example", "vms": {"holorouter": {"role": "router"}}}, "unmanaged": []}


def vm(name, state="poweredOn", guest="vmwarePhoton64Guest", tools=True, managed_by=None):
    v = {"name": name, "runtime": {"powerState": state, "connectionState": "connected"},
         "config": {"name": name, "guestId": guest, "hardware": {"numCPU": 4, "memoryMB": 8192}},
         "guest": {"toolsRunningStatus": "guestToolsRunning" if tools else "guestToolsNotRunning"}}
    if managed_by:
        v["config"]["managedBy"] = {"extensionKey": managed_by}
    return v


class FakeGovc:
    """Replays govc against nested hosts (by address) and vCenters: hosts = {ip: [vm dicts]}."""

    def __init__(self, hosts, vcenters=None):
        self.hosts, self.vcenters, self.calls = hosts, vcenters or {}, []

    def __call__(self, env, args, timeout):
        url = env["GOVC_URL"].split("//", 1)[1]
        self.calls.append((url, tuple(args)))
        cmd = args[0]
        if url in self.hosts:
            vms = {v["name"]: v for v in self.hosts[url]}
            if cmd == "ls":
                return "\n".join(f"/ha-datacenter/vm/{n}" for n in vms)
            if cmd == "vm.info":
                return json.dumps({"virtualMachines": [vms[p.rsplit("/", 1)[-1]] for p in args[2:] if p.rsplit("/", 1)[-1] in vms]})
            if cmd == "about":
                return "ESXi"
            if cmd == "vm.power":
                return ""
            raise RuntimeError(f"unexpected host call {args}")
        vc = self.vcenters.get(url, {"vms": [], "cluster": "/dc/host/cluster"})
        if cmd == "find" and "-type" in args and args[args.index("-type") + 1] == "c":
            return vc["cluster"]
        if cmd == "find":
            return "\n".join(f"/dc/vm/{v['name']}" for v in vc["vms"] if v["runtime"]["powerState"] == "poweredOn")
        if cmd == "vm.info":
            want = {p.rsplit("/", 1)[-1] for p in args[2:]}
            return json.dumps({"virtualMachines": [v for v in vc["vms"] if v["name"] in want]})
        raise RuntimeError(f"unexpected vCenter call {args}")


class FakeOuter:
    kind, url = "vcenter", "outer.example"

    def __init__(self, states):
        self.states = states   # {name: powerState}

    def vm(self, name):
        if name not in self.states:
            return None
        return {"name": name, "path": f"/dc/vm/{name}", "state": self.states[name], "host": "/dc/host/c/h1", "pool": None, "ips": []}

    def vms(self, prefixes=None):
        return [self.vm(n) for n in self.states if not prefixes or n.startswith(tuple(prefixes))]

    def state(self, name):
        return self.states.get(name)


def make_lab(hosts, vcenters=None, outer_states=None, behaviour=None, inv=None):
    cfg = config.merge(config.DEFAULTS, {"lab": {"passwords": [os.path.join(FIX, "passwords_example.json")]},
                                         "behaviour": behaviour or {}})
    d = tempfile.mkdtemp(prefix="hss-test-")
    job = Job(d, echo=False)
    return Lab(cfg, inv or inventory(), Creds(cfg["lab"]["passwords"]), job, FakeOuter(outer_states or {}),
               govc_runner=FakeGovc(hosts, vcenters), ssh_runner=lambda *a, **k: (0, ""))
