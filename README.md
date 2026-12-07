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
- **No passwords are stored.** They are read at run time from the VCF passwords JSON export; the Holodeck default
  password is the fallback. The outer target's password comes from an environment variable or a file the user owns.
  Secrets are redacted from logs and errors.
- One job at a time (a lock file).

## Requirements

The tool runs on a Linux machine (developed and tested on an Ubuntu jump host).

| Need | Detail |
| --- | --- |
| Network | The machine reaches the Holodeck networks through the holorouter (`10.1.1.0/24` for site A) and the outer ESXi host or vCenter. Either the Holodeck console VM or a jump host with a route to the holorouter will do. |
| Python | 3.11 or newer, standard library only. Ubuntu 22.04 ships 3.10, which is too old; Ubuntu 24.04 and later are fine. |
| OpenSSH client | 8.4 or newer. The tool logs in to the appliances with their passwords through `SSH_ASKPASS`, so it needs no SSH keys and no `sshpass`. |
| `govc` | The [govmomi](https://github.com/vmware/govmomi/releases) CLI, on the `PATH` or in `~/.local/bin`. The tool talks to the outer ESXi host or vCenter through it. |
| `pyVmomi` | Optional. Without it, the vSAN object repair timer and the stuck-task checks are skipped. |
| `git` | To clone the repository. |
| Outer account | A user on the outer ESXi host or vCenter that can power the Holodeck VMs on and off and, on a vCenter, migrate them. |
| VCF passwords | The JSON export of the VCF passwords (`components[].FQDN`, `credentials[].user` and `password`). A password changed since the export, such as a vCenter root password, goes in a second file with the same layout, listed first: `init --passwords extra.json --passwords export.json`. |

A vCenter 9.1 locks its root account after three failed logins, and the lock stays until it is cleared by hand.
Discovery tries one root password per vCenter, so the passwords file must be right before the first run.

## Installation

These steps are for Ubuntu 24.04 or later. On another distribution, install the same packages with its own package
manager.

**1. Install the packages.** `python3-pyvmomi` is the optional one.

```sh
sudo apt update
sudo apt install -y git python3 openssh-client python3-pyvmomi
python3 --version     # 3.11 or newer
ssh -V                # OpenSSH 8.4 or newer
```

The tool starts Python with `-I`, which ignores packages installed with `pip install --user`. Install `pyVmomi` with
apt, as above, so the tool finds it.

**2. Install `govc`** in `~/.local/bin`:

```sh
mkdir -p ~/.local/bin
curl -L "https://github.com/vmware/govmomi/releases/latest/download/govc_$(uname -s)_$(uname -m).tar.gz" \
  | tar -C ~/.local/bin -xzf - govc
~/.local/bin/govc version
```

**3. Clone the repository and run the offline tests.** The tests replay recorded API answers, so they need no lab.

```sh
git clone https://github.com/sorinplaton/holodeck-startup-shutdown.git
cd holodeck-startup-shutdown
./tools/check.sh      # ends with OK
```

**4. Copy the VCF passwords export to the machine** and make it readable by your user only:

```sh
chmod 600 ~/vcf-passwords.json
```

To update the tool later, run `git pull` in the clone. To remove it, delete the clone and the config and state
directories listed under [Files](#files).

## Quick start

From the clone:

```sh
python3 -I ./holodeck-startup-shutdown        # the menu; the first run starts the setup
```

The setup asks where the Holodeck VMs run (an ESXi host or a vCenter), its address, user and password (asked, never
stored), and the VCF passwords JSON export, then discovers the lab (read-only). The same steps as commands:

```sh
export HSS_OUTER_PASSWORD='...'          # password of the outer ESXi host or vCenter (not saved)
python3 -I ./holodeck-startup-shutdown init       # setup: outer target, passwords file, discovery, dry run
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
| `shutdown [--execute] [--allow-force-off] [--allow-repairs] [--no-backups]` | Ordered shutdown, or its plan. |
| `start [--execute] [--allow-repairs] [--with-automation]` | Ordered start from the shutdown record, or its plan. |
| `start --cold [--execute]` | No shutdown record (a power cut): the full ordered start from the last start's record (`power-record.last.json`), leaving running what HA already restarted; without that record, router, then the nested hosts, out of maintenance mode. |
| `status [--json]` | Job, shutdown record, power state of the Holodeck VMs. |
| `health [--json] [--no-vks]` | Asks every appliance, both VCF runtimes, every runtime service and every VKS cluster to answer. Read-only. `--no-vks` skips the VKS clusters (they need the vCenter root shell). |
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
