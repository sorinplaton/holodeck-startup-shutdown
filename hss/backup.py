"""On-demand configuration backups right before a shutdown, to the targets the appliances already have:

  NSX Manager   POST /api/v1/cluster?action=backup_to_remote (the SFTP target set up by VCF); done when
                /api/v1/cluster/backups/history shows a cluster backup that started after the request
  SDDC Manager  POST /v1/backups/tasks {"elements":[{"resourceType":"SDDC_MANAGER"}]}; done when the task ends

A failure is a job error, never a reason to stop. A run where every backup succeeded is remembered; a second shutdown
within RECENT_H hours skips them. vCenter file-based backups are not taken (they need the SFTP password).
"""
import concurrent.futures as cf
import time

from . import health, nsx, util

RECENT_H = 12
LAST = "backup-last.json"


def recent(lab, hours=RECENT_H):
    d = lab.load(LAST, {}) or {}
    age = (time.time() - d.get("time", 0)) / 3600
    return round(age, 1) if age < hours else None


def nsx_backup(lab, dom, n, deadline):
    cfg = nsx.api(lab, dom, n["ip"], "/api/v1/cluster/backups/config", node_fqdn=n["fqdn"])
    if not cfg.get("backup_enabled") or not (cfg.get("remote_file_server") or {}).get("server"):
        return "skipped: no remote backup target configured"
    t_req = time.time() * 1000
    try:   # the POST can block until the backup is written; a timeout is not a failure, the history tells
        nsx.api(lab, dom, n["ip"], "/api/v1/cluster?action=backup_to_remote", method="POST", timeout=600, node_fqdn=n["fqdn"])
    except Exception as e:
        if "timed out" not in str(e):
            raise
    while time.time() < deadline:
        time.sleep(15)
        try:
            h = nsx.api(lab, dom, n["ip"], "/api/v1/cluster/backups/history", node_fqdn=n["fqdn"])
        except Exception:
            continue
        new = [b for b in h.get("cluster_backup_statuses") or [] if (b.get("start_time") or 0) >= t_req - 60000]
        if new:
            b = new[-1]
            return "ok" if b.get("success") else f"failed: {b.get('error_message') or b.get('error_code') or 'unsuccessful'}"
    return "failed: no result before the deadline"


def sddc_backup(lab, deadline):
    sd = lab.inv["sddc"]
    tok = health.sddc_token(lab, sd)
    if not tok:
        return "failed: no SDDC Manager token"
    h = {"Authorization": "Bearer " + tok}
    if not util.http(f"https://{sd['ip']}/v1/system/backup-configuration", headers=h).get("isConfigured"):
        return "skipped: SDDC Manager has no backup location configured"
    t = util.http(f"https://{sd['ip']}/v1/backups/tasks", "POST", h, {"elements": [{"resourceType": "SDDC_MANAGER"}]}, timeout=120)
    while time.time() < deadline:
        time.sleep(15)
        s = util.http(f"https://{sd['ip']}/v1/tasks/{t['id']}", headers=h)
        st = (s.get("status") or "").upper().replace(" ", "_")
        if st not in ("IN_PROGRESS", "PENDING"):
            return "ok" if st == "SUCCESSFUL" else f"failed: task {s.get('status')}"
    return "failed: no result before the deadline"


def run(lab, minutes=20):
    deadline, jobs, res = time.time() + minutes * 60, {}, {}
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        for dom in lab.domains():
            for n in (lab.D(dom).get("nsx") or {}).get("nodes") or []:
                if not n.get("ip") or not util.tcp_up(n["ip"], 443):
                    continue
                st = nsx.cluster_status(lab, dom, n["ip"])
                if st == "STABLE":
                    jobs[f"NSX {n.get('vm') or n['fqdn']}"] = ex.submit(nsx_backup, lab, dom, n, deadline)
                else:
                    res[f"NSX {n.get('vm') or n['fqdn']}"] = f"skipped: cluster is {st}"
                break   # one node per NSX cluster backs up the whole cluster
        if (lab.inv.get("sddc") or {}).get("ip") and util.tcp_up(lab.inv["sddc"]["ip"], 443):
            jobs["SDDC Manager"] = ex.submit(sddc_backup, lab, deadline)
        for k, f in jobs.items():
            try:
                res[k] = f.result()
            except Exception as e:
                res[k] = f"failed: {str(e)[-150:]}"
    for k, v in res.items():
        lab.job.log(f"backup {k}: {v}")
        if v.startswith("failed"):
            lab.job.add_error(f"backup {k}", v)
    if res and all(v == "ok" for v in res.values()):
        lab.save(LAST, {"time": time.time(), "results": res})
    return res
