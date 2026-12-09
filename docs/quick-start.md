# Quick start: shut down and start a Holodeck lab from the ZIP

Unzip, let the setup discover the lab and fetch its passwords, check the plan, then run it. Nothing touches the lab
until `--execute` is given.

- **Needs:** Python 3.11 or newer, OpenSSH 8.4 or newer. Nothing else.
- **Runs on:** the holorouter, the Holodeck console VM or a jump host that reaches the Holodeck networks
  (`10.1.1.0/24` for site A) and the outer ESXi host or vCenter.

| Step | | Changes the lab | Time (Holodeck site A, three domains) |
| --- | --- | --- | --- |
| 1 | [Unzip and test](#1-unzip-and-run-the-offline-tests) | no | 1 min |
| 2 | [Setup: discovery and passwords](#2-run-the-setup-discovery-and-passwords) | no | about 4 min |
| 3 | [Health and dry run](#3-check-health-and-preview-the-plan) | no | read-only |
| 4 | [Shut down](#4-shut-the-lab-down) | **yes** | 50 to 80 min |
| 5 | [Start](#5-start-it-again) | **yes** | about 2 h |

## 1. Unzip and run the offline tests

On GitHub choose **Code → Download ZIP** and copy the file to the machine that will run the tool. The tests replay
recorded API answers, so they need no lab.

```sh
unzip holodeck-startup-shutdown-main.zip
cd holodeck-startup-shutdown-main
python3 --version          # 3.11 or newer
ssh -V                     # OpenSSH 8.4 or newer
sh tools/check.sh          # ends with OK
```

Ubuntu 22.04 ships Python 3.10, which is too old; 24.04 and later are fine. The holorouter already has everything.

## 2. Run the setup: discovery and passwords

```sh
python3 -I ./holodeck-startup-shutdown init
```

With the lab running, the setup asks, in order:

1. where the Holodeck VMs run (an ESXi host or a vCenter), its address, user and password (never stored);
2. the holorouter, default `10.1.1.1`;
3. the SDDC Manager address, default `sddcmanager-a.site-a.vcf.lab`;
4. the SDDC Manager API user, default `admin@local`, and its password.

Press Enter to accept a default. The setup then reads every other password from SDDC Manager's credential store into
`~/vcf-passwords.json` (mode 600), discovers the domains, hosts and Supervisors (read-only), saves the inventory and
ends with a dry run of the shutdown.

**Refresh the passwords later**, after a password rotation. It asks the same three questions; `--force` overwrites the
old file:

```sh
python3 -I ./holodeck-startup-shutdown passwords-export --force
```

> **vCenter 9.1 locks root after three failed logins**, and the lock stays until it is cleared by hand. Discovery tries
> one root password per vCenter, so check the passwords before the first run.

SDDC Manager does not hold the SDDC Manager root and vcf accounts, VCF Operations `admin`, or `vmware-system-user` on
the runtime nodes. Those fall back to the Holodeck default. If yours differ, put them in a second file with the same
layout and list it first: `init --passwords extra.json --passwords ~/vcf-passwords.json`. See
[The passwords file](../README.md#the-passwords-file).

## 3. Check health and preview the plan

Every command after the setup logs in to the outer ESXi host or vCenter. It asks for that password at a terminal;
`export HSS_OUTER_PASSWORD='...'` saves typing it each time (it is never stored).

`shutdown` and `start` only print their plan unless `--execute` is given. Run them bare first and read the order.
`health` asks every appliance, VCF runtime and VKS cluster to answer; fix anything red before a real shutdown.

```sh
python3 -I ./holodeck-startup-shutdown health
python3 -I ./holodeck-startup-shutdown plan       # shutdown and start, both sides
python3 -I ./holodeck-startup-shutdown shutdown   # plan only
python3 -I ./holodeck-startup-shutdown start      # plan only
```

## 4. Shut the lab down

The tool takes NSX and SDDC Manager backups, cordons and pauses the VKS clusters, shuts each workload domain down,
then the management domain (vSAN Shutdown Cluster), in the documented VCF order. The holorouter goes last. It writes a
shutdown record that the start reads. It asks for confirmation (`--yes` skips it); nothing is forced off unless
`--allow-force-off` is given.

```sh
python3 -I ./holodeck-startup-shutdown shutdown --execute --require-healthy
```

> **Over SSH, run it with nohup.** A run started at the SSH prompt stops when the session drops. A background run has
> no terminal, so it needs the outer password in `HSS_OUTER_PASSWORD` and `--yes` for the confirmation. Follow it with
> `status` or `tail -f run.out`.

```sh
export HSS_OUTER_PASSWORD='...'          # outer ESXi or vCenter password
nohup python3 -I ./holodeck-startup-shutdown shutdown --execute --yes --require-healthy > run.out 2>&1 &
python3 -I ./holodeck-startup-shutdown status
```

## 5. Start it again

The start follows the shutdown record: holorouter, management hosts and vSAN Restart Cluster, SDDC Manager, NSX, VCF
Operations and the services runtime, the Supervisors, then each workload domain. It ends by unpausing VKS and a final
health check. After a power cut there is no shutdown record: add `--cold`.

```sh
python3 -I ./holodeck-startup-shutdown start --execute --allow-repairs
# after a power cut
python3 -I ./holodeck-startup-shutdown start --execute --allow-repairs --cold
```

## Flags worth knowing

| Flag | On | What it does |
| --- | --- | --- |
| `--execute` | shutdown, start | Really do it. Without it, only the plan is printed. |
| `--yes` | shutdown, start, passwords-export | No questions: confirmation skipped, defaults used, the SDDC Manager password read from `HSS_SDDC_PASSWORD`. |
| `--require-healthy` | shutdown | Refuse unless everything that is on answers. |
| `--allow-repairs` | shutdown, start | Allow vpxd and spherelet restarts and the Supervisor VM restart. |
| `--with-automation` | start | Also start VCF Automation (off by default). |
| `--cold` | start | No shutdown record, for example after a power cut. |
| `--allow-force-off` | shutdown | Force VMs off when a clean shutdown does not finish. |
| `--leave-router` | shutdown, start | Leave the holorouter alone (automatic when the tool runs on it). |

**Prefer a menu?** Run `python3 -I ./holodeck-startup-shutdown` with no arguments for the interactive menu, or `web`
for a small page at `http://127.0.0.1:8765/`. A ZIP has no git history: to update, download a new ZIP instead of
`git pull`.

Each step and its Broadcom source is in [steps.md](steps.md); every command is in the [README](../README.md#commands).
