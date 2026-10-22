#!/usr/bin/env python3
"""Xeon web terminal: a real shell on the xeon for the dashboard's Terminal tab.

    GET /term on a Unix socket   (WebSocket, RFC 6455)

Runs as rom (xeon-term.service), so every shell is rom's own and sudo still asks for
rom's password. Opening a shell needs that same password too (Rom asked on 2026-10-22),
or a token from an unlock in the last 15 minutes (xeon_unlock.py). Python 3.8+ standard
library only. It listens only on a Unix socket in a directory only rom can open;
`tailscale serve ... unix:<socket>` publishes it to the tailnet (never Funnel).

A connection gets a shell only when all of these hold:
- The process on the other end of the socket is root, i.e. tailscaled. The kernel reports
  this (SO_PEERCRED, fixed when it connected), so no local program can fake it.
- Host is local or given with --allow-host (blocks DNS rebinding).
- Origin is one of --allow-origin, the dashboard page. Browsers let any web page open a
  WebSocket to any address, so this is what stops other sites.
- Tailscale-User-Login is one of --allow-user. tailscale serve sets that header itself,
  overwriting anything the client sends.
- The first message carries rom's password, or a token from an unlock in the last 15
  minutes for that same login. At most 5 wrong passwords per 10 minutes.

--dev listens on TCP 127.0.0.1 for testing in a browser on a laptop. It skips the root
and login checks (TCP can't tell who connected), takes the password "dev" instead of the
real one, and refuses to run under systemd.

Protocol: the browser's first message is a text frame {"auth": {"password": "..."}} or
{"auth": {"token": "..."}}. The answer is a text frame {"auth": "ok", "token": ...,
"expires_in": s}, and then the shell starts, or {"auth": "denied", "reason":
"password" | "expired" | "wait", "message": ..., "retry_after": s} and the connection
closes (code 4001). After that, binary frames both ways carry terminal bytes, and text
frames from the browser are JSON control messages: {"resize": [cols, rows]}.

  python3 xeon_term.py --listen /run/xeon-term/term.sock \\
      --allow-origin https://rom-jetson.<tailnet>.ts.net:8443 --allow-user LOGIN [--allow-host NAME]
  python3 xeon_term.py --dev --port 8767 --allow-origin http://127.0.0.1:8765
"""

import argparse
import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import os
import pty
import pwd
import resource
import select
import signal
import socket
import socketserver
import stat
import struct
import sys
import termios
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import xeon_unlock  # noqa: E402

# The forked child only resets two signals, chdirs and execs: nothing that can deadlock
# on a lock another thread held at fork time.
warnings.filterwarnings("ignore", message=r".*multi-threaded, use of forkpty", category=DeprecationWarning)

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_SESSIONS = 4
MAX_MESSAGE = 64 * 1024  # browser messages are keystrokes, pastes and resizes
MAX_FRAGMENTS = 1024
READ_CHUNK = 64 * 1024
PING_EVERY_S = 30  # keeps proxies from timing out an idle shell
# A browser answers pings by itself while the page is alive. Silence this long means the
# page is gone (a locked phone, a dropped network): end the shell and free its slot.
STALE_AFTER_S = 300
SEND_TIMEOUT_S = 60  # a peer that stops reading can't hang the session forever
MAX_COLS, MAX_ROWS = 1000, 500
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
CLOSE_NORMAL, CLOSE_PROTOCOL, CLOSE_TOO_BIG, CLOSE_LOCKED = 1000, 1002, 1009, 4001
AUTH_TIMEOUT_S = 30  # the browser sends its password or token right after connecting: all of it
# within this long, however the bytes trickle in (a timer closes the connection)
DEV_PASSWORD = "dev"


class ProtocolError(Exception):
    def __init__(self, message, code=CLOSE_PROTOCOL):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# Who may connect
# --------------------------------------------------------------------------
def host_allowed(host_header, allowed):
    """Accept only local or explicitly allowed Host names (DNS rebinding)."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    port = ""
    if h.startswith("["):  # "[::1]:8767"
        h, _, rest = h[1:].partition("]")
        if rest and not rest.startswith(":"):
            return False
        port = rest[1:]
    elif h.count(":") == 1:  # "name:8767"
        h, port = h.split(":", 1)
    if port and not port.isdigit():
        return False
    return h.rstrip(".") in allowed


def normalize_origin(origin):
    """'HTTPS://Name:8443/' -> 'https://name:8443'; '' when it isn't an http(s) origin."""
    o = urlsplit((origin or "").strip().lower())
    if o.scheme not in ("http", "https") or not o.netloc or o.path not in ("", "/"):
        return ""
    return f"{o.scheme}://{o.netloc}"


