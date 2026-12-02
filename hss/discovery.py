"""Discovery: what the lab is made of, read with the lab running and saved as inventory.json.

  domains, clusters, hosts          SDDC Manager /v1/domains, /v1/clusters, /v1/hosts, /v1/nsxt-clusters, /v1/vcenters
  services runtime, VCF Automation  /v1/domains vspClusters (type MANAGEMENT / CONSUMPTION)
  each vCenter / NSX / SDDC VM      the VM lists of the domains' vCenters, matched by address, then by name
  Supervisor per domain             each vCenter's namespace-management API; VKS clusters through the Supervisor
  NSX Edges / VNAs                  each NSX Manager's /api/v1/transport-nodes
  Holodeck VMs and their host       the outer ESXi host or vCenter
Names and addresses SDDC Manager does not give are resolved through the lab DNS (the holorouter).

Only labels of where a password came from are saved (file:<host> or default), never a password.
"""
import base64
import json
import re
import time

from . import util
from .creds import short

RUNTIME_TIER = {"MANAGEMENT": "VCF management services", "CONSUMPTION": "VCF Automation"}


class DiscoveryError(RuntimeError):
    pass


# ---------------------------------------------------------------- SDDC Manager
def sddc_get_all(ip, user, pw):
    tok = util.http(f"https://{ip}/v1/tokens", "POST", body={"username": user, "password": pw}, timeout=60).get("accessToken")
    if not tok:
        raise DiscoveryError("SDDC Manager returned no token")
    h = {"Authorization": "Bearer " + tok}
    return {p: util.http(f"https://{ip}{p}", headers=h, timeout=120).get("elements") or []
            for p in ("/v1/domains", "/v1/clusters", "/v1/hosts", "/v1/nsxt-clusters", "/v1/vcenters", "/v1/sddc-managers")}


ROOT_TRIES = 1   # a VCF 9 vCenter can lock root for good after 3 failures (unlock_time 0)


def build(sddc, resolve):
    """Domains (workload domains first, management last), runtimes and the SDDC Manager from the SDDC Manager answers.
    resolve(fqdn) -> address or None. Pure: no network access besides resolve."""
    hosts_by_id = {h["id"]: h for h in sddc["/v1/hosts"]}
    nsx_by_id = {n["id"]: n for n in sddc["/v1/nsxt-clusters"]}
    domains, runtimes, warnings = [], [], []
    for d in sddc["/v1/domains"]:
        dom = {"name": d["name"], "id": d["id"], "type": d.get("type") or "VI", "managed": True, "why": "",
               "sso": d.get("ssoName")}
        vcs = d.get("vcenters") or []
        if not vcs:
            dom.update(managed=False, why="no vCenter in SDDC Manager")
            domains.append(dom)
            continue
        fq = vcs[0]["fqdn"]
        dom["vcenter"] = {"fqdn": fq, "ip": resolve(fq), "vm": None}
        cls = [c for c in sddc["/v1/clusters"] if (c.get("domain") or {}).get("id") == d["id"]]
        if len(cls) != 1:
            dom.update(managed=False, why=f"{len(cls)} clusters (v1 handles domains with exactly one cluster)")
        c = cls[0] if cls else {}
        dom["cluster"] = {"name": c.get("name"), "vsan": (c.get("primaryDatastoreType") or "VSAN").upper() == "VSAN",
                          "stretched": bool(c.get("isStretched"))}
        if c.get("isStretched"):
            dom.update(managed=False, why="stretched cluster (not handled in v1)")
        dom["hosts"] = []
        for ref in c.get("hosts") or []:
            h = hosts_by_id.get(ref["id"]) or {}
            ip = next((a["ipAddress"] for a in h.get("ipAddresses") or [] if a.get("type") == "MANAGEMENT"), None)
            dom["hosts"].append({"fqdn": h.get("fqdn"), "ip": ip or resolve(h.get("fqdn")), "outer_vm": None})
        dom["hosts"].sort(key=lambda h: h["fqdn"] or "")
        if any(not h["ip"] for h in dom["hosts"]):
            dom.update(managed=False, why="host addresses not resolvable")
        nid = (d.get("nsxtCluster") or {}).get("id")
        n = nsx_by_id.get(nid) or next((x for x in sddc["/v1/nsxt-clusters"] if any(y.get("id") == d["id"] for y in x.get("domains") or [])), None)
        if n:
            dom["nsx"] = {"vip_fqdn": n.get("vipFqdn"), "vip": n.get("vip") or resolve(n.get("vipFqdn")), "shared": len(n.get("domains") or []) > 1,
                          "nodes": [{"fqdn": x.get("fqdn"), "ip": x.get("ipAddress") or resolve(x.get("fqdn")), "vm": None,
                                     "name": x.get("name")} for x in n.get("nodes") or []]}
        else:
            dom["nsx"] = {"nodes": []}
        for v in d.get("vspClusters") or []:
            fq = v.get("platformFqdn")
            if fq:
                runtimes.append({"name": short(fq), "fqdn": fq, "ip": resolve(fq), "prefix": short(fq) + "-",
                                 "type": v.get("type"), "tier": RUNTIME_TIER.get(v.get("type"), "Other")})
        domains.append(dom)
    # an NSX Manager shared by several domains belongs to the first one that lists it; the others must not stop it
    seen = set()
    for dom in domains:
        key = (dom.get("nsx") or {}).get("vip_fqdn")
        if key and key in seen:
            dom["nsx"]["nodes"] = []
            dom["nsx"]["shared_with_other"] = True
            warnings.append(f"{dom['name']}: its NSX Manager {key} also serves another domain; it is stopped with that one")
        seen.add(key)
    domains.sort(key=lambda x: x["type"] == "MANAGEMENT")
    if not any(d["type"] == "MANAGEMENT" for d in domains):
        raise DiscoveryError("SDDC Manager lists no MANAGEMENT domain")
    sm = (sddc.get("/v1/sddc-managers") or [{}])[0]
    sddc_vm = {"fqdn": sm.get("fqdn"), "ip": sm.get("ipAddress") or resolve(sm.get("fqdn")), "vm": None}
    return domains, runtimes, sddc_vm, warnings


