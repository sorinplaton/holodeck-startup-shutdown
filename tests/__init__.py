"""Offline tests. 2026-12-01: a start-flow test that did not stub the final health check sent real token requests to
the test inventory's addresses, which are Holodeck's standard ones and so a real lab's, with the example passwords,
and locked SDDC Manager's admin@local. Every way out of the process is now blocked for the whole test run: an
unstubbed network call fails the test at once instead of reaching a lab."""
import socket
import subprocess
import urllib.request


class NetworkInTests(RuntimeError):
    pass


def _blocked(*a, **k):
    raise NetworkInTests("network access in an offline test: stub this call")


urllib.request.urlopen = _blocked
socket.create_connection = _blocked
_real_popen = subprocess.Popen


class _GuardedPopen(_real_popen):
    def __init__(self, args, *a, **k):
        prog = (args[0] if isinstance(args, (list, tuple)) and args else str(args)).rsplit("/", 1)[-1]
        if prog in ("ssh", "govc", "curl", "scp"):
            raise NetworkInTests(f"{prog} in an offline test: stub this call")
        super().__init__(args, *a, **k)


subprocess.Popen = _GuardedPopen
# The tests describe a tool that runs beside the lab. On the holorouter itself 10.1.1.1 is a local address and the
# tool would leave the router alone, so the suite pins "not local"; test_router_passwords checks the real function.
from unittest import mock as _mock

from hss import util as _util

REAL_IS_LOCAL = _util.is_local
_mock.patch("hss.util.is_local", lambda ip: False).start()
