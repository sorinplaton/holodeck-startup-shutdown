"""`passwords-export`: write the passwords file from SDDC Manager's credential store, read-only on the lab side.

  POST /v1/tokens                    {"username": "admin@local", "password": ...} -> {"accessToken"}
  GET  /v1/credentials?pageNumber=N  {"elements": [{"username", "password", "credentialType", "accountType",
                                      "resource": {"resourceName", "resourceType", "domainName"}}], "pageMetadata"}

SDDC Manager 9.1 holds the ESXi, vCenter (root and SSO administrator), NSX Manager and NSX Edge accounts. It does not
hold its own accounts, VCF Operations or the VCF runtime nodes: the file gets the admin@local entry the export logged
in with, and the rest falls back to the Holodeck default password unless a second file gives it. Service accounts
(svc-*) come back without a password and are left out.

The file is created with mode 600 and never overwritten without --force.
"""
import json
import os

from . import util

KIND = {"ESXI": "ESXi", "VCENTER": "vCenter", "PSC": "vCenter", "NSXT_MANAGER": "NSX Manager",
        "NSXT_EDGE": "NSX Edge", "BACKUP": "SDDC Manager"}
NOT_HELD = ("SDDC Manager root and vcf", "VCF Operations admin", "vmware-system-user on the VCF runtime nodes")


def token(sddc, user, pw):
    s, b = util.http_status(f"https://{sddc}/v1/tokens", "POST", {"Content-Type": "application/json"},
                            {"username": user, "password": pw}, timeout=40)
    t = json.loads(b).get("accessToken") if s == 200 else None
    if not t:
        raise RuntimeError(f"SDDC Manager login as {user} failed (HTTP {s})")
    return t


def fetch(sddc, tok):
    """Every element of /v1/credentials, all pages."""
    out, page = [], 0
    while True:
        d = util.http(f"https://{sddc}/v1/credentials?pageNumber={page}", headers={
            "Authorization": "Bearer " + tok, "Accept": "application/json"}, timeout=60)
        out += d.get("elements") or []
        pm = d.get("pageMetadata") or {}
        page += 1
        if page >= int(pm.get("totalPages") or 1):
            return out


def layout(elements, sddc_fqdn=None, user=None, pw=None):
    """The passwords file layout ({"components": [{componentName, FQDN, credentials[{type, user, password}]}]}) from
    /v1/credentials elements, plus the SDDC Manager login when given."""
    comps = {}
    if not sddc_fqdn:   # given as an address: the BACKUP account is SDDC Manager's own
        sddc_fqdn = next(((e.get("resource") or {}).get("resourceName") for e in elements
                          if (e.get("resource") or {}).get("resourceType") == "BACKUP"), None)
    for e in elements:
        r = e.get("resource") or {}
        if not (e.get("username") and e.get("password") and r.get("resourceName")):
            continue
        fq = r["resourceName"].lower()
        c = comps.setdefault(fq, {"componentName": KIND.get(r.get("resourceType"), r.get("resourceType") or "?"),
                                  "FQDN": fq, "credentials": []})
        c["credentials"].append({"type": " ".join(x for x in (e.get("credentialType"), e.get("accountType")) if x),
                                 "user": e["username"], "password": e["password"]})
    if sddc_fqdn and user and pw:
        c = comps.setdefault(sddc_fqdn.lower(), {"componentName": "SDDC Manager", "FQDN": sddc_fqdn.lower(), "credentials": []})
        c["componentName"] = "SDDC Manager"
        c["credentials"].insert(0, {"type": "API", "user": user, "password": pw})
    return {"_note": "Written by holodeck-startup-shutdown passwords-export from SDDC Manager /v1/credentials. "
                     "Keep it private (mode 600).",
            "components": sorted(comps.values(), key=lambda c: (c["componentName"], c["FQDN"]))}


def write(path, data, force=False):
    path = os.path.expanduser(path)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
        f.write("\n")
    return path


def export(sddc, user, pw, out, force=False, sddc_fqdn=None):
    """(path, number of components, number of credentials)."""
    if os.path.exists(os.path.expanduser(out)) and not force:
        raise FileExistsError(f"{out} exists: pass --force to overwrite it")
    tok = token(sddc, user, pw)
    data = layout(fetch(sddc, tok), sddc_fqdn or (None if sddc.replace(".", "").isdigit() else sddc), user, pw)
    p = write(out, data, force)
    return p, len(data["components"]), sum(len(c["credentials"]) for c in data["components"])
