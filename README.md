# holodeck-startup-shutdown

Ordered, resumable shutdown and start of a **VCF 9 Holodeck** lab: the management domain, every workload domain,
the vSphere Supervisor and VKS clusters, the VCF services runtime and VCF Automation, NSX Managers and edges, vSAN,
and the Holodeck VMs (holorouter, nested ESXi hosts) on the outer ESXi host or vCenter.

> **Disclaimer.** This is an unofficial community tool. It is not affiliated with, endorsed by or supported by
> Broadcom or VMware. It is meant for Holodeck and other lab environments only, never for production. It powers
> virtual machines and hosts off and on; read the plan it prints before running it, and keep backups.

## What it does

- **Discovers** the lab with it running (`init`): the domains (management and workload) from SDDC Manager, where each
  Supervisor runs, the VKS clusters, the NSX Edges and VNAs, the VCF services runtime and VCF Automation, and the
  Holodeck VMs on the outer target. The result is saved as an inventory and checked again before each shutdown.
- **Is interactive.** Run it with no arguments at a terminal and it shows a menu (setup on the first run, then plan,
  shut down, start, cold start after a power cut, status, runtime services, Supervisor check). Every action shows
  its plan first and asks before it changes anything. Every menu entry is also a plain command, for scripts.
- **Shuts down** in Broadcom's documented VCF 9.1 order and with the documented method for each component: each
  workload domain completely, then the management domain, then the router. VKS nodes are cordoned and clusters
  paused, wcp is stopped, VCF Automation is powered off in the VCF Operations UI (the tool asks you to, then checks),
  the services runtime is shut down through its own API, VCF Operations is taken offline first. vSAN: the vSAN
  Shutdown Cluster wizard (through its API) for the management domain, which also shuts down the management vCenter,
  and for workload domains without vSphere Supervisor; `reboot_helper.py` for workload domains with one.
- **Starts** in the documented reverse order (hosts, vSAN Restart Cluster or `reboot_helper.py recover`, SDDC
  Manager, NSX, VCF Operations, runtime; the Supervisor control plane powered on from its host), replaying only what
  ran at shutdown, and checks the result: NSX STABLE, vCenter
  REST, Supervisor RUNNING / READY, VCF Operations ONLINE, vSAN quiet, the runtime recovered, clocks in step.
- **Resumes**: a shutdown that stopped part way continues from its record when run again.
- **Checks the VCF runtime services** (`services`, and as rows in `health`): every service of the VCF management
  services runtime and of VCF Automation, with its status and version, the runtime's own health checks and its
  nodes' conditions, read through the runtime API on port 5480. A service that is not Running, a failing critical
  check or a node that is not Ready or reports a problem (disk, memory or PID pressure, I/O error, XFS shutdown,
  kernel deadlock) counts as down. A failing noncritical check is a warning: it is shown, but it never blocks a
  shutdown or fails a start.

Each step and the Broadcom document or KB it follows is listed in [docs/steps.md](docs/steps.md). The problems behind
the less obvious steps are in [docs/lessons-learned.md](docs/lessons-learned.md).

## Safe by default

- `shutdown` and `start` only **print the plan** unless `--execute` is given.
- **No forced power-offs.** A VM whose clean shutdown does not finish stops the run with a message; running the
  shutdown again resumes it. `--allow-force-off` changes that. (vSphere Pods are the exception: they have no guest
  OS to shut down.) NSX appliances and edges without VMware Tools are shut down through the NSX API.
- **No destructive repairs** unless `--allow-repairs`: vpxd restart, spherelet restart, the Supervisor control plane
  restart. Without the flag the tool reports the problem and the command that fixes it.
- `nsx-corfu` only reads unless `--fix` (which backs up `/config/corfu` first).
- **No passwords are stored** by the tool outside the passwords file the setup writes (mode 600). They are read at run time from that file; the Holodeck default
  password is the fallback. The outer target's password comes from an environment variable or a file the user owns.
  Secrets are redacted from logs and errors.
- One job at a time (a lock file).

## Requirements

