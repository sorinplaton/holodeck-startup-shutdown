"""Command line. Shutdown and start only print the plan unless --execute is given."""
import argparse
import getpass
import json
import os
import sys
import time

from . import __version__, config, discovery, power, util
from .creds import Creds
from .job import Job, load_json, save_json
from .lab import Lab, Refused
from .outer import Outer, OuterError, outer_password

HEALTHY_WAIT_MIN = 10   # shutdown --require-healthy: how long a transient problem may take to clear
DISCLAIMER = "Unofficial tool, not affiliated with or supported by Broadcom. For lab use only."


def outer_for(cfg, interactive):
    try:
        pw = outer_password(cfg)
    except (OuterError, OSError) as e:
        if not interactive:
            raise
        print(e)
        pw = getpass.getpass(f"Password for {cfg['outer']['user']} on {cfg['outer']['url']}: ")
    return Outer.from_config(cfg, pw)


def context(args, need_outer=True):
    cfg = config.load(args.config)
    for flag, key in (("allow_force_off", "allow_force_off"), ("allow_repairs", "allow_repairs"),
                      ("with_automation", "start_automation"), ("leave_router", "leave_router")):
        if getattr(args, flag, False):
            cfg["behaviour"][key] = True
    if getattr(args, "no_backups", False):
        cfg["behaviour"]["backups"] = False
    # someone at a terminal: steps VCF 9.1 documents only in a UI (VCF Automation power in VCF Operations) are asked for
    cfg["behaviour"]["interactive"] = sys.stdin.isatty() and not getattr(args, "yes", False)
    sdir = config.state_dir(cfg)
    inv = load_json(os.path.join(sdir, "inventory.json"))
    if not inv:
        raise SystemExit("no inventory: run 'holodeck-startup-shutdown init' (or 'discover') with the lab running")
    creds = Creds(cfg["lab"]["passwords"])
    outer = outer_for(cfg, sys.stdin.isatty()) if need_outer else None
    return cfg, Lab(cfg, inv, creds, Job(sdir), outer)


def confirm(args, what):
    if args.yes or not sys.stdin.isatty():
        return
    ans = input(f"This will {what}. Type '{args.cmd}' to go on: ").strip()
    if ans != args.cmd:
        raise SystemExit("not confirmed, nothing was changed")


def cmd_plan(args):
    cfg, lab = context(args)
    power.plan_shutdown(lab)
    print()
    power.plan_start(lab)


def cmd_shutdown(args):
    cfg, lab = context(args)
    if not args.execute:
        power.plan_shutdown(lab)
        return 0
    if args.require_healthy and not lab.load_record().get("domains"):
        from . import health
        print("checking that everything is healthy first (appliances, Supervisors, VCF runtimes, VKS clusters)...")
        # 2026-12-01: a Supervisor's kubernetes status flapped to WARNING for a few minutes while two system pods
        # restarted; one reading is not enough to refuse. Re-check for up to HEALTHY_WAIT_MIN.
        end = time.time() + HEALTHY_WAIT_MIN * 60
        while True:
            bad = health.down(health.check_all(lab, vks=True))
            if not bad or time.time() > end:
                break
            print("  not healthy yet, checking again in 60 s: " + "; ".join(f"{n}: {d[:80]}" for n, d in bad.items())[:300], flush=True)
            time.sleep(60)
        if bad:
            raise Refused(f"not shutting down, not healthy after {HEALTHY_WAIT_MIN} min: "
                          + "; ".join(f"{n}: {d[:120]}" for n, d in bad.items()))
        print("all healthy")
    confirm(args, "shut the lab down")

    def rediscover():
        return discovery.discover(cfg, lab.creds, lab.outer, log=lab.job.log)
    return power.run(lab, "shutdown", rediscover)


def cmd_start(args):
    cfg, lab = context(args)
    if not args.execute:
        if args.cold:
            power.plan_cold(lab)
        else:
            power.plan_start(lab)
        return 0
    confirm(args, "start the lab" + (" (cold start)" if args.cold else ""))
    return power.run(lab, "start-cold" if args.cold else "start")


