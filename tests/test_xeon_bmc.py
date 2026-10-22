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
    allowed = frozenset(xb.LOCAL_HOSTS | {"rom-jetson.tail0000.ts.net"})

    def test_accepts_local_and_allowed(self):
        for h in ("127.0.0.1:8765", "localhost", "[::1]:8765", "LOCALHOST:8765",
                  "rom-jetson.tail0000.ts.net", "rom-jetson.tail0000.ts.net."):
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
            self.assertIn(b'id="board"', body)

    def test_static_allowlist(self):
        for path in ("/static/app.js", "/static/board.js", "/static/charts.js", "/static/demo.js", "/static/details.js",
                     "/static/perf.js", "/static/style.css"):
            self.assertEqual(self.get(path)[0], 200, path)
        for path in ("/static/../xeon_bmc.py", "/static/nope.js", "/xeon_bmc.py", "/host_info.json",
                     "/tools/make_icons.py"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_every_allowlisted_file_exists(self):
        import web
        for path in web.STATIC_FILES:
            self.assertEqual(self.get(path)[0], 200, path)

    def test_manifest_icons_are_served(self):
        status, body = self.get("/static/manifest.webmanifest")
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["start_url"], "/")
        for icon in manifest["icons"]:
            self.assertEqual(self.get("/static/" + icon["src"])[0], 200, icon["src"])
        page = self.get("/")[1]
        for href in (b"static/icon.svg", b"static/apple-touch-icon.png", b"static/manifest.webmanifest"):
            self.assertIn(href, page)

    def test_state_json(self):
        status, body = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mode"], "demo")

    def test_allowed_extra_host(self):
        self.assertEqual(self.get("/api/state", host="dash.example")[0], 200)

    def test_rebinding_host_is_rejected(self):
        self.assertEqual(self.get("/api/state", host="evil.example")[0], 403)

    def test_csp_allows_only_self_without_a_terminal(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        csp = conn.getresponse().getheader("Content-Security-Policy")
        conn.close()
        self.assertIn("connect-src 'self';", csp)
        self.assertIn("script-src 'self';", csp)


    def test_history_json(self):
        status, body = self.get("/api/history")
        self.assertEqual(status, 200)
        self.assertLessEqual({"t", "cpu1", "cpu2", "load1", "load2", "bucket_s"}, set(json.loads(body)))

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


class TerminalConfigTests(unittest.TestCase):
    def test_term_origin(self):
        import web
        self.assertEqual(web.term_origin("wss://Xeon.example.ts.net:8767/term"), "wss://xeon.example.ts.net:8767")
        self.assertEqual(web.term_origin("ws://127.0.0.1:8798/term"), "ws://127.0.0.1:8798")
        for bad in ("", "https://xeon.example/term", "wss://", "wss://u:p@xeon/term", "wss://xeon/term?x=1",
                    "wss://xeon/term; script-src *", "javascript:alert(1)", "ws://xeon.example.ts.net:8767/term"):
            with self.assertRaises(ValueError, msg=bad):
                web.term_origin(bad)

    def test_admin_origin_needs_tls_unless_local(self):
        import web
        self.assertEqual(web.admin_origin("https://xeon.example.ts.net:8768"), "https://xeon.example.ts.net:8768")
        self.assertEqual(web.admin_origin("http://127.0.0.1:8799"), "http://127.0.0.1:8799")
        for bad in ("http://xeon.example.ts.net:8768", "wss://xeon.example:8768", "https://xeon/x?y=1"):
            with self.assertRaises(ValueError, msg=bad):
                web.admin_origin(bad)

    def test_csp_adds_the_terminal_origin_to_connect_src_only(self):
        import web
        csp = web.content_security_policy(("wss://xeon.example.ts.net:8767",))
        self.assertIn("connect-src 'self' wss://xeon.example.ts.net:8767;", csp)
        self.assertIn("script-src 'self';", csp)

    def test_state_has_no_terminal_by_default(self):
        self.assertIsNone(xb.State("demo", "demo").snapshot()["term"])

if __name__ == "__main__":
    unittest.main()


class ControlEndpointTests(unittest.TestCase):
    """POST /api/control: disabled by default, same-origin only, rate limited."""

    def start(self, controller, users=frozenset({"rom@github"})):
        state = xb.State("demo", "demo")
        server = ThreadingHTTPServer(("127.0.0.1", 0), xb.make_handler(state, frozenset(xb.LOCAL_HOSTS), controller, users))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def post(self, port, body=b'{"action": "identify"}', origin="same", extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Content-Type": "application/json", "X-Xeon-BMC": "1", "Tailscale-User-Login": "rom@github"}
        if origin == "same":
            headers["Origin"] = f"http://127.0.0.1:{port}"
        elif origin:
            headers["Origin"] = origin
        headers.update(extra or {})
        conn.request("POST", "/api/control", body=body, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, data

    def test_disabled_by_default(self):
        status, data = self.post(self.start(None))
        self.assertEqual(status, 403)
        self.assertIn("disabled", data["message"])

    def test_runs_allowed_action_once_then_cools_down(self):
        ctl = mock.Mock(actions={"identify": "Blink"})
        ctl.run.return_value = (True, "done")
        port = self.start(ctl)
        self.assertEqual(self.post(port), (200, {"ok": True, "message": "done"}))
        status, data = self.post(port)
        self.assertEqual(status, 429)
        ctl.run.assert_called_once_with("identify")

    def test_rejects_cross_origin_missing_header_and_unknown_action(self):
        ctl = mock.Mock(actions={"identify": "Blink"})
        port = self.start(ctl)
        self.assertEqual(self.post(port, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post(port, origin=None)[0], 403)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/control", body=b'{"action":"identify"}',
                     headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        self.assertEqual(conn.getresponse().status, 403)  # no X-Xeon-BMC header
        conn.close()
        self.assertEqual(self.post(port, body=b'{"action": "rm -rf"}')[0], 400)
        self.assertEqual(self.post(port, body=b'{"action": ["identify"]}')[0], 400)
        self.assertEqual(self.post(port, extra={"Content-Length": "abc"})[0], 400)
        self.assertEqual(self.post(port, body=b"not json")[0], 400)
        ctl.run.assert_not_called()

    def test_requires_allowed_tailscale_login(self):
        ctl = mock.Mock(actions={"identify": "Blink"})
        port = self.start(ctl)
        self.assertEqual(self.post(port, extra={"Tailscale-User-Login": "intruder@github"})[0], 403)
        no_users = self.start(ctl, users=frozenset())
        self.assertEqual(self.post(no_users)[0], 403)
        ctl.run.assert_not_called()

    def test_security_headers_on_page(self):
        port = self.start(None)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        self.assertIn("script-src 'self'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        conn.close()

    def test_same_origin_helper(self):
        from web import same_origin
        self.assertTrue(same_origin("https://Rom-Jetson.ts.net:8443", "rom-jetson.ts.net:8443"))
        self.assertFalse(same_origin("https://rom-jetson.ts.net:8443", "rom-jetson.ts.net:9999"))
        self.assertFalse(same_origin("null", "localhost"))
        self.assertFalse(same_origin("file://x", "localhost"))


class StateAndAgentTests(unittest.TestCase):
    def test_set_replaces_instead_of_merging(self):
        s = xb.State("live", "h")
        s.set("host", {"a": 1, "b": 2})
        s.set("host", {"a": 3})
        self.assertEqual(s.snapshot()["host"], {"a": 3})

    def test_agent_shape_validation(self):
        import agent_client
        good = {"cpu": {"sockets": [], "per_cpu_pct": []}, "memory": {}, "disks": [], "filesystems": [], "net": [], "procs": []}
        self.assertTrue(agent_client.valid(good))
        self.assertFalse(agent_client.valid({**good, "cpu": {"sockets": "x"}}))
        self.assertFalse(agent_client.valid({"hostname": "xeon"}))
        self.assertFalse(agent_client.valid([1, 2]))

    def test_agent_loop_sets_host_or_error(self):
        import agent_client
        s = xb.State("live", "h")
        stop = threading.Event()
        stop.wait = lambda t: stop.set()
        good = {"cpu": {"sockets": [], "per_cpu_pct": []}, "memory": {}, "disks": [], "filesystems": [], "net": [], "procs": []}
        with mock.patch.object(agent_client, "fetch", return_value=good):
            agent_client.agent_loop(s, "https://x/api/host", 2, stop)
        self.assertEqual(s.snapshot()["host"], good)
        stop.clear()
        with mock.patch.object(agent_client, "fetch", side_effect=OSError("down")):
            agent_client.agent_loop(s, "https://x/api/host", 2, stop)
        snap = s.snapshot()
        self.assertIsNone(snap["host"])
        self.assertIn("down", snap["host_error"])


HOST = {"cpu": {"sockets": [{"id": 1, "pct": 80.0}, {"id": 0, "pct": 20.0}], "per_cpu_pct": []}}


class HistoryTests(unittest.TestCase):
    def push(self, s, at, c1, c2):
        with mock.patch("bmc_common.time.time", return_value=at):
            s.push_history(c1, c2, None)

    def test_short_history_records_socket_load_from_host(self):
        s = xb.State("live", "h")
        s.set("host", HOST)
        self.push(s, 1000, 50, 60)
        s.set("host", None)
        self.push(s, 1003, 51, 61)
        h = s.snapshot()["history"]
        self.assertEqual(h["load1"], [20.0, None])  # socket id 0 is CPU1
        self.assertEqual(h["load2"], [80.0, None])
        self.assertEqual(h["cpu2"], [60, 61])

    def test_hostile_socket_entries_are_ignored(self):
        s = xb.State("live", "h")
        s.set("host", {"cpu": {"sockets": ["x", {"id": 0, "pct": "lots"}]}})
        self.push(s, 1000, 50, 60)
        self.assertEqual(s.snapshot()["history"]["load1"], [None])

    def test_non_finite_loads_are_dropped(self):
        s = xb.State("live", "h")
        s.set("host", {"cpu": {"sockets": [{"id": 0, "pct": float("nan")}, {"id": 1, "pct": float("inf")}]}})
        self.push(s, 1000, 50, 60)
        h = s.snapshot()["history"]
        self.assertEqual((h["load1"], h["load2"]), ([None], [None]))

    def test_long_history_averages_each_minute(self):
        s = xb.State("live", "h")
        for i, c in enumerate((40, 50, 60)):
            self.push(s, 6000 + i * 3, c, None)  # minute 100
        self.push(s, 6060, 70, None)               # minute 101 closes minute 100
        h = s.long_history()
        self.assertEqual(h["bucket_s"], 60)
        self.assertEqual(h["t"], [6000])
        self.assertEqual(h["cpu1"], [50.0])
        self.assertEqual(h["cpu2"], [None])

    def test_long_history_marks_gaps(self):
        s = xb.State("live", "h")
        self.push(s, 6000, 40, 40)
        self.push(s, 6060, 41, 41)
        self.push(s, 6600, 42, 42)  # 9 minutes with no data (BMC unreachable)
        self.push(s, 6660, 43, 43)
        h = s.long_history()
        self.assertEqual(h["t"], [6000, 6060, 6120, 6600])
        self.assertEqual(h["cpu1"], [40.0, 41.0, None, 42.0])

    def test_long_history_keeps_one_day(self):
        s = xb.State("live", "h")
        for m in range(1500):
            self.push(s, m * 60, 40, 40)
        h = s.long_history()
        self.assertLessEqual(h["t"][-1] - h["t"][0], 86400)


FULL_HOST = {
    "cpu": {"total_pct": 55.5, "sockets": [{"id": 0, "pct": 50.0}, {"id": 1, "pct": 61.0}]},
    "memory": {"used_bytes": 1000, "total_bytes": 4000},
    "disks": [{"name": "nvme1n1", "read_bps": 10.0, "write_bps": 20.0, "busy_pct": 5.0},
              {"name": "../../etc", "read_bps": 1.0, "write_bps": 1.0, "busy_pct": 1.0}],
    "net": [{"iface": "eno2np1", "rx_bps": 300.0, "tx_bps": 400.0}, {"iface": 7, "rx_bps": 1, "tx_bps": 1}],
}


class HostSeriesTests(unittest.TestCase):
    def push(self, s, at):
        with mock.patch("bmc_common.time.time", return_value=at):
            s.push_history(40, 41, None)

    def test_host_series_flattens_the_snapshot(self):
        import bmc_common
        got = bmc_common.host_series(FULL_HOST)
        self.assertEqual(got["cpu"], 55.5)
        self.assertEqual(got["mem_used"], 1000.0)
        self.assertEqual(got["disk.nvme1n1.r"], 10.0)
        self.assertEqual(got["disk.nvme1n1.busy"], 5.0)
        self.assertEqual(got["net.eno2np1.tx"], 400.0)
        self.assertFalse([k for k in got if "etc" in k or "7" in k])  # odd names are dropped

    def test_new_series_are_backfilled_and_vanished_ones_pruned(self):
        s = xb.State("live", "h")
        self.push(s, 1000)                 # no host yet
        s.set("host", FULL_HOST)
        self.push(s, 1003)
        h = s.snapshot()["history"]
        self.assertEqual(h["disk.nvme1n1.w"], [None, 20.0])
        s.set("host", None)
        self.push(s, 2000)                 # 10+ min later: the old samples age out
        h = s.snapshot()["history"]
        self.assertNotIn("disk.nvme1n1.w", h)
        self.assertEqual(h["cpu1"], [40])  # core series always stay

    def test_huge_integers_from_the_agent_are_ignored(self):
        import bmc_common
        self.assertIsNone(bmc_common._num(10 ** 400))
        s = xb.State("live", "h")
        s.set("host", {"cpu": {"total_pct": 10 ** 400, "sockets": [{"id": 0, "pct": 10 ** 400}]}})
        self.push(s, 1000)  # must not raise
        self.assertEqual(s.snapshot()["history"]["load1"], [None])

    def test_container_interfaces_are_not_recorded(self):
        import bmc_common
        got = bmc_common.host_series({"net": [{"iface": "veth1a2b", "rx_bps": 1, "tx_bps": 1},
                                              {"iface": "docker0", "rx_bps": 1, "tx_bps": 1}]})
        self.assertFalse([k for k in got if k.startswith("net.")])

    def test_series_count_is_capped(self):
        import bmc_common
        t = bmc_common.SeriesTable(("cpu1",))
        for i in range(bmc_common.MAX_SERIES + 50):
            t.append(i, {f"disk.d{i}.r": 1.0})
        self.assertEqual(len(t.cols) - 2, bmc_common.MAX_SERIES)  # minus "t" and the core column

    def test_long_history_has_host_series(self):
        s = xb.State("live", "h")
        s.set("host", FULL_HOST)
        self.push(s, 6000)
        self.push(s, 6060)
        self.assertEqual(s.long_history()["net.eno2np1.rx"], [300.0])


class UnlockAndPushRouteTests(unittest.TestCase):
    """Destructive BMC actions need a one-use pass from the xeon; alerts' routes."""

    def start(self, verdict=None, pusher=None, host_down_for=None, power="On"):
        import time as _time
        state = xb.State("demo", "demo")
        state.update(system={"power": power})
        if host_down_for is not None:
            state.update(host_down_since=_time.time() - host_down_for)
        self.ctl = mock.Mock(actions={"identify": "Blink", "reset": "Hard reset", "power_off": "Force off"},
                             destructive=frozenset({"reset", "power_off"}), rescue=frozenset({"reset"}))
        self.ctl.run.return_value = (True, "done")
        self.checked = []

        def check(grant, action):
            self.checked.append((grant, action))
            return verdict
        server = ThreadingHTTPServer(("127.0.0.1", 0), xb.make_handler(
            state, frozenset(xb.LOCAL_HOSTS), self.ctl, frozenset({"rom@github"}), pusher=pusher,
            unlock_check=check if verdict else None))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def post(self, path, obj, **extra):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json", "X-Xeon-BMC": "1", "Tailscale-User-Login": "rom@github",
                   "Origin": f"http://127.0.0.1:{self.port}", **extra}
        conn.request("POST", path, body=json.dumps(obj).encode(), headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, data

    def test_locked_without_a_pass(self):
        self.start("locked")
        status, data = self.post("/api/control", {"action": "reset"})
        self.assertEqual((status, data.get("locked")), (401, True))
        self.ctl.run.assert_not_called()
        self.assertEqual(self.post("/api/control", {"action": "identify"})[0], 200, "harmless ones need no password")
        self.assertEqual(self.checked, [(None, "reset")])

    def test_runs_with_a_good_pass(self):
        self.start("ok")
        status, _ = self.post("/api/control", {"action": "reset"}, **{"X-Xeon-Grant": "g"})
        self.assertEqual(status, 200)
        self.assertEqual(self.checked, [("g", "reset")])
        self.ctl.run.assert_called_once_with("reset")

    def test_admin_slow_but_os_up_still_needs_the_password(self):
        self.start("unreachable")  # e.g. someone flooding the admin API; the host agent answers
        self.assertEqual(self.post("/api/control", {"action": "reset"})[0], 503)
        self.ctl.run.assert_not_called()

    def test_os_down_for_a_minute_lets_a_rescue_through(self):
        self.start("unreachable", host_down_for=120)
        status, data = self.post("/api/control", {"action": "reset"})
        self.assertEqual(status, 200)
        self.assertIn("isn't answering", data["message"])

    def test_os_down_never_skips_the_password_for_power_off(self):
        self.start("unreachable", host_down_for=120)
        self.assertEqual(self.post("/api/control", {"action": "power_off"})[0], 503)
        self.ctl.run.assert_not_called()

    def test_os_down_needs_power_on_and_a_full_minute(self):
        self.start("unreachable", host_down_for=20)
        self.assertEqual(self.post("/api/control", {"action": "reset"})[0], 503)
        self.start("unreachable", host_down_for=120, power="Off")
        self.assertEqual(self.post("/api/control", {"action": "reset"})[0], 503)
        self.ctl.run.assert_not_called()

    def test_check_errors_and_odd_answers_never_run(self):
        for verdict in ("error", "maybe"):
            self.start(verdict, host_down_for=120)
            self.assertNotEqual(self.post("/api/control", {"action": "reset"})[0], 200, verdict)
        self.ctl.run.assert_not_called()

    def test_push_routes(self):
        pusher = mock.Mock()
        pusher.devices.add.return_value = (True, "Alerts are on for this device")
        pusher.send_now.return_value = (1, 0)
        self.start(pusher=pusher)
        sub = {"endpoint": "https://web.push.apple.com/x", "keys": {}}
        self.assertEqual(self.post("/api/push/subscribe", {"subscription": sub, "label": "phone"})[0], 200)
        pusher.devices.add.assert_called_once_with(sub, "phone")
        self.assertEqual(self.post("/api/push/test", {})[1]["message"], "Sent to 1 device")
        self.assertEqual(self.post("/api/push/test", {})[0], 429, "tests are rate limited")
        self.assertEqual(self.post("/api/push/subscribe", {"subscription": sub},
                                   **{"Tailscale-User-Login": "x@y"})[0], 403)
        self.assertEqual(self.post("/api/push/subscribe", {"subscription": sub}, Origin="https://evil.example")[0], 403)

    def test_push_off_without_a_pusher(self):
        self.start()
        self.assertEqual(self.post("/api/push/subscribe", {"subscription": {}})[0], 409)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/push")
        self.assertEqual(json.loads(conn.getresponse().read())["enabled"], False)
        conn.close()


class AgentDownTests(unittest.TestCase):
    def test_down_since_only_after_it_was_seen_up(self):
        import agent_client
        state = xb.State("live", "h")
        answers = [OSError("never up"), OSError("still never")]
        stop = threading.Event()

        def fake_fetch(url, ctx, timeout=5):
            if not answers:
                stop.set()
                raise OSError("x")
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        with mock.patch.object(agent_client, "fetch", fake_fetch):
            agent_client.agent_loop(state, "https://x", 0, stop)
        self.assertIsNone(state.snapshot()["host_down_since"], "a wrong address is no evidence")
        good = {"cpu": {"sockets": [], "per_cpu_pct": []}, "memory": {}, "disks": [], "filesystems": [],
                "net": [], "procs": []}
        answers.extend([good, OSError("went down")])
        stop.clear()
        with mock.patch.object(agent_client, "fetch", fake_fetch):
            agent_client.agent_loop(state, "https://x", 0, stop)
        self.assertIsNotNone(state.snapshot()["host_down_since"])


class ArgsTests(unittest.TestCase):
    def test_controls_with_admin_need_the_public_url(self):
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                         "xeon_bmc.py"), "--demo", "--enable-controls",
                            "--admin-url", "http://127.0.0.1:1", "--port", "0"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--public-url", r.stderr)
