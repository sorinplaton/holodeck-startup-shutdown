"""The offline guard in tests/__init__.py really blocks the network."""
import unittest

from hss import util
from tests import NetworkInTests


class Guard(unittest.TestCase):
    def test_http_blocked(self):
        with self.assertRaises(NetworkInTests):
            util.http("https://10.1.1.5/v1/tokens", "POST", body={"username": "x", "password": "y"})

    def test_http_status_reports_instead_of_calling(self):
        s, b = util.http_status("https://10.1.1.5/v1/tokens", "POST", body={})
        self.assertIsNone(s)
        self.assertIn(b"offline test", b)

    def test_tcp_blocked(self):
        with self.assertRaises(NetworkInTests):
            util.tcp_up("10.1.1.5", 443)

    def test_ssh_blocked(self):
        with self.assertRaises(NetworkInTests):
            util.ssh("10.1.1.5", "root", "x", "true")


if __name__ == "__main__":
    unittest.main()