def cmd_health(args):
    """Read-only: every appliance asked to do something real (vCenter, Supervisor, NSX, VCF Operations, SDDC Manager,
    the VCF runtimes). Exit 1 when one that is on does not answer."""
    from . import health
    cfg, lab = context(args, need_outer=False)
    res = health.check_all(lab, vks=not args.no_vks)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        for n, x in res.items():
            print(f"{n:38} {x['state']:8} {x.get('detail', '')}")
    bad, warn = health.down(res), health.warnings(res)
    if not args.json:
        print("\n" + ("All answering." if not bad else f"{len(bad)} not answering: {', '.join(bad)}.")
              + (f" {len(warn)} warning(s): {', '.join(warn)}." if warn else ""))
    return 1 if bad else 0


def cmd_services(args):
    """Read-only: every service of the VCF runtimes (VCF management services, VCF Automation) through the runtime API:
    status and version, the runtime's own health checks, the nodes. Exit 1 when a runtime that is on is down."""
    from . import services
    cfg, lab = context(args, need_outer=False)
    rts = [r for r in lab.inv.get("runtimes") or [] if not args.runtime or r["name"] == args.runtime]
    if not rts:
        raise SystemExit(f"no VCF runtime named {args.runtime!r} in the inventory" if args.runtime else "no VCF runtime in the inventory")
    reps = [services.report(lab, r) for r in rts]
    if args.json:
        print(json.dumps(reps, indent=1))
        return 1 if any(x["state"] == "down" for x in reps) else 0
    for x in reps:
        print(f"{x['tier']} ({x['name']}): {x['state'].upper()}  {x['detail']}")
        if x.get("components"):
            print(f"  API on {x['api']}")
            for n, row in x["rows"].items():
                print(f"  {n.split('/', 1)[1]:24} {row['state']:6} {row['detail']}")
            fail = [k for k in x["checks"] if not k["ok"]]
            if fail or args.all_checks:
                print("  checks" + ("" if args.all_checks else " failing") + ":")
                for k in (x["checks"] if args.all_checks else fail):
                    lvl = "critical" if k["critical"] else "noncritical"
                    print(f"    {'ok  ' if k['ok'] else 'FAIL'} {lvl:11} {k['name']}"
                          + (f" ({k['failures']}x): {k['error'][:160]}" if not k["ok"] else ""))
        print()
    down = [x["name"] for x in reps if x["state"] == "down"]
    warn = [x["name"] for x in reps if x["state"] == "warn"]
    print("All services healthy." if not down and not warn else
          (f"Down: {', '.join(down)}. " if down else "") + (f"Warnings: {', '.join(warn)}." if warn else ""))
    return 1 if down else 0


def cmd_passwords_export(args):
    """Write the passwords file from SDDC Manager's credential store (read-only on the lab side; file mode 600).

    At a terminal it asks for the SDDC Manager, the API user and the password, proposing the defaults
    (--sddc or the config, else the Holodeck name; --user or admin@local). --yes or no terminal: the defaults,
    and the password from $HSS_SDDC_PASSWORD."""
    from . import pwexport, wizard
    sddc = args.sddc
    if not sddc:
        try:
            sddc = config.load(args.config)["lab"].get("sddc_manager")
        except FileNotFoundError:
            sddc = None
    interactive = sys.stdin.isatty() and not args.yes
    sddc = wizard.ask("SDDC Manager FQDN or address", sddc or "sddcmanager-a.site-a.vcf.lab", not interactive)
    user = wizard.ask("SDDC Manager API user", args.user or "admin@local", not interactive)
    args.user = user
    pw = None if interactive else os.environ.get("HSS_SDDC_PASSWORD")
    if not pw:
        if not sys.stdin.isatty():
            raise SystemExit("no SDDC Manager password: set $HSS_SDDC_PASSWORD (no terminal to ask)")
        while not pw:
            pw = getpass.getpass(f"Password for {user} on {sddc} (not saved, only the passwords file is): ")
    try:
        path, nc, ncred = pwexport.export(sddc, args.user, pw, args.out, args.force)
    except FileExistsError as e:
        raise SystemExit(str(e))
    except Exception as e:
        raise SystemExit(f"export failed: {util.redact(str(e)[-300:], [pw])}")
    print(f"Wrote {path} (mode 600): {ncred} credential(s) of {nc} component(s), from {sddc} /v1/credentials, "
          f"plus the {args.user} login.")
    print("SDDC Manager does not hold: " + "; ".join(pwexport.NOT_HELD) + ". The tool uses the Holodeck default "
          "password for those; if yours differ, put them in a second file (same layout) and list it first.")
    return 0