def peer_uid(sock):
    """uid of the process that connected to this Unix socket, as the kernel recorded it
    at connect time. None for TCP sockets, which can't tell."""
    if sock.family != socket.AF_UNIX:
        return None
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                          struct.calcsize("3i")))
    return uid


def refusal(headers, uid, cfg):
    """Why this request may not open a shell, or None if it may. uid: see peer_uid()."""
    if not cfg.dev and uid not in cfg.peer_uids:
        return "not proxied by tailscaled"
    if normalize_origin(headers.get("Origin")) not in cfg.origins:
        return "origin not allowed"
    who = headers.get("Tailscale-User-Login")
    if who not in cfg.users and not (cfg.dev and who is None):
        return "Tailscale login not allowed"
    return None


# --------------------------------------------------------------------------
# WebSocket framing (RFC 6455): just what a terminal needs
# --------------------------------------------------------------------------
def accept_key(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def valid_client_key(key):
    try:
        return len(base64.b64decode(key, validate=True)) == 16
    except (binascii.Error, ValueError):
        return False


def apply_mask(data, key):
    n = len(data)
    if not n:
        return b""
    pad = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")


def encode_frame(opcode, payload=b"", mask_key=None):
    """One final frame. Servers send unmasked frames; mask_key is for test clients."""
    n = len(payload)
    mbit = 0x80 if mask_key else 0
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([mbit | n])
    elif n < 1 << 16:
        head += bytes([mbit | 126]) + struct.pack("!H", n)
    else:
        head += bytes([mbit | 127]) + struct.pack("!Q", n)
    if mask_key:
        return head + mask_key + apply_mask(payload, mask_key)
    return head + payload


def read_frame(read_exact, require_mask=True, max_len=MAX_MESSAGE):
    """-> (fin, opcode, payload). read_exact(n) returns n bytes or raises ConnectionError."""
    b1, b2 = read_exact(2)
    if b1 & 0x70:
        raise ProtocolError("reserved bits set")
    fin, opcode, masked, n = bool(b1 & 0x80), b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", read_exact(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", read_exact(8))[0]
    if opcode >= 0x8 and (n > 125 or not fin):
        raise ProtocolError("bad control frame")
    if opcode not in (OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG):
        raise ProtocolError("unknown opcode")
    if require_mask and not masked:
        raise ProtocolError("client frames must be masked")
    if n > max_len:
        raise ProtocolError("message too big", CLOSE_TOO_BIG)
    key = read_exact(4) if masked else None
    payload = read_exact(n)
    return fin, opcode, apply_mask(payload, key) if key else payload


