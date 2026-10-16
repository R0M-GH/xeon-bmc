"""Tests for xeon_bmc.py. Standard library only:  python3 -m unittest -v"""

import http.client
import json
import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import xeon_bmc as xb  # noqa: E402


class PostCodeTests(unittest.TestCase):
    def test_stage_ranges(self):
        self.assertEqual(xb.post_stage("0x00"), "Off or handed off to the OS")
        self.assertEqual(xb.post_stage("B2"), "Memory training")
        self.assertEqual(xb.post_stage("0x92"), "Finding boot devices (BDS)")
        self.assertEqual(xb.post_stage("0xF5"), "BIOS recovery")

    def test_stage_rejects_garbage(self):
        self.assertIsNone(xb.post_stage(None))
        self.assertIsNone(xb.post_stage("zz"))

    def test_fmt_code_pads_and_prefixes(self):
        self.assertEqual(xb.fmt_code("b2"), "0xB2")
        self.assertEqual(xb.fmt_code("0x0"), "0x00")
        self.assertIsNone(xb.fmt_code(None))

    def test_snooping_field_names_vary(self):
        self.assertEqual(xb.norm_snooping({"PostCode": "B2"}), "B2")
        self.assertEqual(xb.norm_snooping({"Whatever": " 0x4F "}), "0x4F")
        self.assertIsNone(xb.norm_snooping({"PostCode": ""}))
        self.assertIsNone(xb.norm_snooping(None))


class MemoryTests(unittest.TestCase):
    def test_slot_name_formats(self):
        for loc in ("P1-DIMMA1", "P1_DIMMA1", "CPU1_DIMM_A1"):
            self.assertEqual(xb.slot_name({"DeviceLocator": loc}), ("P1", "A1"))
        self.assertEqual(xb.slot_name({"Name": "P2-DIMMD2"}), ("P2", "D2"))
        self.assertEqual(xb.slot_name({"Name": "nonsense"}), (None, None))

    def test_norm_memory_kinds_and_total(self):
        ok = {"Health": "OK", "State": "Enabled"}
        items = [
            {"DeviceLocator": "P1-DIMMA1", "CapacityMiB": 16384, "Status": ok},
            {"DeviceLocator": "P1-DIMMA2", "CapacityMiB": 131072, "Status": ok,
             "MemoryType": "IntelOptane"},
            {"DeviceLocator": "P2-DIMMA1", "CapacityMiB": 16384,
             "Status": {"Health": "Critical", "State": "Enabled"}},
            {"DeviceLocator": "P2-DIMMB1", "CapacityMiB": 0, "Status": {"State": "Absent"}},
        ]
        mem = xb.norm_memory(items)
        by_slot = {(s["cpu"], s["slot"]): s["kind"] for s in mem["slots"]}
        self.assertEqual(len(mem["slots"]), 16)
        self.assertEqual(by_slot[("P1", "A1")], "dram")
        self.assertEqual(by_slot[("P1", "A2")], "pmem")
        self.assertEqual(by_slot[("P2", "A1")], "fault")
        self.assertEqual(by_slot[("P2", "B1")], "empty")
        self.assertEqual(by_slot[("P2", "F1")], "empty")


class RedfishMembersTests(unittest.TestCase):
    def make_client(self, responses):
        rf = xb.Redfish("bmc.invalid", "u", "p")
        rf.try_get = mock.Mock(side_effect=lambda path: (responses.get(path), None))
        return rf

    def test_inline_members_are_not_refetched(self):
        rf = self.make_client({"/coll": {"Members": [
            {"@odata.id": "/coll/1", "Message": "a"},
            {"@odata.id": "/coll/2", "Message": "b"},
        ]}})
        items, err = rf.members("/coll")
        self.assertIsNone(err)
        self.assertEqual([i["Message"] for i in items], ["a", "b"])
        rf.try_get.assert_called_once_with("/coll")

    def test_link_with_only_odata_keys_is_fetched(self):
        rf = self.make_client({
            "/coll": {"Members": [{"@odata.id": "/coll/1", "@odata.type": "#LogEntry"}]},
            "/coll/1": {"Message": "fetched"},
        })
        items, _ = rf.members("/coll")
        self.assertEqual(items, [{"Message": "fetched"}])

    def test_limit_fetches_only_newest_links(self):
        responses = {"/coll": {"Members": [{"@odata.id": f"/coll/{i}"} for i in range(100)]}}
        responses.update({f"/coll/{i}": {"Id": str(i)} for i in range(100)})
        rf = self.make_client(responses)
        items, _ = rf.members("/coll", limit=3)
        self.assertEqual([i["Id"] for i in items], ["97", "98", "99"])
        self.assertEqual(rf.try_get.call_count, 4)  # collection + 3 entries

    def test_login_retry_is_rate_limited(self):
        rf = xb.Redfish("bmc.invalid", "u", "p")
        self.assertTrue(rf.login_due())
        rf.last_login = xb.time.time()
        self.assertFalse(rf.login_due())
        rf.token = "abc"
        rf.last_login = 0
        self.assertFalse(rf.login_due())


