# Changelog

## Unreleased

- `passwords-export` asks for the SDDC Manager address (default from `--sddc` or the config, else
  `sddcmanager-a.site-a.vcf.lab`), the API user (default `admin@local`) and the password. New `--yes`: no questions,
  the defaults and `HSS_SDDC_PASSWORD`, as without a terminal. At a terminal `HSS_SDDC_PASSWORD` is used only with `--yes`.
- The setup also asks for the SDDC Manager API user instead of always using `admin@local`.

## 0.4.0 (2026-12-07)

- Python standard library only: `govc` and `pyVmomi` are no longer needed. A small vSphere and vSAN API client
  (`hss/vim.py`, urllib and ElementTree) does what they did: inventory, VM power and vMotion, host maintenance mode,
  HA, metrics, the vSAN Shutdown and Restart Cluster calls, the vSAN object repair timer, and the stuck-task checks.
  Its requests match the ones pyVmomi 9.0 sends (`tests/test_vim.py`).
- The vSAN object repair timer and the stuck host-task checks now always run (they were skipped without pyVmomi).
- The setup gets the passwords itself: it asks for SDDC Manager's `admin@local` password and writes
  `~/vcf-passwords.json` (mode 600) from the credential store, so there is no passwords file to prepare. Scripted:
  `HSS_SDDC_PASSWORD` with `--yes`; `--passwords FILE` still uses a file.
- `supervisor-fix` and the start check whether the Supervisor control plane waits for its key. When the vCenter's
  log says the Supervisor version is not in its catalog (a vCenter upgraded without the Supervisor), they report the
  cause as blocking and the start skips the wait for a Supervisor that cannot come up.
- README: installation is `git`, `python3` and `openssh-client`; the holorouter needs nothing besides `git clone`.

## 0.3.0 (2026-12-07)

- New `passwords-export` command: writes the passwords file from SDDC Manager's credential store
  (`POST /v1/tokens`, `GET /v1/credentials`, every page), with mode 600, never overwriting without `--force`. It adds
  the `admin@local` login it used; service accounts without a password are left out.
- The passwords file can also be SDDC Manager's `/v1/credentials` answer saved as is (`elements[]`).
- Leave the holorouter alone: `behaviour.leave_router`, a setup question and `--leave-router` on `shutdown` and
  `start`. A shutdown then never powers the router off, and a start never powers it on and refuses if it does not
  answer DNS. The menu asks before a shutdown.
- Runs on the holorouter itself: the tool finds the router's address among the machine's and always leaves it alone.
- README: how to get the passwords file (command, API with curl and jq, browser), the holorouter option and how to
  install and run the tool on the holorouter.

## 0.2.0 (2026-12-07)

- New `services` command: the health of every service in the VCF runtimes (VCF management services and VCF
  Automation), read-only through the runtime API on port 5480. For each service: status, version and the runtime's
  own health checks; for the runtime: its nodes, with Ready and the problem conditions. `--json`, `--all-checks`, and
  an optional runtime name.
- `health` adds one row per runtime service (`service <runtime>/<service>`) and a nodes row when the runtime API
  answers. A failing noncritical check is a new state, `warn`: listed, but not counted as down, so it never blocks
  `shutdown --require-healthy` or fails a start.
- The final health check of a start waits up to 10 minutes for runtime services whose own checks still fail, then
  reports them as errors; warnings go to the job's warnings.
- Web page: a "VCF runtime services" card with a read-only Check services button. Menu: entry `s`.
- README: requirements table and step-by-step installation.

## 0.1.0 (2026-12-07)

First public version: ordered shutdown and start of a VCF 9.1 Holodeck lab, discovery, health check, web page,
Supervisor fix.
