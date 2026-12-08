"""Interactive menu: what `holodeck-startup-shutdown` shows when it is started with no arguments at a terminal.
Every entry runs the same command as the command line (so the same plans, confirmations and safety defaults apply):
a shutdown or a start always shows its plan first and then asks for the typed confirmation."""
import getpass
import os
import sys

from . import config, util
from .job import load_json

MENU = [
    ("1", "Plan: what a shutdown and a start would do (read-only)"),
    ("2", "Shut down the lab"),
    ("3", "Start the lab (after a shutdown made by this tool)"),
    ("4", "Start the lab after a power cut (no shutdown record)"),
    ("5", "Status and health check (every appliance and VCF runtime asked to answer)"),
    ("s", "VCF runtime services: every service, its own health checks and the nodes (read-only)"),
    ("6", "Supervisor check, and fixes if needed"),
    ("7", "Reactivate VKS clusters a shutdown left paused or cordoned"),
    ("8", "Discover the lab again (read-only)"),
    ("9", "Setup again (outer target, passwords from SDDC Manager, discovery)"),
    ("w", "Web page (status, buttons, live log) until Ctrl+C"),
    ("q", "Quit"),
]


def yes(prompt, default=False):
    ans = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not ans else ans in ("y", "yes")


def _cfg(path):
    try:
        return config.load(path)
    except FileNotFoundError:
        return None


def _outer_password_once(cfg):
    """Ask for the outer password once per menu session and keep it in this process only (never written)."""
    o = cfg["outer"]
    if os.environ.get(o["password_env"]) or (o.get("password_file") and os.path.exists(os.path.expanduser(o["password_file"]))):
        return
    os.environ[o["password_env"]] = getpass.getpass(f"Password for {o['user']} on {o['url']} (kept for this session only): ")


def _pick_domain(cfg, only_supervisor=False):
    inv = load_json(os.path.join(config.state_dir(cfg), "inventory.json")) or {}
    names = [d["name"] for d in inv.get("domains") or [] if d.get("managed", True)
             and (not only_supervisor or (d.get("supervisor") or {}).get("present"))]
    if not names:
        print("No such domain in the inventory (run Discover).")
        return None
    for i, n in enumerate(names, 1):
        print(f"  {i}. {n}")
    ans = input("Domain number: ").strip()
    return names[int(ans) - 1] if ans.isdigit() and 1 <= int(ans) <= len(names) else None


def run(main, cfg_path=None):
    """main: cli.main, called with the argument list of the chosen command."""
    from .cli import DISCLAIMER
    base = ["--config", cfg_path] if cfg_path else []
    print(f"holodeck-startup-shutdown. {DISCLAIMER}\n")
    cfg = _cfg(cfg_path)
    if cfg is None or not load_json(os.path.join(config.state_dir(cfg), "inventory.json")):
        print("No setup yet: the setup asks where the Holodeck VMs run (an ESXi host or a vCenter) and for SDDC Manager's\n"
              "admin@local password, reads the other passwords from SDDC Manager, and discovers the lab (read-only; the lab\n"
              "must be running).")
        if not yes("Run the setup now?", True):
            return 0
        main(base + ["init"])
        cfg = _cfg(cfg_path)
        if cfg is None:
            return 1
    while True:
        print("\n" + "\n".join(f"  {k}. {t}" for k, t in MENU))
        c = input("Choice: ").strip().lower()
        try:
            if c == "q":
                return 0
            if c in ("1", "2", "3", "4", "5", "6", "7", "8", "w"):
                _outer_password_once(cfg)
            if c == "1":
                main(base + ["plan"])
            elif c == "2":
                main(base + ["shutdown"])                    # the plan
                if not yes("\nShut the lab down now?"):
                    continue
                extra = []
                if yes("Check that everything is healthy first, and refuse if not (recommended)?", True):
                    extra.append("--require-healthy")
                if yes("If a VM's clean shutdown does not finish, force it off?"):
                    extra.append("--allow-force-off")
                if not yes("Back up the NSX Managers and SDDC Manager first (recommended)?", True):
                    extra.append("--no-backups")
                if not (cfg.get("behaviour") or {}).get("leave_router") and \
                        not util.is_local((cfg.get("lab") or {}).get("router", "10.1.1.1")) and \
                        yes("Leave the holorouter running (do not power it off)?"):
                    extra.append("--leave-router")
                main(base + ["shutdown", "--execute"] + extra)
            elif c in ("3", "4"):
                cold = ["--cold"] if c == "4" else []
                main(base + ["start"] + cold)                # the plan
                if not yes("\nStart the lab now?"):
                    continue
                extra = []
                if yes("Also start VCF Automation?"):
                    extra.append("--with-automation")
                if yes("Allow repairs if the Supervisor does not come back (vpxd / spherelet restart)?"):
                    extra.append("--allow-repairs")
                main(base + ["start", "--execute"] + cold + extra)
            elif c == "5":
                main(base + ["status"])
                print()
                main(base + ["health"])
            elif c == "s":
                main(base + ["services"])
            elif c == "6":
                d = _pick_domain(cfg, only_supervisor=True)
                if d:
                    main(base + ["supervisor-fix", d])
                    if yes("Apply the suggested fixes?"):
                        main(base + ["supervisor-fix", d, "--execute"] +
                             (["--allow-repairs"] if yes("Allow repairs (control plane VM, vpxd or spherelet restart)?") else []))
            elif c == "7":
                d = _pick_domain(cfg, only_supervisor=True)
                if d:
                    main(base + ["vks-resume", d])
            elif c == "8":
                main(base + ["discover"])
            elif c == "9":
                main(base + ["init"])
                cfg = _cfg(cfg_path) or cfg
            elif c == "w":
                main(base + ["web"])
            else:
                print("Choose one of the numbers or letters above.")
        except SystemExit as e:   # a refused confirmation or a command's own exit: back to the menu
            if e.code not in (None, 0):
                print(e.code if isinstance(e.code, str) else f"(exit {e.code})")
        except KeyboardInterrupt:
            print("\ninterrupted; back to the menu (a shutdown resumes from its record when run again)")
        except EOFError:
            return 0


if __name__ == "__main__":
    from .cli import main as _main
    sys.exit(run(_main))