The tool runs on a Linux machine (developed and tested on an Ubuntu jump host), or on the holorouter itself: the
holorouter already has Python 3.11, OpenSSH and git, so nothing is installed there (see
[Running the tool on the holorouter](#running-the-tool-on-the-holorouter)).

| Need | Detail |
| --- | --- |
| Network | The machine reaches the Holodeck networks through the holorouter (`10.1.1.0/24` for site A) and the outer ESXi host or vCenter. The Holodeck console VM, a jump host with a route to the holorouter, or the holorouter itself will do. |
| Python | 3.11 or newer, standard library only: the tool talks to the vSphere and vSAN APIs itself, so it needs neither `govc` nor `pyVmomi`. Ubuntu 22.04 ships 3.10, which is too old; Ubuntu 24.04 and later are fine. |
| OpenSSH client | 8.4 or newer. The tool logs in to the appliances with their passwords through `SSH_ASKPASS`, so it needs no SSH keys and no `sshpass`. |
| `git` | To clone the repository. |
| Outer account | A user on the outer ESXi host or vCenter that can power the Holodeck VMs on and off and, on a vCenter, migrate them. |
| VCF passwords | SDDC Manager's `admin@local` password. The setup reads every other password from SDDC Manager and writes the passwords file itself: see [The passwords file](#the-passwords-file). A password changed outside SDDC Manager, such as a vCenter root password, goes in a second file with the same layout, listed first: `init --passwords extra.json --passwords export.json`. |

A vCenter 9.1 locks its root account after three failed logins, and the lock stays until it is cleared by hand.
Discovery tries one root password per vCenter, so the passwords file must be right before the first run.

## Installation

These steps are for Ubuntu 24.04 or later. On another distribution, install the same packages with its own package
manager.

**1. Install the packages.**

```sh
sudo apt update
sudo apt install -y git python3 openssh-client
python3 --version     # 3.11 or newer
ssh -V                # OpenSSH 8.4 or newer
```

**2. Clone the repository and run the offline tests.** The tests replay recorded API answers, so they need no lab.

```sh
git clone https://github.com/sorinplaton/holodeck-startup-shutdown.git
cd holodeck-startup-shutdown
./tools/check.sh      # ends with OK
```

**3. Run the setup** with the lab running. It asks for the outer ESXi host or vCenter and the holorouter, then for
SDDC Manager (FQDN, API user, default `admin@local`) and its password: it reads every other password from SDDC Manager's credential store and writes
them to `~/vcf-passwords.json` (mode 600). No passwords file to prepare.

```sh
python3 -I ./holodeck-startup-shutdown init
```

For a scripted setup, set `HSS_SDDC_PASSWORD` and add `--yes`; to use a file you already have, pass `--passwords FILE`.

To update the tool later, run `git pull` in the clone. To remove it, delete the clone and the config and state
directories listed under [Files](#files).

## The passwords file

The tool reads the passwords at run time from one or more JSON files and keeps no other copy. It reads two layouts:
the VCF passwords export (`components[].FQDN`, `credentials[].user` and `password`, which is also what
`passwords-export` writes) and SDDC Manager's `GET /v1/credentials` answer saved as is (`elements[]`). An account
missing from every file gets the Holodeck default password, `VMware123!VMware123!` (or `HSS_DEFAULT_PASSWORD`).

**In the setup (recommended).** `init` asks for the SDDC Manager FQDN (default `sddcmanager-a.site-a.vcf.lab`),
the API user (default `admin@local`) and its password (hidden prompt), then:

1. resolves the SDDC Manager FQDN through the lab DNS on the holorouter;
2. asks SDDC Manager for a token as that user (`POST /v1/tokens`);
3. reads the credential store (`GET /v1/credentials`, every page);
4. writes the accounts that have a password, and the login it used, to `~/vcf-passwords.json`
   (mode 600; `--passwords-out` changes the path).

Without prompts: `HSS_OUTER_PASSWORD='...' HSS_SDDC_PASSWORD='...' ./holodeck-startup-shutdown init --yes --outer-url ADDRESS`
(the outer address has no default on a first run).

**From the command line.** `passwords-export`, to refresh the file later (after a password rotation), asks for the SDDC Manager address (default from the config, else `sddcmanager-a.site-a.vcf.lab`), the API user (default `admin@local`) and its password, then reads
`/v1/credentials` (every page) and writes the file with mode 600. It never overwrites a file without `--force`.

```sh
python3 -I ./holodeck-startup-shutdown passwords-export     # asks for SDDC Manager, user and password

# scripted, no questions:
HSS_SDDC_PASSWORD='...' python3 -I ./holodeck-startup-shutdown passwords-export --yes --sddc sddcmanager-a.site-a.vcf.lab --out ~/vcf-passwords.json
```

**With the API directly.** The same two calls with curl and jq, saved as is (the tool reads this layout):

```sh
SDDC=sddcmanager-a.site-a.vcf.lab
TOKEN=$(curl -sk -X POST "https://$SDDC/v1/tokens" -H 'Content-Type: application/json' \
  -d '{"username":"admin@local","password":"..."}' | jq -r .accessToken)
(umask 077; curl -sk "https://$SDDC/v1/credentials" -H "Authorization: Bearer $TOKEN" > ~/vcf-passwords.json)
jq -r '.elements[] | [.resource.resourceType, .resource.resourceName, .username] | @tsv' ~/vcf-passwords.json
```

The answer lists 60 accounts on a Holodeck site A with three domains (the page size is large enough for one page;
`passwords-export` also follows `pageMetadata.totalPages`). Service accounts (`svc-*`) come back without a password
and are ignored.

**In a browser.** The VCF Installer shows each generated password during the deployment, with a copy button and the
note that it cannot be seen again afterwards; copy them into a file in the export layout (see
`tests/fixtures/passwords_example.json`). After the deployment there is no documented page that shows them: in VCF
9.0 the VCF Operations Fleet Management passwords page lists the accounts without their values (Broadcom KB 410920),
which is why the API above is the way to rebuild the file. In a Holodeck lab every component uses the
password given in the Holodeck configuration, `VMware123!VMware123!` by default, which the tool already falls back to.

**What SDDC Manager does not hold.** Its credential store has the ESXi hosts, the vCenters (root and the SSO
administrator), the NSX Managers and the NSX Edges. It does not hold SDDC Manager's own `root` and `vcf`, VCF
Operations `admin`, or `vmware-system-user` on the VCF runtime nodes. `passwords-export` adds the `admin@local` login
it used; the others fall back to the Holodeck default. If yours differ, or a password changed since the export (a
vCenter root password, for example), put those accounts in a second file with the same layout and list it first:
`init --passwords extra.json --passwords export.json`.

## The holorouter

By default a shutdown powers the holorouter off last and a start powers it on first. To leave it alone (never powered
off or on), set `leave_router = true` under `[behaviour]` in the config, answer yes in the setup, or pass
`--leave-router` to `shutdown` and `start`. A start then needs the router running already and refuses if it does not
answer DNS.

### Running the tool on the holorouter

The holorouter (Photon OS 5) has Python 3.11, OpenSSH 9.1 and git, and it reaches both the lab networks and
the outer ESXi host or vCenter, so the tool can run there without a jump host. On the holorouter the tool always
leaves the router alone: it finds its own address among the machine's, and it cannot power off the machine it runs
on. As root on the holorouter:

```sh
git clone https://github.com/sorinplaton/holodeck-startup-shutdown.git
cd holodeck-startup-shutdown && ./tools/check.sh
python3 -I ./holodeck-startup-shutdown      # the menu; the first run starts the setup (asks for admin@local)
```

The web page listens on 127.0.0.1; reach it from another machine through SSH: `ssh -L 8765:127.0.0.1:8765
root@<holorouter>`, then open `http://127.0.0.1:8765/`. A shutdown or start started from the web page runs as its
own process and keeps going if the SSH session drops; one started at the SSH prompt stops with the session, so for
those use `nohup python3 -I ./holodeck-startup-shutdown shutdown --execute --yes > run.out 2>&1 &`. `status`, the log
and the web page show where a run is.

## Quick start

Step by step from the downloaded ZIP (setup, passwords, dry run, shutdown, start): [docs/quick-start.md](docs/quick-start.md).

From the clone:

```sh
python3 -I ./holodeck-startup-shutdown        # the menu; the first run starts the setup
```

The setup asks where the Holodeck VMs run (an ESXi host or a vCenter), its address, user and password (asked, never
stored), the holorouter and SDDC Manager's `admin@local` password (it fetches the other passwords), then discovers the lab (read-only). The same steps as commands:

```sh
export HSS_OUTER_PASSWORD='...'          # password of the outer ESXi host or vCenter (not saved)
python3 -I ./holodeck-startup-shutdown init       # setup: outer target, passwords from SDDC Manager, discovery, dry run
python3 -I ./holodeck-startup-shutdown plan       # what a shutdown and a start would do (read-only)
python3 -I ./holodeck-startup-shutdown shutdown --execute
python3 -I ./holodeck-startup-shutdown start --execute
python3 -I ./holodeck-startup-shutdown status
python3 -I ./holodeck-startup-shutdown web        # http://127.0.0.1:8765/
```

The wizard prints what it found, for example:

```
Management domain   mgmt-a        4 hosts   Supervisor: yes (RUNNING/READY), 1 VKS cluster(s)
Workload domain     wld01-a       3 hosts   Supervisor: yes (RUNNING/READY), 2 VKS cluster(s)
Workload domain     wld03-a       3 hosts   Supervisor: no
VCF management services vsp-01a  6 nodes   shut down through its runtime API
VCF Automation      auto-platform-a  4 nodes   shut down through its runtime API, not started by default
Not managed         nsx-gm-01a   NSX Federation Global Manager: stopped and started as a plain VM
```

## Commands

| Command | What it does |
|---|---|
| *(no arguments)* or `menu` | Interactive menu: setup on the first run, then every action below with its plan and a confirmation. |
| `init` | Setup wizard; every answer can also be given as an option (`init --help`). Writes the config and the inventory. |
| `discover` | Discovery again (read-only), saves the inventory, prints what changed. |
| `plan` | The shutdown plan and the start plan. Read-only. |
| `shutdown [--execute] [--allow-force-off] [--allow-repairs] [--no-backups] [--leave-router]` | Ordered shutdown, or its plan. |
| `start [--execute] [--allow-repairs] [--with-automation] [--leave-router]` | Ordered start from the shutdown record, or its plan. |
| `start --cold [--execute]` | No shutdown record (a power cut): the full ordered start from the last start's record (`power-record.last.json`), leaving running what HA already restarted; without that record, router, then the nested hosts, out of maintenance mode. |
| `status [--json]` | Job, shutdown record, power state of the Holodeck VMs. |
| `health [--json] [--no-vks]` | Asks every appliance, both VCF runtimes, every runtime service and every VKS cluster to answer. Read-only. `--no-vks` skips the VKS clusters (they need the vCenter root shell). |
| `passwords-export [--sddc HOST] [--user U] [--out FILE] [--force] [--yes]` | Writes the passwords file from SDDC Manager's credential store (`/v1/credentials`), mode 600. See [The passwords file](#the-passwords-file). |
| `services [runtime] [--json] [--all-checks]` | Every service of the VCF runtimes: status and version, the runtime's own health checks (the failing ones, or all with `--all-checks`) and the nodes. Read-only. Exit 1 when a runtime that is on is down; a noncritical failure is a warning. |
| `web` | One page: status, plan, Shut down / Start, runtime services, Supervisor fix, live log. Listens on 127.0.0.1 by default. |
| `supervisor-fix <domain> [--execute] [--fix ID[,ID]] [--allow-repairs]` | Diagnose a Supervisor that did not come back (read-only), then apply the suggested or chosen fixes. `--list-fixes` lists them. See below. |
| `vks-resume <domain>` | Unpause and uncordon what a shutdown left paused or cordoned. |
| `nsx-corfu <vm> [--fix]` | Check an NSX Manager's newest Corfu log segments for a torn last record. |

## Supervisor fix

`supervisor-fix <domain>` checks, in order, every fault seen on a Holodeck lab after a start. It prints each finding
with the fix that addresses it, then the list of suggested fixes. Nothing changes without `--execute`.

| Fix | Check that calls for it | What `--execute` does |
|---|---|---|
| | vCenter API, NSX Manager STABLE, edges / VNAs on | None: prerequisites. The command stops and says what to start first. |
| `tasks` | Maintenance-mode tasks hanging on the hosts | Cancel them; vpxd restart if they cannot be cancelled (`--allow-repairs`) |
| `ha` | HA agents on every host | HA off/on, then Reconfigure for vSphere HA per host |
| `ports` | Powered-off VMs on NSX segments | `vim-cmd vmsvc/reload` on their host, so they get their NSX port before power-on |
| `wcp` | wcp service running | Start wcp |
| `cp` | Control plane VM powered on | Wait for EAM; if it stays off: wcp stop, HA off/on, wcp start (never a power-on by hand) |
| `cp-nics` | Control plane NSX adapter disconnected | wcp stop, guest shutdown, reload, wcp start (`--allow-repairs`) |
| | Control plane key: the VM waits for its key because the Supervisor version is not in the vCenter's catalog (vCenter upgraded without the Supervisor) | None: no restart fixes it. Upgrade the Supervisor right after every vCenter upgrade; once it is stuck, it has to be rebuilt. See [docs/lessons-learned.md](docs/lessons-learned.md). |
| `status` | Config RUNNING / kubernetes READY | Wait for it; spherelet restart on the hosts when nodes stopped posting status (`--allow-repairs`) |
| `vks-nics` | VKS node NSX adapter disconnected | Reload on the host, then connect the adapter |
| `vks` | VKS clusters left paused or cordoned by a shutdown | Unpause and uncordon what the shutdown changed |

By default `--execute` applies the suggested fixes; a fix that changes the Supervisor (`tasks`, `ha`, `wcp`, `cp`,
`cp-nics`) brings `cp` and `status` with it, so the run waits for the result. `--fix` applies only the fixes named,
always in the order of the table, whatever the diagnosis says:

```sh
holodeck-startup-shutdown supervisor-fix mgmt-a                                   # diagnosis and suggested fixes
holodeck-startup-shutdown supervisor-fix mgmt-a --execute                         # apply the suggested fixes
holodeck-startup-shutdown supervisor-fix mgmt-a --execute --fix ports,vks-nics    # only these two
holodeck-startup-shutdown supervisor-fix mgmt-a --execute --fix all --allow-repairs
```

The web page has the same thing: pick the domain, Diagnose, and the suggested fixes come ticked; untick or tick
others, optionally allow repairs, then Apply. Each run is a job (one at a time, in the log) and is refused while a
shutdown or start runs. After the fixes the diagnosis runs again; a check still failing is reported as a job error.

## Files

- Config: `~/.config/holodeck-startup-shutdown/config.toml` (no passwords; see `hss/config.py` for every setting).
- State: `~/.local/state/holodeck-startup-shutdown/`: `inventory.json`, `power-record.json` (what ran and how far
  the shutdown got), `vks.json`, `vsan-repair.json`, `job.json`, `hss.log` (local time with the time zone).

## Outer target

The Holodeck VMs run either on a **single ESXi host** or on a **vCenter**. Both are supported. On a vCenter the tool
also records which physical host each nested ESXi host ran on and moves it back after a start if DRS placed it
elsewhere (`outer.keep_placement`), keeping its vApp or resource pool.

## Not in this version

NSX Federation (a Global Manager is stopped and started as a plain VM, without Federation checks), stretched
clusters, domains with more than one cluster, and anything outside the VCF stack (physical servers, fans, power).

## Development

```sh
./tools/check.sh      # stdlib lint + offline tests that replay recorded API answers; no lab needed
```

## License

MIT, see [LICENSE](LICENSE).