def cmd_status(args):
    cfg = config.load(args.config)
    sdir = config.state_dir(cfg)
    job = Job(sdir)
    j = job.get()
    inv = load_json(os.path.join(sdir, "inventory.json")) or {}
    rec = load_json(os.path.join(sdir, "power-record.json")) or {}
    out = {"job": {**j, "running": bool(j.get("running")) and job.busy()},
           "record": {"exists": bool(rec.get("domains")), "shutdown_done": bool(rec.get("shutdown_done")),
                      "time": rec.get("time"), "domains": sorted(rec.get("domains") or {})},
           "inventory": {"time": inv.get("time"), "domains": [d["name"] for d in inv.get("domains") or []]}}
    if not args.offline:
        try:
            o = outer_for(cfg, sys.stdin.isatty())
            vms = {v["name"]: v["state"] for v in o.vms()}
            out["outer"] = {n: vms.get(n) for n in (inv.get("outer") or {}).get("vms") or {}}
            out["domains"] = {d["name"]: {h["outer_vm"]: vms.get(h["outer_vm"]) for h in d.get("hosts") or [] if h.get("outer_vm")}
                              for d in inv.get("domains") or []}
        except Exception as e:
            out["outer_error"] = str(e)[-200:]
    if args.json:
        print(json.dumps(out, indent=1))
        return
    jj = out["job"]
    print(f"Job: {jj.get('op') or '-'}  {'RUNNING' if jj['running'] else ''}  step: {jj.get('step') or '-'}")
    if jj.get("started"):
        print(f"     started {util.local_time(jj['started'])}" + (f", finished {util.local_time(jj['finished'])}" if jj.get("finished") else ""))
    for k, v in (jj.get("errors") or {}).items():
        print(f"     error {k}: {v}")
    for f in jj.get("forced") or []:
        print(f"     forced off: {f}")
    r = out["record"]
    print("Shutdown record: " + ("none" if not r["exists"] else f"{'complete' if r['shutdown_done'] else 'PART WAY'}, "
                                 f"{util.local_time(r['time'])}, domains {', '.join(r['domains'])}"))
    for d, hs in (out.get("domains") or {}).items():
        on = sum(1 for s in hs.values() if s == "poweredOn")
        print(f"{d:14} hosts on {on}/{len(hs)}")
    for n, s in (out.get("outer") or {}).items():
        if not n.startswith("holo-esx") or s != "poweredOff":
            print(f"  {n:40} {s}")
    if out.get("outer_error"):
        print("outer target not read: " + out["outer_error"])


def cmd_discover(args):
    cfg = config.load(args.config)
    creds = Creds(cfg["lab"]["passwords"])
    outer = outer_for(cfg, sys.stdin.isatty())
    inv, warns = discovery.discover(cfg, creds, outer)
    sdir = config.state_dir(cfg)
    old = load_json(os.path.join(sdir, "inventory.json"))
    save_json(os.path.join(sdir, "inventory.json"), inv)
    print("\n".join(discovery.report(inv)))
    for w in warns:
        print(f"WARNING {w}")
    if old:
        for c in discovery.diff(old, inv):
            print(f"changed: {c}")
    print(f"\nInventory saved to {os.path.join(sdir, 'inventory.json')}")


def cmd_vks_resume(args):
    cfg, lab = context(args, need_outer=False)
    p = power.Power(lab)
    from . import vks
    print(vks.resume(lab, args.domain, p.sup(args.domain), wait_s=1200) or "all undone")