# ---------------------------------------------------------------- VM name matching
def match_vm(fqdn, ip, vms):
    """Name of the VM with this address, else one named like the short host name, else None."""
    for v in vms:
        if ip and ip in (v.get("ips") or []):
            return v["name"]
    s = short(fqdn)
    for v in vms:
        if v["name"].lower() == s or v["name"].lower().startswith(s + "."):
            return v["name"]
    return None


def match_outer_host(h, outer_vms):
    """The outer VM that is this nested ESXi host: by guest address, else holo-<short name> / <short name>."""
    for v in outer_vms:
        if h.get("ip") and h["ip"] in (v.get("ips") or []):
            return v["name"]
    s = short(h.get("fqdn"))
    for v in outer_vms:
        n = v["name"].lower()
        if n in (s, f"holo-{s}") or n.endswith(f"-{s}"):
            return v["name"]
    return None


def edges_from(transport_nodes):
    return [{"name": n.get("display_name"), "kind": (n.get("node_deployment_info") or {}).get("resource_type"), "id": n.get("id")}
            for n in transport_nodes
            if (n.get("node_deployment_info") or {}).get("resource_type") in ("EdgeNode", "VirtualNetworkAppliance")]


def vm_list_from_vminfo(d):
    out = []
    for v in d.get("virtualMachines") or []:
        g, cfg = v.get("guest") or {}, v.get("config") or {}
        ips = [g.get("ipAddress")] + [a for n in g.get("net") or [] for a in n.get("ipAddress") or []]
        out.append({"name": v.get("name"), "state": (v.get("runtime") or {}).get("powerState"),
                    "ips": [a for a in ips if a and ":" not in a],
                    "managed_by": ((cfg.get("managedBy") or {}).get("extensionKey") or "")})
    return out


