"""Tests for agent/xeon_term.py. Standard library only:  python3 -m unittest -v"""

import base64
import json
import os
import re
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_term as xt  # noqa: E402

ORIGIN = "https://rom-jetson.example.ts.net:8443"
USER = "rom@example.com"


class FakeHeaders(dict):
    def get(self, k, default=None):
        return super().get(k, default)


def reader(data):
    buf = bytearray(data)

    def read_exact(n):
        if len(buf) < n:
            raise ConnectionError("eof")
        out = bytes(buf[:n])
        del buf[:n]
        return out
    return read_exact


class Framing(unittest.TestCase):
    def test_accept_key_matches_rfc_example(self):
        self.assertEqual(xt.accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_client_key_must_be_16_bytes_of_base64(self):
        self.assertTrue(xt.valid_client_key(base64.b64encode(b"x" * 16).decode()))
        self.assertFalse(xt.valid_client_key(base64.b64encode(b"x" * 15).decode()))
        self.assertFalse(xt.valid_client_key("not base64!"))

    def test_masked_round_trip_all_length_forms(self):
        for n in (0, 5, 125, 126, 65535, 65536):
            payload = bytes(i % 251 for i in range(n))
            frame = xt.encode_frame(xt.OP_BIN, payload, mask_key=b"\x01\x02\x03\x04")
            fin, op, got = xt.read_frame(reader(frame), max_len=1 << 20)
            self.assertEqual((fin, op, got), (True, xt.OP_BIN, payload))

    def test_unmasked_client_frame_refused(self):
        with self.assertRaises(xt.ProtocolError):
            xt.read_frame(reader(xt.encode_frame(xt.OP_BIN, b"hi")))

    def test_oversized_frame_refused_before_reading_it(self):
        head = bytes([0x82, 0x80 | 127]) + struct.pack("!Q", 1 << 40)
        with self.assertRaises(xt.ProtocolError) as cm:
            xt.read_frame(reader(head))
        self.assertEqual(cm.exception.code, xt.CLOSE_TOO_BIG)

    def test_fragmented_control_frame_refused(self):
        frame = bytearray(xt.encode_frame(xt.OP_PING, b"", mask_key=b"abcd"))
        frame[0] &= 0x7F  # clear FIN
        with self.assertRaises(xt.ProtocolError):
            xt.read_frame(reader(bytes(frame)))


class StuckShell(unittest.TestCase):
    def test_write_gives_up_once_the_session_closes(self):
        r, w = os.pipe()  # stands in for a pty whose shell stopped reading
        os.set_blocking(w, False)
        try:
            while True:  # fill it up
                os.write(w, b"x" * 65536)
        except BlockingIOError:
            pass
        closed = threading.Event()
        threading.Timer(0.3, closed.set).start()
        start = time.monotonic()
        try:
            with self.assertRaises(ConnectionError):
                xt.write_all(w, b"more keystrokes", closed)
            self.assertLess(time.monotonic() - start, 3)
        finally:
            os.close(r)
            os.close(w)


class Access(unittest.TestCase):
    def setUp(self):
        self.cfg = xt.Config([], [ORIGIN], [USER])
        self.good = FakeHeaders({"Origin": ORIGIN, "Tailscale-User-Login": USER})

    def check(self, headers, uid=0, cfg=None):
        return xt.refusal(headers, uid, cfg or self.cfg)

    def test_allowed(self):
        self.assertIsNone(self.check(self.good))

    def test_peer_must_be_root(self):
        self.assertEqual(self.check(self.good, uid=1000), "not proxied by tailscaled")
        self.assertEqual(self.check(self.good, uid=None), "not proxied by tailscaled")  # TCP: unknown

    def test_origin_must_match_exactly(self):
        for origin in (None, "null", "https://evil.example", "https://rom-jetson.example.ts.net:8444",
                       "http://rom-jetson.example.ts.net:8443"):
            self.assertEqual(self.check(FakeHeaders({**self.good, "Origin": origin})), "origin not allowed")
        self.assertIsNone(self.check(FakeHeaders({**self.good, "Origin": ORIGIN.upper() + "/"})))

    def test_tailscale_login_required(self):
        self.assertIsNotNone(self.check(FakeHeaders({"Origin": ORIGIN})))
        self.assertIsNotNone(self.check(FakeHeaders({**self.good, "Tailscale-User-Login": "someone@else"})))

    def test_dev_skips_login_and_peer_checks_but_not_origin(self):
        dev = xt.Config([], [ORIGIN], [], dev=True)
        self.assertIsNone(self.check(FakeHeaders({"Origin": ORIGIN}), uid=None, cfg=dev))
        self.assertIsNotNone(self.check(FakeHeaders({"Origin": "https://evil.example"}), cfg=dev))

    def test_host_check(self):
        hosts = xt.Config(["Xeon.Example.ts.net."], [ORIGIN], [USER]).hosts
        self.assertTrue(xt.host_allowed("xeon.example.ts.net:8767", hosts))
        self.assertTrue(xt.host_allowed("127.0.0.1:8767", hosts))
        self.assertFalse(xt.host_allowed("evil.example:8767", hosts))
        self.assertFalse(xt.host_allowed(None, hosts))

    def test_dev_refused_under_systemd(self):
        os.environ["INVOCATION_ID"] = "abc"
        try:
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                xt.main(["--dev", "--port", "0", "--allow-origin", ORIGIN])
        finally:
            del os.environ["INVOCATION_ID"]

    def test_production_needs_a_unix_socket(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            xt.main(["--port", "8767", "--allow-origin", ORIGIN, "--allow-user", USER])


class Client:
    """Minimal masked WebSocket client for the end-to-end tests."""

    def __init__(self, port, origin=ORIGIN, login=None):
        if isinstance(port, str):  # Unix socket path
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(10)
            self.sock.connect(port)
            port = 8767
        else:
            self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        extra = f"Tailscale-User-Login: {login}\r\n" if login else ""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /term HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                           f"Origin: {origin}\r\n{extra}\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                break
            head += chunk
        self.status = int(head.split()[1]) if head else 0
        self.head = head.decode("latin-1")
        self.f = self.sock.makefile("rb")

    def read_exact(self, n):
        data = self.f.read(n)
        if len(data) != n:
            raise ConnectionError("eof")
        return data

    def send(self, op, payload):
        self.sock.sendall(xt.encode_frame(op, payload, mask_key=os.urandom(4)))

    def auth(self, password=None, token=None):
        """Send the first message; -> the server's JSON answer."""
        self.send(xt.OP_TEXT, json.dumps({"auth": {"token": token} if token else {"password": password}}).encode())
        _, op, payload = xt.read_frame(self.read_exact, require_mask=False)
        assert op == xt.OP_TEXT, op
        return json.loads(payload)

    def close_code(self):
        """Read to the close frame; -> its code."""
        while True:
            _, op, payload = xt.read_frame(self.read_exact, require_mask=False, max_len=1 << 20)
            if op == xt.OP_CLOSE:
                return struct.unpack("!H", payload[:2])[0]

    def read_until(self, needle, timeout=10):
        """Terminal bytes until needle (bytes or compiled regex) shows up, or a close frame."""
        found = needle.search if hasattr(needle, "search") else (lambda out: needle in out)
        out, end = b"", time.monotonic() + timeout
        while not found(out) and time.monotonic() < end:
            _, op, payload = xt.read_frame(self.read_exact, require_mask=False, max_len=1 << 20)
            if op == xt.OP_CLOSE:
                return out, payload
            out += payload if op == xt.OP_BIN else b""
        return out, None

    def close(self):
        self.f.close()  # the makefile() keeps the socket open otherwise
        self.sock.close()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.cfg = xt.Config([], [ORIGIN], [], dev=True, shell="/bin/sh")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), xt.make_handler(self.cfg, max_sessions=1))
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_shell_runs_commands_and_resizes(self):
        c = Client(self.port)
        try:
            self.assertEqual(c.status, 101, c.head)
            self.assertIn("Sec-WebSocket-Accept:", c.head)
            self.assertEqual(c.auth("dev")["auth"], "ok")
            c.send(xt.OP_TEXT, b'{"resize": [132, 40]}')
            c.send(xt.OP_BIN, b"stty size; echo marker-$((6*7))\n")
            out, _ = c.read_until(b"marker-42")
            self.assertIn(b"40 132", out)
            self.assertIn(b"marker-42", out)
            c.send(xt.OP_BIN, b"yes | head -n 2 >/dev/null; echo pipe-$?\n")  # SIGPIPE reset in the child
            out, _ = c.read_until(b"pipe-0")
            self.assertIn(b"pipe-0", out)
            c.send(xt.OP_BIN, b"exit\n")
            _, close = c.read_until(b"never printed")
            self.assertIsNotNone(close, "server should close when the shell exits")
            self.assertEqual(struct.unpack("!H", close[:2])[0], xt.CLOSE_NORMAL)
        finally:
            c.close()

    def test_wrong_origin_gets_403_and_no_shell(self):
        c = Client(self.port, origin="https://evil.example")
        try:
            self.assertEqual(c.status, 403)
        finally:
            c.close()

    def test_session_limit_and_shell_killed_on_disconnect(self):
        first = Client(self.port)
        first.auth("dev")
        first.send(xt.OP_BIN, b"printf 'p%sd\\n' $$\n")  # the echoed input has no digits
        out, _ = first.read_until(re.compile(rb"p(\d+)d"))
        pid = int(re.search(rb"p(\d+)d", out).group(1))
        second = Client(self.port)
        self.assertEqual(second.status, 503)
        second.close()
        first.close()  # browser goes away without a close frame
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("shell still running after the connection dropped")
        third = Client(self.port)  # the slot was freed
        self.assertEqual(third.status, 101)
        third.close()