def cmd_supervisor_fix(args):
    from . import supfix
    if args.list_fixes:
        supfix.print_fixes()
        return 0
    if not args.domain:
        raise SystemExit("supervisor-fix: give a domain (or --list-fixes)")
    try:
        chosen = supfix.parse_fixes(args.fix) if args.fix else None
    except ValueError as e:
        raise SystemExit(f"supervisor-fix: {e}")
    cfg, lab = context(args)
    doms = [d for d in lab.domains() if lab.has_supervisor(d)]
    if args.domain not in lab.domains():
        raise SystemExit(f"unknown domain {args.domain!r}; domains with a Supervisor: {', '.join(doms) or 'none'}")
    if lab.job.busy():
        raise Refused("a shutdown or start is running: it handles the Supervisor itself")
    rows = supfix.diagnose(power.Power(lab), args.domain)
    todo = chosen if chosen is not None else supfix.suggested(rows)
    if args.json and not args.execute:
        print(json.dumps({"rows": rows, "suggested": supfix.suggested(rows), "fixes": supfix.FIXES}, indent=1))
        return 0
    supfix.print_rows(rows)
    print(f"\nFixes {'chosen' if chosen is not None else 'suggested'}: {', '.join(todo) or 'none'}")
    if not args.execute:
        if todo:
            print("Nothing was changed. Run with --execute to apply them"
                  + ("" if lab.b.get("allow_repairs") else " (add --allow-repairs for the restarts)")
                  + "; --fix ID[,ID] picks other fixes, --list-fixes lists them.")
        return 1 if any(r["status"] in ("bad", "block") for r in rows) else 0
    if not todo:
        return 0
    confirm(args, f"apply {', '.join(todo)} to the {args.domain} Supervisor")
    return power.run(lab, "supervisor-fix", domain=args.domain, fixes=todo)


