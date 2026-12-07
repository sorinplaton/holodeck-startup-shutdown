"""Passwords, read from the VCF passwords JSON export at run time. Nothing is ever written to disk or printed.

Two layouts are read:
  the VCF passwords export (the same as Holodeck's, and what passwords-export writes):
    {"components": [{"componentName": "...", "FQDN": "vc-mgmt-a.site-a.vcf.lab",
                     "credentials": [{"type": "...", "user": "root", "password": "..."}]}]}
  SDDC Manager's GET /v1/credentials answer, saved as is:
    {"elements": [{"username": "root", "password": "...", "resource": {"resourceName": "esx-01a...", "resourceType": "ESXI"}}]}

Lookup order for a (host, user): an entry whose FQDN equals the host, then one whose short name equals the host's
short name, then any alias given by the caller (for example the NSX VIP FQDN for an NSX node), and finally the Holodeck
default password. Several files can be given; the first match wins.
"""
import json
import os

HOLODECK_DEFAULT = "VMware123!VMware123!"   # Holodeck's documented default; override with HSS_DEFAULT_PASSWORD


def short(name):
    return (name or "").split(".")[0].lower()


def layout(d):
    """The components layout of a passwords file in either layout."""
    if isinstance(d, dict) and "elements" in d and "components" not in d:
        from .pwexport import layout as from_sddc
        return from_sddc(d.get("elements") or [])
    return d if isinstance(d, dict) else {}


def problem(d):
    """Why d is not a passwords file, or None."""
    comps = layout(d).get("components") or []
    if not comps or not all("FQDN" in c and "credentials" in c for c in comps):
        return ("not a passwords file: neither the VCF passwords export layout (components[].FQDN / credentials[]) "
                "nor SDDC Manager's /v1/credentials answer (elements[])")
    return None


class Creds:
    def __init__(self, paths=(), default=None):
        self.paths = [os.path.expanduser(p) for p in paths if p]
        self.default = default or os.environ.get("HSS_DEFAULT_PASSWORD") or HOLODECK_DEFAULT
        self._entries = None

    def entries(self):
        if self._entries is None:
            out = []
            for p in self.paths:
                with open(p) as f:
                    d = json.load(f)
                for c in layout(d)["components"]:
                    for cr in c.get("credentials") or []:
                        if cr.get("user") and cr.get("password"):
                            out.append({"fqdn": (c.get("FQDN") or "").lower(), "component": c.get("componentName") or "",
                                        "user": cr["user"], "password": cr["password"]})
            self._entries = out
        return self._entries

    def secrets(self):
        """Every known password, for redacting command output."""
        return {e["password"] for e in self.entries()} | {self.default}

    @staticmethod
    def _user_ok(want, have):
        return want is None or have == want or want in have

    def find(self, host, user=None, aliases=()):
        """(user, password) from the files, or None."""
        names = [n.lower() for n in (host, *aliases) if n]
        for n in names:   # exact FQDN
            for e in self.entries():
                if e["fqdn"] == n and self._user_ok(user, e["user"]):
                    return e["user"], e["password"]
        for n in names:   # short name
            for e in self.entries():
                if short(e["fqdn"]) == short(n) and self._user_ok(user, e["user"]):
                    return e["user"], e["password"]
        return None

    def get(self, host, user, aliases=()):
        """(user, password): from the files, else the given user with the Holodeck default password."""
        return self.find(host, user, aliases) or (user, self.default)

    def candidates(self, host, user, aliases=(), extra=()):
        """[(source label, user, password)] to try in order. extra: other hosts whose entry may also work (a workload
        vCenter that shares the management SSO domain). Labels name where a password came from, never the password."""
        out, seen = [], set()
        for h in (host, *extra):
            c = self.find(h, user, aliases if h == host else ())
            if c and c not in seen:
                seen.add(c)
                out.append((f"file:{short(h)}", *c))
        if (user, self.default) not in seen:
            out.append(("default", user, self.default))
        return out

    def by_label(self, label, host, user, aliases=()):
        """Resolve a label saved by discovery (file:<short host> or default) back to (user, password)."""
        if label and label.startswith("file:"):
            c = self.find(label[5:], user)
            if c:
                return c
        return self.get(host, user, aliases)

    def components(self, user=None):
        """[(fqdn, component name)] of entries, optionally only those with this user."""
        return [(e["fqdn"], e["component"]) for e in self.entries() if self._user_ok(user, e["user"])]
