"""Configuration (TOML, written by `init`) and the state directory.

The config holds no passwords: it names the passwords JSON export(s) and where the outer target's password comes from
(an environment variable or a file the user owns).
"""
import copy
import os
import tomllib

CONFIG_DIR = os.path.expanduser(os.environ.get("HSS_CONFIG_DIR", "~/.config/holodeck-startup-shutdown"))
STATE_DIR = os.path.expanduser(os.environ.get("HSS_STATE_DIR", "~/.local/state/holodeck-startup-shutdown"))
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.toml")

DEFAULTS = {
    "outer": {
        "kind": "vcenter",          # vcenter | esxi: what the Holodeck VMs (holorouter, holo-esx-*) run on
        "url": "",                  # address of that vCenter or ESXi host
        "user": "administrator@vsphere.local",
        "password_env": "HSS_OUTER_PASSWORD",
        "password_file": "",        # optional: a file you own (chmod 600) holding only that password
        "keep_placement": True,     # vcenter only: move nested hosts back to the physical host they ran on at shutdown
    },
    "lab": {
        "passwords": [],            # VCF passwords JSON export(s)
        "dns": "10.1.1.1",          # holorouter DNS
        "router": "10.1.1.1",       # holorouter address the nested lab is reached through
        "sddc_manager": "",         # FQDN or address of SDDC Manager
        "router_vms": ["holorouter"],                   # outer VM name prefixes: stopped last, started first
        "extra_vms": ["holo-vcfinstaller", "vcf-installer"],   # other outer VM prefixes: stopped before the router
    },
    "behaviour": {
        "start_automation": False,   # start VCF Automation at start (it is always shut down cleanly)
        "allow_force_off": False,    # force VMs off when a clean shutdown does not finish
        "allow_repairs": False,      # vpxd restart, spherelet restart, Supervisor control plane restart
        "backups": True,             # on-demand NSX + SDDC Manager backups before a shutdown (to their configured targets)
        "leave_router": False,       # never power the holorouter off or on (it must be running); always so when the
                                     # tool runs on the holorouter itself
        "fix_clocks": True,          # step appliance clocks that are off by more than 30 s after a start
        "vsan_repair_minutes": 1440,  # vSAN object repair timer during the outage (restored at start)
        # documented: VCF 9.1 per domain (vSAN Shutdown/Restart Cluster wizard for the management domain and workload
        # domains without vSphere Supervisor, reboot_helper.py for workload domains with one); manual: reboot_helper.py
        # everywhere; wizard: the wizard everywhere
        "vsan_method": "documented",
    },
    "web": {"bind": "127.0.0.1", "port": 8765},
}


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path=None):
    path = os.path.expanduser(path or CONFIG_FILE)
    if not os.path.exists(path):
        raise FileNotFoundError(f"no config at {path}: run 'holodeck-startup-shutdown init' first")
    with open(path, "rb") as f:
        cfg = merge(DEFAULTS, tomllib.load(f))
    cfg["_path"] = path
    return cfg


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def dumps(cfg, comments=None):
    """TOML text for a two-level dict of str/int/bool/list values (all this config needs)."""
    lines = []
    for sec, vals in cfg.items():
        if sec.startswith("_"):
            continue
        lines.append(f"[{sec}]")
        for k, v in vals.items():
            c = (comments or {}).get(f"{sec}.{k}")
            lines.append(f"{k} = {_val(v)}" + (f"   # {c}" if c else ""))
        lines.append("")
    return "\n".join(lines)


def save(cfg, path=None):
    path = os.path.expanduser(path or cfg.get("_path") or CONFIG_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(dumps(cfg))
    os.replace(tmp, path)
    return path


def state_dir(cfg=None):
    d = os.path.expanduser((cfg or {}).get("state_dir") or STATE_DIR)
    os.makedirs(d, exist_ok=True)
    return d
