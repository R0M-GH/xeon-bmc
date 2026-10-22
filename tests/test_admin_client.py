"""Tests for admin_client.py: the Jetson's reads from the xeon's admin API."""

import http.client
import io
import json
import os
import socket
import ssl
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from admin_client import AdminClient  # noqa: E402

ORIGIN = "https://rom-jetson.example.ts.net:8443"


class Answer(io.BytesIO):
    def __init__(self, obj):
        super().__init__(json.dumps(obj).encode())


def client(outcome):
    seen = []

    def opener(req, timeout):
        seen.append(req)
        if isinstance(outcome, BaseException):
            raise outcome
        return Answer(outcome)
    return AdminClient("https://xeon.example.ts.net:8768/", ORIGIN, opener=opener), seen


def http_error(code):
    return urllib.error.HTTPError("https://xeon/api/unlocked", code, "x", {}, None)


class CheckGrant(unittest.TestCase):
    def test_good_pass(self):
        c, seen = client({"valid": True})
        self.assertEqual(c.check_grant("g" * 43, "reset"), "ok")
        req = seen[0]
        self.assertEqual(req.full_url, "https://xeon.example.ts.net:8768/api/grant?action=reset")
        self.assertEqual(req.get_header("Origin"), ORIGIN)
        self.assertEqual(req.get_header("X-xeon-grant"), "g" * 43)
        self.assertEqual(req.get_header("X-xeon-admin"), "1")
        self.assertIsNone(req.get_header("X-xeon-unlock"), "the Jetson never sees the unlock token")

    def test_no_or_bad_pass_is_locked(self):
        c, seen = client({"valid": False})
        self.assertEqual(c.check_grant(None, "reset"), "locked")
        self.assertIsNone(seen[0].get_header("X-xeon-grant"))
        self.assertEqual(c.check_grant("x" * 500, "reset"), "locked")
        c, _ = client({"valid": "yes"})
        self.assertEqual(c.check_grant("g" * 43, "reset"), "locked", "only a real true counts")
        c, seen = client({"valid": True})
        c.check_grant("g" * 43, "reset&action=identify")
        self.assertTrue(seen[0].full_url.endswith("?action=reset%26action%3Didentify"))

    def test_xeon_down_is_unreachable(self):
        for err in (urllib.error.URLError(ConnectionRefusedError()), urllib.error.URLError(socket.timeout()),
                    TimeoutError(), http_error(502), http_error(504), ConnectionResetError()):
            self.assertEqual(client(err)[0].check_grant("g" * 43, "reset"), "unreachable", err)

    def test_misconfiguration_is_never_a_pass(self):
        for err in (http_error(403), http_error(400), http_error(500), http.client.BadStatusLine("x"),
                    urllib.error.URLError(ssl.SSLCertVerificationError("bad cert")), ValueError("not json")):
            self.assertEqual(client(err)[0].check_grant("g" * 43, "reset"), "error", err)
        self.assertEqual(client(["a list"])[0].check_grant("g" * 43, "reset"), "error")


class Overview(unittest.TestCase):
    def test_overview_or_none(self):
        self.assertEqual(client({"failed": []})[0].overview(), {"failed": []})
        self.assertIsNone(client(urllib.error.URLError("down"))[0].overview())
        self.assertIsNone(client(http_error(403))[0].overview())
        self.assertIsNone(client(http.client.IncompleteRead(b""))[0].overview())


if __name__ == "__main__":
    unittest.main()
