"""`init`: the setup wizard. Asks for the outer target, gets the passwords file from SDDC Manager (or takes one), discovers the lab (read-only), writes
the config and the inventory, prints what was found and a dry run of the shutdown. Every answer can also be given as
an option, for a scripted setup."""
import getpass
import json
import os
import sys

from . import config, discovery, power, pwexport, util
from .creds import Creds
from .creds import problem as creds_problem
from .job import Job, save_json
from .lab import Lab
from .outer import Outer


def add_args(p):
    p.add_argument("--outer-kind", choices=("esxi", "vcenter"), help="what the Holodeck VMs run on")
    p.add_argument("--outer-url", help="address of that ESXi host or vCenter")
    p.add_argument("--outer-user")
    p.add_argument("--outer-password-file", help="a file you own (chmod 600) holding only the outer password")
    p.add_argument("--passwords", action="append", help="VCF passwords JSON export (repeat for more than one); without it "
                   "the setup fetches the file from SDDC Manager")
    p.add_argument("--passwords-out", help="where the setup writes the passwords it fetches (default ~/vcf-passwords.json)")
    p.add_argument("--router", help="holorouter address (default 10.1.1.1)")
    p.add_argument("--leave-router", action="store_true", help="never power the holorouter off or on")
    p.add_argument("--sddc", help="SDDC Manager FQDN (default: from the passwords file)")
    p.add_argument("--yes", action="store_true", help="accept the defaults for every question not given as an option")


def ask(prompt, default=None, yes=False, check=None):
    if yes or not sys.stdin.isatty():
        if default in (None, ""):
            raise SystemExit(f"{prompt}: no value given (pass it as an option)")
        return default
    while True:
        v = input(f"{prompt}" + (f" [{default}]" if default not in (None, "") else "") + ": ").strip() or default
        if v in (None, ""):
            continue
        why = check(v) if check else None
        if not why:
            return v
        print(f"  {why}")


def yesno(prompt, default, yes=False):
    if yes or not sys.stdin.isatty():
        return default
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v.startswith("y")


def check_passwords_file(p):
    try:
        with open(os.path.expanduser(p)) as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        return f"cannot read it: {e}"
    return creds_problem(d)


def fetch_passwords(lb, args, y):
    """Write the passwords file from SDDC Manager's credential store (pwexport); returns its path."""
    sd = ask("SDDC Manager FQDN", args.sddc or lb.get("sddc_manager") or "sddcmanager-a.site-a.vcf.lab", y)
    lb["sddc_manager"] = sd
    ip = util.resolve(sd, lb["dns"])
    if not ip:
        raise SystemExit(f"{sd} does not resolve through {lb['dns']}")
    user = ask("SDDC Manager API user", "admin@local", y)
    out = os.path.expanduser(args.passwords_out or "~/vcf-passwords.json")
    pw = os.environ.get("HSS_SDDC_PASSWORD")
    if not pw:
        if not sys.stdin.isatty():
            raise SystemExit("no SDDC Manager password: set $HSS_SDDC_PASSWORD, or pass --passwords FILE")
        pw = getpass.getpass(f"Password for {user} on {sd} (not saved, only the passwords file is): ")
    try:
        path, nc, ncred = pwexport.export(ip, user, pw, out, force=True, sddc_fqdn=sd)
    except Exception as e:
        raise SystemExit(f"could not read the passwords from {sd}: {util.redact(str(e)[-200:], [pw])}")
    print(f"  wrote {path} (mode 600): {ncred} credential(s) of {nc} component(s)")
    return path