class LiveLoopTests(unittest.TestCase):
    def test_wrong_password_backs_off(self):
        rf = mock.Mock(token=None)
        rf.login_due.return_value = False
        rf.try_get.return_value = (None, "HTTP 401")
        rf.members.return_value = ([], "HTTP 401")
        state = xb.State("live", "bmc")
        stop = threading.Event()
        waits = []
        stop.wait = lambda t: (waits.append(t), stop.set())
        xb.live_loop(state, rf, 3, stop)
        self.assertEqual(waits[0], xb.LOGIN_RETRY_SECONDS)
        self.assertIn("rejected", state.snapshot()["bmc"]["error"])


class HostCheckTests(unittest.TestCase):
    allowed = frozenset(xb.LOCAL_HOSTS | {"rom-jetson.tail1d863d.ts.net"})

    def test_accepts_local_and_allowed(self):
        for h in ("127.0.0.1:8765", "localhost", "[::1]:8765", "LOCALHOST:8765",
                  "rom-jetson.tail1d863d.ts.net", "rom-jetson.tail1d863d.ts.net."):
            self.assertTrue(xb.host_allowed(h, self.allowed), h)

    def test_rejects_other_names(self):
        for h in (None, "", "evil.example", "evil.example:8765", "127.0.0.1.evil.example",
                  "127.0.0.1:evil", "[::1]evil", "[::1]:x", ":8765"):
            self.assertFalse(xb.host_allowed(h, self.allowed), h)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = xb.State("demo", "demo")
        handler = xb.make_handler(cls.state, frozenset(xb.LOCAL_HOSTS | {"dash.example"}))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host} if host else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def test_page_with_query_string(self):
        for path in ("/", "/?demo", "/index.html?x=1"):
            status, body = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b"<title>Xeon BMC</title>", body)

    def test_state_json(self):
        status, body = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mode"], "demo")

    def test_allowed_extra_host(self):
        self.assertEqual(self.get("/api/state", host="dash.example")[0], 200)

    def test_rebinding_host_is_rejected(self):
        self.assertEqual(self.get("/api/state", host="evil.example")[0], 403)

    def test_unknown_path_404(self):
        self.assertEqual(self.get("/nope")[0], 404)


class PasswordTests(unittest.TestCase):
    def test_credential_file_wins(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, xb.CREDENTIAL_NAME), "w", encoding="utf-8") as f:
                f.write("from-cred\n")
            env = {"CREDENTIALS_DIRECTORY": d, "BMC_PASSWORD": "from-env"}
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(xb.read_password("u", "h"), "from-cred")

    def test_password_file_option(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pw")
            with open(path, "w", encoding="utf-8") as f:
                f.write(" spaced pw \n")
            with mock.patch.dict(os.environ, {"BMC_PASSWORD": "from-env"}, clear=False):
                self.assertEqual(xb.read_password("u", "h", path), " spaced pw ")

    def test_empty_credential_falls_back_to_env(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, xb.CREDENTIAL_NAME), "w", encoding="utf-8").close()
            env = {"CREDENTIALS_DIRECTORY": d, "BMC_PASSWORD": "from-env"}
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(xb.read_password("u", "h"), "from-env")

    def test_env_used_without_credential(self):
        with mock.patch.dict(os.environ, {"BMC_PASSWORD": "from-env"}, clear=False):
            os.environ.pop("CREDENTIALS_DIRECTORY", None)
            self.assertEqual(xb.read_password("u", "h"), "from-env")

    def test_no_tty_no_password_exits(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CREDENTIALS_DIRECTORY", None)
            os.environ.pop("BMC_PASSWORD", None)
            with mock.patch.object(xb.sys.stdin, "isatty", return_value=False):
                with self.assertRaises(SystemExit):
                    xb.read_password("u", "h")


if __name__ == "__main__":
    unittest.main()