# ---------------------------------------------------------------- live discovery
def discover(cfg, creds, outer, log=print, govc=None):
    """Full discovery. Returns (inventory, warnings). Needs the lab running."""
    from .lab import Lab   # the Lab helpers (govc, ssh) with a partial inventory
    lb = cfg["lab"]
    dns = lb.get("dns")
    resolve = lambda n: util.resolve(n, dns)   # noqa: E731
    warnings = []
    if not util.tcp_up(lb["router"], 53, 4):
        raise DiscoveryError(f"the holorouter {lb['router']} does not answer on port 53: start the lab (or the router) first")
    sd_name = lb.get("sddc_manager") or next((f for f, c in creds.components() if c == "SDDC Manager"), None)
    if not sd_name:
        raise DiscoveryError("no SDDC Manager: set lab.sddc_manager in the config")
    sd_ip = resolve(sd_name)
    if not sd_ip:
        raise DiscoveryError(f"{sd_name} does not resolve through {dns}")
    log(f"SDDC Manager {sd_name} ({sd_ip}): reading domains, clusters, hosts, NSX")
    u, p = creds.get(sd_name, "admin@local")
    sddc = sddc_get_all(sd_ip, u, p)
    domains, runtimes, sddc_vm, w = build(sddc, resolve)
    warnings += w
    sddc_vm.update(fqdn=sddc_vm["fqdn"] or sd_name, ip=sddc_vm["ip"] or sd_ip)
    mg = next(d for d in domains if d["type"] == "MANAGEMENT")
    inv = {"version": 1, "time": time.time(), "sddc": sddc_vm, "domains": domains, "runtimes": runtimes, "ops": None,
           "outer": {"kind": cfg["outer"]["kind"], "url": cfg["outer"]["url"], "vms": {}}, "unmanaged": []}

    # vCenter logins: which password works (labels only)
    for d in domains:
        vc = d.get("vcenter")
        if not vc or not vc.get("ip"):
            continue
        vc["sso_user"] = f"administrator@{d.get('sso') or mg.get('sso') or 'vsphere.local'}"
        vc["up"] = util.tcp_up(vc["ip"], 443, 4)
        if not vc["up"]:
            d["supervisor"] = {"present": None, "status": "unknown (vCenter not answering)"}
            continue
        for label, user, pw in creds.candidates(vc["fqdn"], vc["sso_user"], extra=[mg["vcenter"]["fqdn"]]):
            s, b = util.http_status(f"https://{vc['ip']}/api/session", "POST",
                                    {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()})
            if s in (200, 201):
                vc["auth"], vc["_token"] = label, json.loads(b)
                break
        if not vc.get("auth"):
            warnings.append(f"{d['name']}: no working administrator password for {vc['fqdn']} in the passwords file(s)")
        # vCenter locks root after 3 failed logins, on VCF 9.1 for good (faillock unlock_time 0, kept on disk across
        # reboots): never try more than ROOT_TRIES passwords in one run
        tried, cands = [], creds.candidates(vc["fqdn"], "root", extra=[mg["vcenter"]["fqdn"]])
        if cands and cands[0][0] == f"file:{short(vc['fqdn'])}":
            cands = cands[:1]   # its own entry exists: a second (wrong) try would only count towards the lock
        vc["root_tested"] = True
        for label, user, pw in cands[:ROOT_TRIES]:
            tried.append(label)
            rc, out = util.ssh(vc["ip"], user, pw, feed=[("Command>", "exit")], timeout=40)
            if util.prompt_seen(out, "Command>"):
                vc["root_auth"] = label
                break
        if not vc.get("root_auth"):
            warnings.append(f"{d['name']}: no root shell on {vc['fqdn']} with {', '.join(tried)} (needed to stop and start "
                            "wcp). Add its root password to a passwords JSON (repeat --passwords); wrong tries can lock "
                            "root for good (see docs/lessons-learned.md)")
    lab = Lab(cfg, inv, creds, _NullJob(), govc_runner=govc)

    # every VM the reachable vCenters know, to name the appliance VMs
    vms = []
    for d in domains:
        if (d.get("vcenter") or {}).get("auth"):
            try:
                paths = [x for x in lab.gv(d["name"], "find", "/", "-type", "m").splitlines() if x]
                for i in range(0, len(paths), 40):
                    for v in vm_list_from_vminfo(json.loads(lab.gv(d["name"], "vm.info", "-json", *paths[i:i + 40], timeout=300) or "{}")):
                        vms.append({**v, "domain": d["name"]})
            except Exception as e:
                warnings.append(f"{d['name']}: VM list not read ({str(e)[-100:]})")
    for d in domains:
        if d.get("vcenter"):
            d["vcenter"]["vm"] = match_vm(d["vcenter"]["fqdn"], d["vcenter"]["ip"], vms)
        for n in (d.get("nsx") or {}).get("nodes") or []:
            n["vm"] = match_vm(n["fqdn"], n["ip"], vms) or n.get("name")
    sddc_vm["vm"] = match_vm(sddc_vm["fqdn"], sddc_vm["ip"], vms)
    ops_fq = next((f for f, c in creds.components() if c == "VCF Operations"), None)
    if ops_fq:
        ip = resolve(ops_fq)
        inv["ops"] = {"fqdn": ops_fq, "ip": ip, "vm": match_vm(ops_fq, ip, vms)}
    for r in runtimes:
        r["vms"] = sorted(v["name"] for v in vms if v["name"].startswith(r["prefix"]))
        if not r["vms"]:
            warnings.append(f"runtime {r['name']}: no VM named {r['prefix']}* found")

    # Supervisor and VKS per domain
    for d in domains:
        vc = d.get("vcenter") or {}
        tok = vc.pop("_token", None)
        if not tok:
            d.setdefault("supervisor", {"present": None, "status": "unknown (no vCenter login)"})
            continue
        try:
            h = {"vmware-api-session-id": tok}
            cl = util.http(f"https://{vc['ip']}/api/vcenter/namespace-management/clusters", headers=h, timeout=30)
            if not cl:
                d["supervisor"] = {"present": False}
                continue
            s = util.http(f"https://{vc['ip']}/api/vcenter/namespace-management/clusters/{cl[0]['cluster']}", headers=h, timeout=30)
            d["supervisor"] = {"present": True, "status": f"{s.get('config_status')}/{s.get('kubernetes_status')}",
                               "cp_vms": sorted(v["name"] for v in vms if v["domain"] == d["name"] and v["name"].startswith("SupervisorControlPlaneVM"))}
        except Exception as e:
            d["supervisor"] = {"present": None, "status": f"unknown ({str(e)[-80:]})"}
            continue
        if vc.get("root_auth"):
            try:
                from . import vks
                ip, pw = vks.access(lambda c, dn=d["name"]: lab.vc_shell(dn, c))
                d["vks"] = [f"{c['ns']}/{c['name']}" for c in vks.Sup(ip, pw, util.ssh).clusters()]
            except Exception as e:   # the Supervisor password may be in the text: only known-safe reasons are shown
                d["vks"] = None
                why = "no root shell on the vCenter" if "prompt" in str(e) else \
                      "kubectl did not answer" if "kubectl" in str(e) else type(e).__name__
                warnings.append(f"{d['name']}: VKS clusters not listed ({why})")

    # NSX Edges / VNAs per NSX Manager
    for d in domains:
        nsx = d.get("nsx") or {}
        ip = nsx.get("vip") or next((n["ip"] for n in nsx.get("nodes") or [] if n.get("ip")), None)
        d["edges"] = []
        if not nsx.get("nodes") or not ip or not util.tcp_up(ip, 443, 4):
            continue
        u, p = creds.get(nsx["nodes"][0]["fqdn"], "admin", aliases=[nsx.get("vip_fqdn") or ""])
        try:
            tn = util.http(f"https://{ip}/api/v1/transport-nodes", headers={"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}, timeout=60)
            d["edges"] = edges_from(tn.get("results") or [])
        except Exception as e:
            warnings.append(f"{d['name']}: NSX transport nodes not read ({str(e)[-80:]})")

    # outer target: nested hosts, router, other Holodeck VMs
    log(f"outer {outer.kind} {outer.url}: reading the Holodeck VMs")
    ovms = outer.vms()
    for d in domains:
        for h in d.get("hosts") or []:
            h["outer_vm"] = match_outer_host(h, ovms)
            if not h["outer_vm"]:
                d.update(managed=False, why=f"no outer VM found for host {h['fqdn']}")
    used = {h["outer_vm"] for d in domains for h in d.get("hosts") or []}
    for v in ovms:
        role = None
        if v["name"].startswith(tuple(lb["router_vms"])):
            role = "router"
        elif v["name"] in used:
            role = "host"
        elif v["name"].startswith(tuple(lb.get("extra_vms") or [])):
            role = "extra"
        elif re.match(r"^(holo-)?esx-?\d", v["name"]):
            inv["unmanaged"].append({"name": v["name"], "why": "nested ESXi host in no domain (left as it is)"})
        if role:
            inv["outer"]["vms"][v["name"]] = {"role": role, "host": v["host"], "pool": v["pool"]}
    if not any(x["role"] == "router" for x in inv["outer"]["vms"].values()):
        warnings.append(f"no router VM ({', '.join(lb['router_vms'])}*) found on the outer {outer.kind}")

    # appliance VMs that no rule covers (Federation Global Manager, extra appliances)
    known = {d["vcenter"]["vm"] for d in domains if d.get("vcenter")} | {n["vm"] for d in domains for n in (d.get("nsx") or {}).get("nodes") or []} \
        | {sddc_vm["vm"], (inv["ops"] or {}).get("vm")} | {e["name"] for d in domains for e in d["edges"]}
    for v in vms:
        if v["domain"] == mg["name"] and v["name"] not in known and re.match(r"^nsx-", v["name"]):
            why = "NSX Federation Global Manager" if "-gm" in v["name"] else "NSX appliance not in SDDC Manager"
            inv["unmanaged"].append({"name": v["name"], "why": f"{why}: stopped and started as a plain VM, no Federation handling"})
    return inv, warnings


class _NullJob:
    dir = "/nonexistent"

    def log(self, msg):
        pass

    step = log


def keep_known(old, new):
    """Re-check before a shutdown: a value the new discovery could not read (a flaky vCenter call) keeps the old one."""
    prev = {d["name"]: d for d in old.get("domains") or []}
    for d in new.get("domains") or []:
        o = prev.get(d["name"])
        if not o:
            continue
        if (d.get("supervisor") or {}).get("present") is None and (o.get("supervisor") or {}).get("present") is not None:
            d["supervisor"] = o["supervisor"]
        for k in ("auth", "root_auth", "vm"):
            if k == "root_auth" and (d.get("vcenter") or {}).get("root_tested"):
                continue   # tested now and failed: the old label is wrong (or root is locked), do not bring it back
            if not (d.get("vcenter") or {}).get(k) and (o.get("vcenter") or {}).get(k):
                d["vcenter"][k] = o["vcenter"][k]
        if not d.get("cluster", {}).get("name") and o.get("cluster", {}).get("name"):
            d["cluster"]["name"] = o["cluster"]["name"]
    return new


def report(inv):
    """The lines the wizard prints at the end."""
    out = []
    for d in sorted(inv["domains"], key=lambda x: x["type"] != "MANAGEMENT"):
        kind = "Management domain" if d["type"] == "MANAGEMENT" else "Workload domain"
        s = d.get("supervisor") or {}
        sup = "yes" + (f" ({s.get('status')})" if s.get("status") else "") if s.get("present") else \
            ("no" if s.get("present") is False else s.get("status") or "unknown")
        vks = f", {len(d['vks'])} VKS cluster(s)" if d.get("vks") else ""
        line = f"{kind:19} {d['name']:12} {len(d.get('hosts') or []):2} hosts   Supervisor: {sup}{vks}"
        if not d.get("managed"):
            line += f"   NOT MANAGED: {d['why']}"
        out.append(line)
    for r in inv.get("runtimes") or []:
        how = ("powered off and on in the VCF Operations UI (asked at a terminal; runtime API otherwise); started only "
               "when start_automation is on"
               if r["tier"] == "VCF Automation" else "shut down through its runtime API")
        out.append(f"{r['tier']:19} {r['name']:12} {len(r.get('vms') or []):2} nodes   {how}")
    if inv.get("ops"):
        out.append(f"{'VCF Operations':19} {inv['ops'].get('vm') or inv['ops']['fqdn']}   taken offline before its shutdown")
    for u in inv.get("unmanaged") or []:
        out.append(f"{'Not managed':19} {u['name']}   {u['why']}")
    return out


def diff(old, new):
    """What changed between two inventories, as text lines (re-check before a shutdown)."""
    def key(inv):
        return {d["name"]: (d.get("managed"), sorted(h["fqdn"] or "" for h in d.get("hosts") or []),
                            (d.get("supervisor") or {}).get("present"), sorted(e["name"] for e in d.get("edges") or []))
                for d in inv.get("domains") or []}
    a, b, out = key(old), key(new), []
    for n in sorted(set(a) | set(b)):
        if n not in a:
            out.append(f"new domain {n}")
        elif n not in b:
            out.append(f"domain {n} is gone")
        elif a[n] != b[n]:
            names = ("managed", "hosts", "Supervisor", "edges")
            out += [f"{n}: {names[i]} {a[n][i]} -> {b[n][i]}" for i in range(4) if a[n][i] != b[n][i]]
    ra = {r["name"] for r in old.get("runtimes") or []}
    rb = {r["name"] for r in new.get("runtimes") or []}
    out += [f"new runtime {r}" for r in sorted(rb - ra)] + [f"runtime {r} is gone" for r in sorted(ra - rb)]
    return out