def run(args):
    print("holodeck-startup-shutdown setup. Unofficial, not affiliated with Broadcom; for lab use only.\n"
          "Nothing in the lab is changed by this wizard: discovery only reads.\n")
    path = os.path.expanduser(args.config or config.CONFIG_FILE)
    cfg = config.merge(config.DEFAULTS, {})
    if os.path.exists(path):
        cfg = config.load(path)
        print(f"Existing config {path}: its values are the defaults below.\n")
    o, lb, y = cfg["outer"], cfg["lab"], args.yes
    o["kind"] = args.outer_kind or ask("Outer target: what do the Holodeck VMs run on (esxi or vcenter)", o["kind"], y,
                                       lambda v: None if v in ("esxi", "vcenter") else "esxi or vcenter")
    o["url"] = args.outer_url or ask(f"Address of that {o['kind']}", o["url"], y)
    o["user"] = args.outer_user or ask("User", "root" if o["kind"] == "esxi" and o["user"].startswith("administrator") else o["user"], y)
    if args.outer_password_file:
        o["password_file"] = args.outer_password_file
    pw = os.environ.get(o["password_env"]) or None
    if not pw and o.get("password_file") and os.path.exists(os.path.expanduser(o["password_file"])):
        pw = open(os.path.expanduser(o["password_file"])).read().strip()
    if not pw:
        if not sys.stdin.isatty():
            raise SystemExit(f"no outer password: set ${o['password_env']} or --outer-password-file")
        pw = getpass.getpass(f"Password for {o['user']} on {o['url']} (not saved): ")
        print(f"  The tool does not store it. For runs without a prompt (the web page), export {o['password_env']}\n"
              "  or point outer.password_file at a file you create with chmod 600.")
    outer = Outer.from_config(cfg, pw)
    try:
        outer.about()
    except Exception as e:
        raise SystemExit(f"cannot log in to the outer {o['kind']} {o['url']}: {str(e)[-200:]}")
    print(f"  outer {o['kind']} {o['url']}: login OK")
    if o["kind"] == "vcenter":
        o["keep_placement"] = yesno("At start, keep each nested host on its physical host (its DRS VM-to-host rule, "
                                    "else where it ran at shutdown)", o.get("keep_placement", True), y)
    lb["router"] = args.router or ask("Holorouter address", lb["router"], y)
    lb["dns"] = lb["router"]
    if not util.tcp_up(lb["router"], 53):
        raise SystemExit(f"{lb['router']} does not answer DNS: discovery needs the lab running and reachable from this machine")
    default_pw = next((p for p in (lb["passwords"] or []) + [os.path.expanduser("~/passwords-holodeck.json")] if os.path.exists(os.path.expanduser(p))), "")
    files, fetched = args.passwords, False
    interactive = not y and sys.stdin.isatty()
    # scripted (--yes or no terminal): fetched only when $HSS_SDDC_PASSWORD is set, else the existing file is used
    if not files and yesno("Get the passwords from SDDC Manager now (asks for its admin@local password)",
                           interactive or bool(os.environ.get("HSS_SDDC_PASSWORD")), y):
        main, fetched = fetch_passwords(lb, args, y), True
        # the extra files (a password changed since the export) stay, read first; the old main file is replaced
        extra = [p for p in (lb["passwords"] or [])[:-1] if os.path.expanduser(p) != os.path.expanduser(main)
                 and os.path.exists(os.path.expanduser(p))]
        if extra:
            print(f"  Kept, read before it: {', '.join(extra)}")
        files = extra + [main]
    if not files:
        main = ask("Path to the VCF passwords JSON export", default_pw, y, check_passwords_file)
        extra = [p for p in (lb["passwords"] or []) if os.path.expanduser(p) != os.path.expanduser(main)]
        if not y and sys.stdin.isatty():
            print("  A password changed since that export (a vCenter root password, for example) goes in a second file\n"
                  "  with the same layout; it is read before the export.")
            extra = []
            while True:
                more = input("Another passwords file (Enter for none): ").strip()
                if not more:
                    break
                why = check_passwords_file(more)
                if why:
                    print(f"  {why}")
                    continue
                extra.append(more)
        files = extra + [main]
    for f in files:
        why = check_passwords_file(f)
        if why:
            raise SystemExit(f"{f}: {why}")
    lb["passwords"] = [os.path.expanduser(f) for f in files]
    creds = Creds(lb["passwords"])
    sd = args.sddc or lb.get("sddc_manager") or next((f for f, c in creds.components() if c == "SDDC Manager"), "")
    if not fetched:
        lb["sddc_manager"] = ask("SDDC Manager FQDN", sd, y)
    b = cfg["behaviour"]
    b["start_automation"] = yesno("Start VCF Automation at start (it is always shut down cleanly)", b["start_automation"], y)
    b["allow_repairs"] = yesno("Allow automatic repairs (vpxd restart, spherelet restart, Supervisor VM restart)", b["allow_repairs"], y)
    b["allow_force_off"] = yesno("Allow forced power-offs when a clean shutdown does not finish", b["allow_force_off"], y)
    if util.is_local(lb["router"]):
        print("  This machine is the holorouter: the tool never powers it off or on.")
        b["leave_router"] = True
    else:
        b["leave_router"] = args.leave_router or yesno("Leave the holorouter alone (never power it off or on; it must be "
                                                       "running for a start)", b.get("leave_router", False), y)
    cfg["_path"] = path

    print("\nDiscovering the lab (read-only) ...")
    inv, warns = discovery.discover(cfg, creds, outer)
    config.save(cfg, path)
    sdir = config.state_dir(cfg)
    save_json(os.path.join(sdir, "inventory.json"), inv)
    print("\n" + "\n".join(discovery.report(inv)))
    for w in warns:
        print(f"WARNING {w}")
    print(f"\nConfig: {path}\nInventory: {os.path.join(sdir, 'inventory.json')}\n")
    if yesno("Print the shutdown plan now (read-only)", True, y):
        power.plan_shutdown(Lab(cfg, inv, creds, Job(sdir), outer))
    return 0
