# Changelog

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