class WebSocket:
    """Server end of an upgraded connection. send() may be called from any thread."""

    def __init__(self, sock, rfile):
        self.sock, self.rfile = sock, rfile
        self._send_lock = threading.Lock()
        self.last_heard = time.monotonic()  # any frame from the browser, pongs included
        self.closed = threading.Event()

    def _read_exact(self, n):
        data = self.rfile.read(n)
        if len(data) != n:
            raise ConnectionError("connection closed")
        return data

    def send(self, opcode, payload=b""):
        with self._send_lock:
            self.sock.sendall(encode_frame(opcode, payload))

    def close(self, code=CLOSE_NORMAL, reason=""):
        self.closed.set()
        try:
            self.send(OP_CLOSE, struct.pack("!H", code) + reason.encode()[:120])
        except OSError:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def recv(self):
        """Next data message as (opcode, payload); (OP_CLOSE, b"") when the browser closes.
        Answers pings on the way."""
        parts, kind, size = [], None, 0
        while True:
            fin, opcode, payload = read_frame(self._read_exact)
            self.last_heard = time.monotonic()
            if opcode == OP_CLOSE:
                return OP_CLOSE, b""
            if opcode == OP_PING:
                self.send(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if (opcode == OP_CONT) != (kind is not None):
                raise ProtocolError("unexpected continuation")
            kind = kind if opcode == OP_CONT else opcode
            size += len(payload)
            if size > MAX_MESSAGE or len(parts) >= MAX_FRAGMENTS:
                raise ProtocolError("message too big", CLOSE_TOO_BIG)
            parts.append(payload)
            if fin:
                return kind, b"".join(parts)


# --------------------------------------------------------------------------
# The shell
# --------------------------------------------------------------------------
def shell_env(pw, shell):
    env = {
        "TERM": "xterm-256color", "COLORTERM": "truecolor",
        "HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name, "SHELL": shell,
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
    }
    run_dir = f"/run/user/{pw.pw_uid}"
    if os.path.isdir(run_dir):  # lets `systemctl --user` and friends work
        env["XDG_RUNTIME_DIR"] = run_dir
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={run_dir}/bus"
    return env


def set_size(fd, cols, rows):
    cols, rows = max(1, min(int(cols), MAX_COLS)), max(1, min(int(rows), MAX_ROWS))
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


# This process never writes a core file (a password may be in its memory for a moment);
# shells get the limit rom had before. Set by main().
SHELL_CORE_LIMIT = None


def spawn_shell(shell, env, cwd):
    """Login shell on a new pty, leading its own session. -> (pid, master fd)."""
    pid, fd = pty.fork()
    if pid == 0:  # child: only async-signal-safe-ish work, then exec
        try:
            # Python ignores these; a shell must get the defaults back (e.g. `yes | head`).
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
            if SHELL_CORE_LIMIT is not None:
                resource.setrlimit(resource.RLIMIT_CORE, SHELL_CORE_LIMIT)
            os.chdir(cwd)
            os.execve(shell, ["-" + os.path.basename(shell)], env)
        finally:
            os._exit(127)
    set_size(fd, 80, 24)
    return pid, fd


def end_shell(pid, fd, grace_s=2.0):
    """Hang up the shell's process group, then make sure it's gone and reaped."""
    for sig in (signal.SIGHUP, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return
            except ChildProcessError:
                return
            time.sleep(0.05)
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def handle_control(fd, payload):
    """Text frames: {"resize": [cols, rows]}. Anything else is ignored."""
    try:
        msg = json.loads(payload.decode("utf-8"))
        cols, rows = msg["resize"]
        if isinstance(cols, int) and isinstance(rows, int):
            set_size(fd, cols, rows)
    except (ValueError, KeyError, TypeError, OSError):
        pass


def write_all(fd, data, closed):
    """Keystrokes into the pty (non-blocking). A shell that stops reading its input can't
    hold the session open: once it's closed (e.g. the browser went quiet), give up."""
    view = memoryview(data)
    while view:
        if closed.is_set():
            raise ConnectionError("session closed")
        _, writable, _ = select.select([], [fd], [], 1.0)
        if writable:
            try:
                view = view[os.write(fd, view):]
            except BlockingIOError:
                pass


def pump_output(ws, fd):
    """Shell -> browser until the shell exits or the connection breaks or goes quiet."""
    last_ping = time.monotonic()
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], PING_EVERY_S)
            now = time.monotonic()
            if now - ws.last_heard > STALE_AFTER_S:
                ws.close(CLOSE_NORMAL, "browser stopped answering")
                return
            if now - last_ping >= PING_EVERY_S:
                ws.send(OP_PING)
                last_ping = now
            if not ready:
                continue
            try:
                data = os.read(fd, READ_CHUNK)
            except BlockingIOError:
                continue
            except OSError:  # EIO: every process on the terminal is gone
                data = b""
            if not data:
                ws.close(CLOSE_NORMAL, "shell exited")
                return
            ws.send(OP_BIN, data)
    except (OSError, ValueError):
        ws.close()


def run_session(ws, shell, env, cwd):
    pid, fd = spawn_shell(shell, env, cwd)
    os.set_blocking(fd, False)
    out = threading.Thread(target=pump_output, args=(ws, fd), daemon=True)
    out.start()
    try:
        while True:  # browser -> shell
            opcode, payload = ws.recv()
            if opcode == OP_CLOSE:
                ws.close()
                break
            if opcode == OP_BIN:
                write_all(fd, payload, ws.closed)
            else:
                handle_control(fd, payload)
    except ProtocolError as e:
        ws.close(e.code, str(e))
    except (OSError, ConnectionError):
        ws.close()
    finally:
        end_shell(pid, fd)
        out.join(timeout=2)
        os.close(fd)
    return pid


