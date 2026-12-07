"""One small web page: status, Shut down / Start (with the plan first), live log. Standard library only.

It listens on 127.0.0.1 by default. A run is started as its own process (`... shutdown --execute --yes`), so closing
the page or restarting the server does not stop it. POST requests need the header X-HSS: 1 and a JSON body, which a
form or a link on another site cannot send. The outer password must come from the environment or outer.password_file.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse

from . import config, supfix
from .job import Job, load_json

HERE = os.path.dirname(os.path.abspath(__file__))
ENTRY = os.path.join(os.path.dirname(HERE), "holodeck-startup-shutdown")
_cache = {"t": 0, "v": None}
_mx = threading.Lock()


def cli(cfgpath, *args):
    return [sys.executable, "-I", ENTRY] + (["--config", cfgpath] if cfgpath else []) + list(args)


def outer_states(cfgpath):
    with _mx:
        if time.time() - _cache["t"] < 20:
            return _cache["v"]
        r = subprocess.run(cli(cfgpath, "status", "--json"), capture_output=True, text=True, timeout=120,
                           cwd=os.path.dirname(HERE), stdin=subprocess.DEVNULL)
        try:
            v = json.loads(r.stdout)
        except ValueError:
            v = {"outer_error": (r.stderr or r.stdout)[-200:]}
        _cache.update(t=time.time(), v=v)
        return v


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "hss"

    def log_message(self, fmt, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        job = self.server.job
        if u.path == "/":
            with open(os.path.join(HERE, "web.html")) as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/api/status":
            j = job.get()
            st = outer_states(self.server.cfgpath) or {}
            return self.send(200, {"job": {**j, "running": bool(j.get("running")) and job.busy()},
                                   "supervisors": self.supervisors(),
                                   "fixes": {k: {"what": w, "repair": r} for k, (w, r) in supfix.FIXES.items()},
                                   "record": st.get("record"), "domains": st.get("domains"), "outer": st.get("outer"),
                                   "outer_error": st.get("outer_error"), "now": time.time()})
        if u.path == "/api/log":
            text, off = job.tail(int((q.get("offset") or ["-20000"])[0]))
            return self.send(200, {"text": text, "offset": off})
        self.send(404, {"error": "not found"})

    def supervisors(self):
        inv = load_json(os.path.join(self.server.job.dir, "inventory.json")) or {}
        return [d["name"] for d in inv.get("domains") or [] if (d.get("supervisor") or {}).get("present") is not False]

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/run":
            return self.send(404, {"error": "not found"})
        if self.headers.get("X-HSS") != "1" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send(403, {"error": "missing X-HSS header"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad JSON"})
        a = body.get("action")
        cp = self.server.cfgpath
        if a in ("plan-shutdown", "plan-start"):
            r = subprocess.run(cli(cp, a.split("-")[1]), capture_output=True, text=True, timeout=900,
                               cwd=os.path.dirname(HERE), stdin=subprocess.DEVNULL)
            return self.send(200, {"text": (r.stdout + r.stderr)[-60000:]})
        if a in ("shutdown", "start"):
            if self.server.job.busy():
                return self.send(409, {"error": "a job is already running"})
            extra = ["--allow-force-off"] if a == "shutdown" and body.get("allow_force_off") else []
            log = open(os.path.join(self.server.job.dir, "web-run.out"), "a")
            subprocess.Popen(cli(cp, a, "--execute", "--yes", *extra), stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, cwd=os.path.dirname(HERE), start_new_session=True)
            _cache["t"] = 0
            return self.send(202, {"started": a})
        if a == "services":
            r = subprocess.run(cli(cp, "services", "--json"), capture_output=True, text=True, timeout=600,
                               cwd=os.path.dirname(HERE), stdin=subprocess.DEVNULL)
            try:
                return self.send(200, {"runtimes": json.loads(r.stdout)})
            except ValueError:
                return self.send(502, {"error": (r.stderr or r.stdout)[-400:] or "no answer"})
        if a in ("supervisor-diagnose", "supervisor-fix"):
            dom = body.get("domain")
            if dom not in self.supervisors():
                return self.send(400, {"error": "unknown domain or no Supervisor"})
            if self.server.job.busy():
                return self.send(409, {"error": "a job is already running"})
            if a == "supervisor-diagnose":
                r = subprocess.run(cli(cp, "supervisor-fix", dom, "--json"), capture_output=True, text=True, timeout=900,
                                   cwd=os.path.dirname(HERE), stdin=subprocess.DEVNULL)
                try:
                    return self.send(200, json.loads(r.stdout))
                except ValueError:
                    return self.send(502, {"error": (r.stderr or r.stdout)[-400:] or "no answer"})
            fixes = body.get("fixes")
            if not isinstance(fixes, list) or not fixes or any(f not in supfix.FIXES for f in fixes):
                return self.send(400, {"error": "choose at least one known fix"})
            extra = ["--allow-repairs"] if body.get("allow_repairs") else []
            log = open(os.path.join(self.server.job.dir, "web-run.out"), "a")
            subprocess.Popen(cli(cp, "supervisor-fix", dom, "--execute", "--yes", "--fix", ",".join(fixes), *extra),
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=os.path.dirname(HERE),
                             start_new_session=True)
            _cache["t"] = 0
            return self.send(202, {"started": a, "fixes": fixes})
        self.send(400, {"error": "unknown action"})


def serve(args):
    cfg = config.load(args.config)
    bind = args.bind or cfg["web"]["bind"]
    port = args.port or int(cfg["web"]["port"])
    srv = http.server.ThreadingHTTPServer((bind, port), Handler)
    srv.job, srv.cfgpath = Job(config.state_dir(cfg), echo=False), cfg["_path"]
    if not load_json(os.path.join(config.state_dir(cfg), "inventory.json")):
        print("warning: no inventory yet, run init first")
    print(f"holodeck-startup-shutdown web page on http://{bind}:{port}/ (Ctrl+C stops the page, not a running job)")
    if bind not in ("127.0.0.1", "localhost", "::1"):
        print("warning: listening beyond this machine; anyone who can reach the port can shut the lab down")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