class UnixSocket(unittest.TestCase):
    """The production setup: Unix socket, peer uid from the kernel."""

    def serve(self, peer_uids):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "term.sock")
        cfg = xt.Config([], [ORIGIN], [USER, "other@x"], shell="/bin/sh", peer_uids=peer_uids,
                        check_password=lambda p: p == "right")
        self.server = xt.unix_server(self.path, xt.make_handler(cfg))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_non_root_peer_refused_even_with_perfect_headers(self):
        self.serve(frozenset({0}))  # production: only root (tailscaled)
        self.assertNotEqual(os.getuid(), 0, "run the tests as a normal user")
        c = Client(self.path, login=USER)
        try:
            self.assertEqual(c.status, 403)
            self.assertIn("not proxied by tailscaled", c.sock.recv(200).decode() + c.head)
        finally:
            c.close()

    def test_trusted_peer_gets_a_shell(self):
        self.serve(frozenset({os.getuid()}))  # stand in for tailscaled
        c = Client(self.path, login=USER)
        try:
            self.assertEqual(c.status, 101, c.head)
            self.assertEqual(c.auth("right")["auth"], "ok")
            c.send(xt.OP_BIN, b"echo unix-$((40+2))\n")
            out, _ = c.read_until(b"unix-42")
            self.assertIn(b"unix-42", out)
        finally:
            c.close()

    def test_token_reopens_a_shell_for_the_same_login_only(self):
        self.serve(frozenset({os.getuid()}))
        c = Client(self.path, login=USER)
        token = c.auth("right")["token"]
        c.close()
        again = Client(self.path, login=USER)
        try:
            answer = again.auth(token=token)
            self.assertEqual(answer["auth"], "ok", answer)
            again.send(xt.OP_BIN, b"echo tok-$((40+2))\n")
            self.assertIn(b"tok-42", again.read_until(b"tok-42")[0])
        finally:
            again.close()
        other = Client(self.path, login="other@x")
        try:
            self.assertEqual(other.auth(token=token)["reason"], "expired")
            self.assertEqual(other.close_code(), xt.CLOSE_LOCKED)
        finally:
            other.close()

    def test_wrong_login_refused(self):
        self.serve(frozenset({os.getuid()}))
        c = Client(self.path, login="someone@else")
        try:
            self.assertEqual(c.status, 403)
        finally:
            c.close()

    def test_wrong_password_gets_no_shell(self):
        self.serve(frozenset({os.getuid()}))
        c = Client(self.path, login=USER)
        try:
            answer = c.auth("wrong")
            self.assertEqual((answer["auth"], answer["reason"]), ("denied", "password"))
            self.assertNotIn("token", answer)
            self.assertEqual(c.close_code(), xt.CLOSE_LOCKED)
        finally:
            c.close()

    def test_keystrokes_before_the_password_get_no_shell(self):
        self.serve(frozenset({os.getuid()}))
        c = Client(self.path, login=USER)
        try:
            c.send(xt.OP_BIN, b"echo sneaky\n")
            _, op, payload = xt.read_frame(c.read_exact, require_mask=False)
            self.assertEqual(json.loads(payload)["auth"], "denied")
            self.assertEqual(c.close_code(), xt.CLOSE_LOCKED)
        finally:
            c.close()

    def test_five_wrong_passwords_lock_even_the_right_one_out(self):
        self.serve(frozenset({os.getuid()}))
        for _ in range(5):
            c = Client(self.path, login=USER)
            self.assertEqual(c.auth("wrong")["reason"], "password")
            c.close()
        c = Client(self.path, login=USER)
        try:
            answer = c.auth("right")
            self.assertEqual(answer["reason"], "wait")
            self.assertGreater(answer["retry_after"], 0)
        finally:
            c.close()

    def test_an_empty_auth_is_not_counted_as_a_guess(self):
        self.serve(frozenset({os.getuid()}))
        for _ in range(6):
            c = Client(self.path, login=USER)
            c.send(xt.OP_TEXT, b'{"auth": {}}')
            _, _, payload = xt.read_frame(c.read_exact, require_mask=False)
            self.assertEqual(json.loads(payload)["reason"], "password")
            c.close()
        c = Client(self.path, login=USER)
        try:
            self.assertEqual(c.auth("right")["auth"], "ok")
        finally:
            c.close()

    def test_pings_dont_stretch_the_deadline(self):
        self.serve(frozenset({os.getuid()}))
        with mock.patch.object(xt, "AUTH_TIMEOUT_S", 0.6):
            c = Client(self.path, login=USER)
            try:
                start = time.monotonic()
                try:
                    for _ in range(12):  # pings for 3 s, well past the 0.6 s deadline
                        c.send(xt.OP_PING, b"")
                        time.sleep(0.25)
                except OSError:
                    pass  # the server hung up mid-way: that's the point
                try:
                    code = c.close_code()
                except (ConnectionError, OSError):
                    code = xt.CLOSE_LOCKED  # closed before we read the close frame
                self.assertEqual(code, xt.CLOSE_LOCKED)
                self.assertLess(time.monotonic() - start, 4)
            finally:
                c.close()

    def test_silent_browser_is_dropped(self):
        self.serve(frozenset({os.getuid()}))
        with mock.patch.object(xt, "AUTH_TIMEOUT_S", 0.3):
            c = Client(self.path, login=USER)
            try:
                self.assertEqual(c.close_code(), xt.CLOSE_LOCKED)
            finally:
                c.close()

    def test_socket_is_private(self):
        self.serve(frozenset({0}))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