# --------------------------------------------------------------------------
# Unlock: rom's password (or a recent token) before any shell
# --------------------------------------------------------------------------
def send_json(ws, obj):
    ws.send(OP_TEXT, json.dumps(obj).encode())


def authenticate(ws, cfg, login):
    """Read the browser's first message and decide. -> "password" or "token" when a shell may
    start (the browser already has its answer), None when not (and the answer is sent)."""
    def deny(reason, message, retry_after=0):
        send_json(ws, {"auth": "denied", "reason": reason, "message": message, "retry_after": retry_after})
        return None

    opcode, payload = ws.recv()
    if opcode != OP_TEXT:
        return deny("password", "send your password first")
    try:
        auth = json.loads(payload.decode("utf-8"))["auth"]
    except (ValueError, KeyError, TypeError):
        auth = None
    if not isinstance(auth, dict):
        return deny("password", "send your password first")
    token, password = auth.get("token"), auth.get("password")
    if not isinstance(token, str) and not xeon_unlock.password_ok(password):
        return deny("password", "Type your password.")  # not a guess: doesn't count
    if isinstance(token, str):
        left = cfg.tokens.check(token, login)
        if not left:
            return deny("expired", "Locked again (15 minutes passed). Enter your password.")
        send_json(ws, {"auth": "ok", "token": token, "expires_in": left})
        return "token"
    with cfg.auth_lock:  # one password check at a time, so the limit can't be raced
        wait = cfg.limiter.wait_s()
        if wait:
            return deny("wait", f"Too many wrong passwords. Try again in {(wait + 59) // 60} min.", wait)
        if not cfg.check_password(password):
            cfg.limiter.failed()
            return deny("password", "Wrong password.")
        cfg.limiter.succeeded()
    token, left = cfg.tokens.issue(login)
    send_json(ws, {"auth": "ok", "token": token, "expires_in": left})
    return "password"


# --------------------------------------------------------------------------
# HTTP: GET /term upgrades to a WebSocket; nothing else is served
# --------------------------------------------------------------------------
class Config:
    def __init__(self, hosts, origins, users, dev=False, shell=None, peer_uids=frozenset({0}),
                 check_password=None):
        """peer_uids: who may connect to the Unix socket (root = tailscaled; tests use their own).
        check_password: password -> bool (default: this user's login password; "dev" with --dev)."""
        pw = pwd.getpwuid(os.getuid())
        self.peer_uids = frozenset(peer_uids)
        self.hosts = frozenset(LOCAL_HOSTS | {h.strip().lower().rstrip(".") for h in hosts if h.strip()})
        self.origins = frozenset(filter(None, (normalize_origin(o) for o in origins)))
        self.users = frozenset(u.strip() for u in users if u.strip())
        self.dev = dev
        self.shell = shell or pw.pw_shell or "/bin/sh"
        self.env = shell_env(pw, self.shell)
        self.cwd = pw.pw_dir if os.path.isdir(pw.pw_dir) else "/"
        if check_password is None:
            check_password = ((lambda p: isinstance(p, str) and hmac.compare_digest(p.encode(), DEV_PASSWORD.encode())) if dev
                              else (lambda p: xeon_unlock.chkpwd(pw.pw_name, p)))
        self.check_password = check_password
        self.tokens = xeon_unlock.Tokens()
        self.limiter = xeon_unlock.FailLimiter()
        self.auth_lock = threading.Lock()


