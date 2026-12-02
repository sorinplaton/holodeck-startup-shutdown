"""The web page's POST endpoints: validation before anything is started."""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from hss import web
from hss.job import Job, save_json
from tests.helpers import inventory


class FakeHandler(web.Handler):
    def __init__(self, server, body, headers=None):
        self.server, self.path = server, "/api/run"
        raw = json.dumps(body).encode()
        self.headers = {"X-HSS": "1", "Content-Type": "application/json", "Content-Length": str(len(raw)), **(headers or {})}
        self.rfile, self.sent = io.BytesIO(raw), None

    def send(self, code, body, ctype="application/json"):
        self.sent = (code, body)


class Post(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        save_json(os.path.join(self.tmp.name, "inventory.json"), inventory())
        self.srv = mock.Mock(job=Job(self.tmp.name, echo=False), cfgpath=None)

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, body, **kw):
        h = FakeHandler(self.srv, body, **kw)
        h.do_POST()
        return h.sent

    def test_needs_header(self):
        self.assertEqual(self.post({"action": "start"}, headers={"X-HSS": ""})[0], 403)

    def test_fix_validation(self):
        with mock.patch("subprocess.Popen") as po:
            self.assertEqual(self.post({"action": "supervisor-fix", "domain": "nope", "fixes": ["ha"]})[0], 400)
            self.assertEqual(self.post({"action": "supervisor-fix", "domain": "mgmt-a", "fixes": ["rm -rf"]})[0], 400)
            self.assertEqual(self.post({"action": "supervisor-fix", "domain": "mgmt-a", "fixes": []})[0], 400)
            po.assert_not_called()

    def test_fix_starts_the_cli(self):
        with mock.patch("subprocess.Popen") as po:
            code, _ = self.post({"action": "supervisor-fix", "domain": "mgmt-a", "fixes": ["wcp", "cp"], "allow_repairs": True})
        self.assertEqual(code, 202)
        argv = po.call_args.args[0]
        self.assertEqual(argv[argv.index("supervisor-fix"):],
                         ["supervisor-fix", "mgmt-a", "--execute", "--yes", "--fix", "wcp,cp", "--allow-repairs"])


if __name__ == "__main__":
    unittest.main()
