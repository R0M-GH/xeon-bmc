"""Local web server for Xeon BMC (127.0.0.1 only).

GET  /, /static/*, /sw.js   the UI (fixed allowlist, no filesystem paths from requests)
GET  /api/state     the state snapshot
GET  /api/history   per-minute temperature and load averages for the last day
GET  /api/push      alerts: on or off, the key a browser subscribes with, the devices
POST /api/control   machine controls, only when started with --enable-controls. Destructive
                    ones also need a one-use pass from the xeon (X-Xeon-Grant, issued after
                    the System tab's unlock). Only Hard reset and Power cycle may go without,
                    and only when the xeon's OS is provably down (see OS_DOWN_FOR_S)
POST /api/push/subscribe | unsubscribe | test   this device's alerts
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
# Host headers always accepted. Anything else (DNS rebinding) gets a 403.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
CONTROL_COOLDOWN_SECONDS = 5  # at most one machine action this often
PUSH_TEST_COOLDOWN_S = 10
# A rescue action (reset, power cycle) may skip the password only when the xeon's admin API
# can't be reached AND its separate host agent has been silent this long AND the BMC says
# it's powered on. A slow admin service alone (say, flooded with requests) isn't enough.
OS_DOWN_FOR_S = 60
MAX_BODY_BYTES = 4096  # a push subscription fits

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/style.css": ("static/style.css", "text/css; charset=utf-8"),
    "/static/app.js": ("static/app.js", "text/javascript; charset=utf-8"),
    "/static/board.js": ("static/board.js", "text/javascript; charset=utf-8"),
    "/static/charts.js": ("static/charts.js", "text/javascript; charset=utf-8"),
    "/static/demo.js": ("static/demo.js", "text/javascript; charset=utf-8"),
    "/static/details.js": ("static/details.js", "text/javascript; charset=utf-8"),
    "/static/perf.js": ("static/perf.js", "text/javascript; charset=utf-8"),
    "/static/term.js": ("static/term.js", "text/javascript; charset=utf-8"),
    "/static/system.js": ("static/system.js", "text/javascript; charset=utf-8"),
    "/static/alerts.js": ("static/alerts.js", "text/javascript; charset=utf-8"),
    # The service worker only shows alerts (no caching). Served from / so it covers the page.
    "/sw.js": ("static/sw.js", "text/javascript; charset=utf-8"),
    # xterm.js 6.0.0 and its fit addon, unmodified copies (see third_party/xterm/README.md).
    # term.js loads them only when the Terminal tab opens.
    "/static/xterm.js": ("static/xterm.js", "text/javascript; charset=utf-8"),
    "/static/xterm-addon-fit.js": ("static/xterm-addon-fit.js", "text/javascript; charset=utf-8"),
    "/static/xterm.css": ("static/xterm.css", "text/css; charset=utf-8"),
    # Icons: browser tab, iOS home screen, Android install (manifest).
    "/favicon.ico": ("static/favicon.ico", "image/x-icon"),
    "/static/icon.svg": ("static/icon.svg", "image/svg+xml"),
    "/static/icon-32.png": ("static/icon-32.png", "image/png"),
    "/static/icon-192.png": ("static/icon-192.png", "image/png"),
    "/static/icon-512.png": ("static/icon-512.png", "image/png"),
    "/static/apple-touch-icon.png": ("static/apple-touch-icon.png", "image/png"),
    "/apple-touch-icon.png": ("static/apple-touch-icon.png", "image/png"),  # iOS asks here first
    "/static/manifest.webmanifest": ("static/manifest.webmanifest", "application/manifest+json"),
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def content_security_policy(connect_extra=()):
    """connect_extra: origins the page may also open connections to (the terminal's wss://)."""
    connect = " ".join(("'self'", *connect_extra))
    return ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data:; connect-src {connect}; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")


def service_origin(url, schemes):
    """'wss://xeon.example.ts.net:8767/term' -> 'wss://xeon.example.ts.net:8767' (for the CSP).
    Raises ValueError unless it's a plain URL with one of the given schemes."""
    u = urlsplit(url or "")
    if u.scheme not in schemes or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError(f"expected {' or '.join(s + '://' for s in schemes)}host[:port][/path]")
    if any(c in url for c in " ;,'\""):
        raise ValueError("unexpected character in URL")
    if u.scheme in ("http", "ws") and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("only local testing may skip TLS: use https:// or wss://")
    return f"{u.scheme}://{u.netloc.lower()}"


def term_origin(url):
    """The terminal's WebSocket URL -> its origin."""
    return service_origin(url, ("ws", "wss"))


def admin_origin(url):
    """The admin API's base URL (https://xeon...:8768) -> its origin."""
    return service_origin(url, ("http", "https"))


def split_host(host_header):
    """'Name:8443' -> ('name', '8443'); None if malformed."""
    if not host_header:
        return None
    h = host_header.strip().lower()
    port = ""
    if h.startswith("["):  # "[::1]:8765"
        h, _, rest = h[1:].partition("]")
        if rest and not rest.startswith(":"):
            return None
        port = rest[1:]
    elif h.count(":") == 1:  # "name:8765"
        h, port = h.split(":", 1)
    if port and not port.isdigit():
        return None
    return h.rstrip("."), port


def host_allowed(host_header, allowed):
    """Accept only local or explicitly allowed Host names. Binding to
    127.0.0.1 alone does not stop DNS rebinding from a malicious web page."""
    parts = split_host(host_header)
    return bool(parts) and parts[0] in allowed


def same_origin(origin, host_header):
    """True when the browser's Origin header names the same host:port we were asked for."""
    if not origin or origin == "null":
        return False
    o = urlsplit(origin)
    return o.scheme in ("http", "https") and split_host(o.netloc) == split_host(host_header)


def make_handler(state, allowed_hosts=frozenset(LOCAL_HOSTS), controller=None, control_users=frozenset(),
                 connect_extra=(), pusher=None, unlock_check=None):
    """control_users: Tailscale logins allowed to run machine controls and turn alerts on.
    tailscale serve sets Tailscale-User-Login itself (overwriting anything a client sends),
    so this is the real authorization; Origin and X-Xeon-BMC only stop browsers
    on other sites. Empty means nobody, even with a controller.
    connect_extra: extra connect-src origins for the CSP (the xeon's terminal).
    pusher: push.Pusher for alerts (None: alerts off).
    unlock_check: (grant, action) -> "ok" | "locked" | "unreachable" | "error"
    (admin_client.check_grant); when set, destructive controls need a pass from the xeon."""
    headers_out = {**SECURITY_HEADERS, "Content-Security-Policy": content_security_policy(connect_extra)}
    cooldown = {"last": 0.0, "push_test": 0.0}
    lock = threading.Lock()
    running = threading.Lock()  # one machine action at a time

    def os_down():
        """Evidence beyond the admin API: the host agent silent for OS_DOWN_FOR_S, power on."""
        snap = state.snapshot()
        since = snap.get("host_down_since")
        powered = (snap.get("system") or {}).get("power") == "On"
        return powered and since is not None and time.time() - since >= OS_DOWN_FOR_S

    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds per socket read: slow or stalled clients get dropped

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in headers_out.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            if not host_allowed(self.headers.get("Host"), allowed_hosts):
                self._send(403, b"forbidden host (see --allow-host)", "text/plain")
                return
            path = urlsplit(self.path).path  # ignore ?demo and other queries
            if path == "/api/state":
                self._json(200, state.snapshot())
            elif path == "/api/history":
                self._json(200, state.long_history())
            elif path == "/api/push":
                self._json(200, pusher.status() if pusher else {"enabled": False, "devices": []})  # no secrets in it
            elif path in STATIC_FILES:
                name, ctype = STATIC_FILES[path]
                try:
                    with open(os.path.join(HERE, name), "rb") as f:
                        self._send(200, f.read(), ctype)
                except FileNotFoundError:
                    self._send(404, b"not found", "text/plain")
            else:
                self._send(404, b"not found", "text/plain")

        def _post_allowed(self):
            """Same-origin, marked, an allowed Tailscale login. -> the login, or None (answered)."""
            headers = self.headers
            # A custom header forces a CORS preflight that we never answer, and
            # Origin must match Host: other web pages can't trigger actions.
            if headers.get("X-Xeon-BMC") != "1" or not same_origin(headers.get("Origin"), headers.get("Host")):
                self._json(403, {"ok": False, "message": "Cross-origin request refused"})
                return None
            who = headers.get("Tailscale-User-Login")
            if who not in control_users:
                self._json(403, {"ok": False, "message": "Your Tailscale login isn't allowed to do that"})
                return None
            return who or "local (demo)"

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not self.headers.get("Content-Type", "").startswith("application/json") or not 0 < length <= MAX_BODY_BYTES:
                self._json(400, {"ok": False, "message": "Expected a small JSON body"})
                return None
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"ok": False, "message": "Expected a JSON object"})
                return None
            return body

        def do_POST(self):
            if not host_allowed(self.headers.get("Host"), allowed_hosts):
                self._send(403, b"forbidden host (see --allow-host)", "text/plain")
                return
            path = urlsplit(self.path).path
            if path == "/api/control":
                self._control()
            elif path in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test"):
                self._push(path.rsplit("/", 1)[1])
            else:
                self._send(404, b"not found", "text/plain")

        def _push(self, what):
            if pusher is None:
                self._json(409, {"ok": False, "message": "Alerts are off on this dashboard"})
                return
            who = self._post_allowed()
            body = who and self._body()
            if body is None or not who:
                return
            if what == "subscribe":
                try:
                    ok, message = pusher.devices.add(body.get("subscription"), body.get("label"))
                except ValueError as e:
                    ok, message = False, str(e)
                print(f"push: {who} turned alerts on for a device -> {'ok' if ok else message}", flush=True)
            elif what == "unsubscribe":
                ok = pusher.devices.remove(body.get("endpoint"))
                message = "Alerts are off for this device" if ok else "This device didn't have alerts on"
            else:
                with lock:
                    wait = cooldown["push_test"] + PUSH_TEST_COOLDOWN_S - time.time()
                    if wait <= 0:
                        cooldown["push_test"] = time.time()
                if wait > 0:
                    self._json(429, {"ok": False, "message": f"Wait {int(wait) + 1} s between tests"})
                    return
                endpoint = body.get("endpoint") if isinstance(body.get("endpoint"), str) else None
                sent, failed = pusher.send_now(pusher.payload(
                    "Test alert", "Alerts from the xeon dashboard work on this device.", "test"), endpoint=endpoint)
                ok = sent > 0
                message = f"Sent to {sent} device{'s' if sent != 1 else ''}" + (f", {failed} failed" if failed else "")
            self._json(200 if ok else 400, {"ok": ok, "message": message})

        def _refuse_control(self, verdict, action):
            if verdict == "locked":
                self._json(401, {"ok": False, "locked": True, "message": "Locked: enter your password"})
            elif verdict == "unreachable":
                self._json(503, {"ok": False, "message": "The xeon's admin service didn't answer, but its OS still "
                                 "looks up, so the password is still needed. Try again in a moment."
                                 if action in controller.rescue else
                                 "The xeon's admin service didn't answer. Without it this needs the password; "
                                 "Hard reset and Power cycle work once the OS has been silent for a minute."})
            else:
                self._json(502, {"ok": False, "message": "The xeon couldn't check the password "
                                 "(see journalctl -u xeon-bmc)"})

        def _control(self):
            if controller is None:
                self._json(403, {"ok": False, "message": "Controls are disabled (start with --enable-controls)"})
                return
            who = self._post_allowed()
            body = who and self._body()
            if body is None or not who:
                return
            action = body.get("action")
            if not isinstance(action, str) or action not in controller.actions:
                self._json(400, {"ok": False, "message": "Unknown action"})
                return
            note = ""
            if unlock_check is not None and action in controller.destructive:
                verdict = unlock_check(self.headers.get("X-Xeon-Grant"), action)
                if verdict == "unreachable" and action in controller.rescue and os_down():
                    note = " (the xeon's OS isn't answering, so no password was needed)"
                    print(f"control: xeon OS down; {action} allowed without the password", flush=True)
                elif verdict != "ok":
                    self._refuse_control(verdict, action)
                    return
            if not running.acquire(blocking=False):
                self._json(429, {"ok": False, "message": "Another action is still running"})
                return
            try:
                with lock:
                    wait = cooldown["last"] + CONTROL_COOLDOWN_SECONDS - time.time()
                    if wait > 0:
                        self._json(429, {"ok": False, "message": f"Wait {int(wait) + 1} s between actions"})
                        return
                    cooldown["last"] = time.time()
                print(f"control: {action} requested by {who}", flush=True)
                ok, message = controller.run(action)
                print(f"control: {action} -> {'ok' if ok else 'failed'}: {message}", flush=True)
                self._json(200 if ok else 502, {"ok": ok, "message": message + (note if ok else "")})
            finally:
                running.release()

    return Handler