def cmd_corfu(args):
    cfg, lab = context(args, need_outer=False)
    from . import nsx
    if args.fix:
        confirm(args, f"back up /config/corfu on {args.vm} and drop a torn last Corfu record if there is one")
    return nsx.corfu(lab, args.vm, fix=args.fix)


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    if a[:1] == ["menu"] or (not a or (len(a) == 2 and a[0] == "--config")) and sys.stdin.isatty():
        from . import menu
        cfgp = a[1] if len(a) == 2 and a[0] == "--config" else (a[2] if a[:1] == ["menu"] and len(a) == 3 and a[1] == "--config" else None)
        return menu.run(main, cfgp)
    ap = argparse.ArgumentParser(prog="holodeck-startup-shutdown", description=f"Ordered shutdown and start of a VCF 9 Holodeck lab. {DISCLAIMER}")
    ap.add_argument("--config", help=f"config file (default {config.CONFIG_FILE})")
    ap.add_argument("--version", action="version", version=__version__)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("menu", help="interactive menu (also what runs with no arguments at a terminal)")
    p = sp.add_parser("init", help="setup wizard: outer target, passwords file, discovery, config, dry run")
    from . import wizard
    wizard.add_args(p)
    sp.add_parser("discover", help="discover the lab again (read-only) and save the inventory")
    sp.add_parser("plan", help="what a shutdown and a start would do (read-only)")
    p = sp.add_parser("health", help="ask every appliance, VCF runtime and VKS cluster to answer (read-only)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-vks", action="store_true", help="skip the VKS clusters (they need the vCenter root shell)")
    p = sp.add_parser("passwords-export", help="write the passwords file from SDDC Manager's credential store (mode 600)")
    p.add_argument("--sddc", help="SDDC Manager FQDN or address (asked at a terminal; default from the config, else sddcmanager-a.site-a.vcf.lab)")
    p.add_argument("--user", help="SDDC Manager API user (default admin@local)")
    p.add_argument("--out", default="~/vcf-passwords.json", help="file to write (default ~/vcf-passwords.json)")
    p.add_argument("--force", action="store_true", help="overwrite the file if it exists")
    p.add_argument("--yes", action="store_true", help="no questions: the defaults, password from $HSS_SDDC_PASSWORD")
    p = sp.add_parser("services", help="health of every service in the VCF runtimes: status, their own checks, nodes (read-only)")
    p.add_argument("runtime", nargs="?", help="only this runtime (inventory name, for example vsp-01a)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all-checks", action="store_true", help="list every check, not only the failing ones")
    p = sp.add_parser("shutdown", help="shut the lab down (plan only without --execute)")
    p.add_argument("--execute", action="store_true", help="really do it")
    p.add_argument("--yes", action="store_true", help="no confirmation prompt")
    p.add_argument("--allow-force-off", action="store_true", help="force VMs off when a clean shutdown does not finish")
    p.add_argument("--allow-repairs", action="store_true", help="allow vpxd / spherelet restarts and the Supervisor VM restart")
    p.add_argument("--no-backups", action="store_true", help="skip the NSX and SDDC Manager backups")
    p.add_argument("--leave-router", action="store_true", help="do not power the holorouter off (also behaviour.leave_router)")
    p.add_argument("--require-healthy", action="store_true",
                   help="refuse unless every appliance, VCF runtime and VKS cluster that is on answers")
    p = sp.add_parser("start", help="start the lab from the shutdown record (plan only without --execute)")
    p.add_argument("--execute", action="store_true", help="really do it")
    p.add_argument("--yes", action="store_true", help="no confirmation prompt")
    p.add_argument("--cold", action="store_true", help="no shutdown record (power cut): ordered start from the last start's record, or router and hosts only")
    p.add_argument("--allow-repairs", action="store_true", help="allow vpxd / spherelet restarts and the Supervisor VM restart")
    p.add_argument("--with-automation", action="store_true", help="also start VCF Automation")
    p.add_argument("--leave-router", action="store_true", help="do not power the holorouter on; it must be running")
    p = sp.add_parser("status", help="job, shutdown record and power state of the Holodeck VMs")
    p.add_argument("--json", action="store_true")
    p.add_argument("--offline", action="store_true", help="do not read the outer target")
    p = sp.add_parser("web", help="small web page: status, Shut down / Start, live log")
    p.add_argument("--bind")
    p.add_argument("--port", type=int)
    p = sp.add_parser("vks-resume", help="unpause and uncordon what a shutdown left paused or cordoned")
    p.add_argument("domain")
    p = sp.add_parser("supervisor-fix", help="diagnose a Supervisor (read-only) and repair it with --execute")
    p.add_argument("domain", nargs="?")
    p.add_argument("--execute", action="store_true", help="apply the fixes (by default the ones the diagnosis suggests)")
    p.add_argument("--fix", action="append", metavar="ID[,ID]", help="apply only these fixes, or 'all' (see --list-fixes)")
    p.add_argument("--list-fixes", action="store_true", help="list the fixes and exit")
    p.add_argument("--allow-repairs", action="store_true", help="also restart the control plane VM, vpxd or spherelet when needed")
    p.add_argument("--yes", action="store_true", help="no confirmation prompt")
    p.add_argument("--json", action="store_true", help="diagnosis as JSON")
    p = sp.add_parser("nsx-corfu", help="check an NSX Manager's newest Corfu log segments (read-only without --fix)")
    p.add_argument("vm")
    p.add_argument("--fix", action="store_true", help="back up /config/corfu and drop a torn LAST record")
    p.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)
    fn = {"init": wizard.run, "discover": cmd_discover, "plan": cmd_plan, "shutdown": cmd_shutdown, "start": cmd_start,
          "status": cmd_status, "health": cmd_health, "services": cmd_services, "passwords-export": cmd_passwords_export, "vks-resume": cmd_vks_resume, "nsx-corfu": cmd_corfu,
          "supervisor-fix": cmd_supervisor_fix}
    try:
        if args.cmd == "web":
            from . import web
            return web.serve(args)
        return fn[args.cmd](args) or 0
    except (Refused, OuterError, FileNotFoundError, discovery.DiscoveryError) as e:
        print(f"refused: {e}" if isinstance(e, Refused) else f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted: a shutdown resumes from power-record.json when run again", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