def make_handler(cfg, max_sessions=MAX_SESSIONS):
    slots = threading.BoundedSemaphore(max_sessions)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # for the HTTP request only; lifted once the WebSocket is open

        def log_message(self, *a):
            pass

        def _send(self, code, text):
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            h = self.headers
            why = refusal(h, peer_uid(self.connection), cfg)
            if not why and not host_allowed(h.get("Host"), cfg.hosts):
                why = "forbidden host (see --allow-host)"
            if why:
                print(f"term: refused ({why}) host={h.get('Host')!r} origin={h.get('Origin')!r} "
                      f"login={h.get('Tailscale-User-Login')!r}", flush=True)
                self._send(403, why)
                return
            if urlsplit(self.path).path != "/term":
                self._send(404, "not found")
                return
            key = h.get("Sec-WebSocket-Key", "")
            if (h.get("Upgrade", "").lower() != "websocket" or "upgrade" not in h.get("Connection", "").lower()
                    or h.get("Sec-WebSocket-Version") != "13" or not valid_client_key(key)):
                self._send(400, "expected a WebSocket upgrade")
                return
            if not slots.acquire(blocking=False):
                self._send(503, f"already {max_sessions} terminals open")
                return
            try:
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept_key(key))
                self.end_headers()
                self.close_connection = True
                login = h.get("Tailscale-User-Login")
                who = login or "local (--dev)"
                ws = WebSocket(self.connection, self.rfile)
                self.connection.settimeout(AUTH_TIMEOUT_S)
                deadline = threading.Timer(AUTH_TIMEOUT_S, ws.close, args=(CLOSE_LOCKED, "too slow"))
                deadline.start()
                try:
                    how = authenticate(ws, cfg, login)
                except (ProtocolError, OSError, ConnectionError):
                    how = None
                finally:
                    deadline.cancel()
                if not how:
                    print(f"term: no shell for {who} (locked)", flush=True)
                    ws.close(CLOSE_LOCKED, "locked")
                    return
                self.connection.settimeout(None)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                                           struct.pack("ll", SEND_TIMEOUT_S, 0))
                start = time.monotonic()
                print(f"term: shell opened for {who} ({how})", flush=True)
                run_session(ws, cfg.shell, cfg.env, cfg.cwd)
                print(f"term: shell closed for {who} after {int(time.monotonic() - start)} s", flush=True)
            finally:
                slots.release()

    return Handler


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def unix_server(path, handler):
    """Listen on a Unix socket only rom (and root) can open. A stale socket left by a
    crash is replaced; any other kind of file at that path is an error."""
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)
    except FileNotFoundError:
        pass
    old = os.umask(0o177)  # the socket is created 0600
    try:
        return UnixHTTPServer(path, handler)
    finally:
        os.umask(old)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Web terminal for the xeon dashboard (Unix socket only)")
    ap.add_argument("--listen", metavar="PATH", help="Unix socket to listen on, e.g. /run/xeon-term/term.sock")
    ap.add_argument("--port", type=int, help="with --dev only: TCP port on 127.0.0.1 (0 = any)")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="extra Host name to accept, e.g. the Tailscale name (repeatable)")
    ap.add_argument("--allow-origin", action="append", default=[], metavar="URL",
                    help="page allowed to open terminals, e.g. https://rom-jetson.<tailnet>.ts.net:8443 (repeatable)")
    ap.add_argument("--allow-user", action="append", default=[], metavar="LOGIN",
                    help="Tailscale login allowed to open terminals (repeatable)")
    ap.add_argument("--shell", help="shell to run (default: the login shell of this user)")
    ap.add_argument("--dev", action="store_true",
                    help="testing only: TCP, no root-peer or Tailscale login checks; refused under systemd")
    args = ap.parse_args(argv)
    global SHELL_CORE_LIMIT
    SHELL_CORE_LIMIT = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (0, SHELL_CORE_LIMIT[1]))
    cfg = Config(args.allow_host, args.allow_origin, args.allow_user, args.dev, args.shell)
    if not cfg.origins:
        ap.error("--allow-origin is required (the dashboard's address)")
    if args.dev:
        if os.environ.get("INVOCATION_ID"):  # set by systemd for every service
            ap.error("--dev turns off the security checks; it can't run as a service")
        if args.port is None or args.listen:
            ap.error("--dev listens on TCP: give --port, not --listen")
        print('xeon_term: --dev: TCP, NO root-peer or Tailscale login checks, password "dev". Testing only.',
              flush=True)
        server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(cfg))
        server.daemon_threads = True
        where = f"ws://127.0.0.1:{server.server_address[1]}/term"
    else:
        if not args.listen or args.port is not None:
            ap.error("give --listen PATH (TCP --port is only for --dev)")
        if not cfg.users:
            ap.error("--allow-user is required (your Tailscale login)")
        server = unix_server(args.listen, make_handler(cfg))
        where = f"unix:{args.listen}"
    print(f"xeon_term listening on {where} (GET /term)", flush=True)

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if args.listen:
            try:
                os.unlink(args.listen)
            except OSError:
                pass
        print("xeon_term stopped.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
