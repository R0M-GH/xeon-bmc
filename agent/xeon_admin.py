#!/usr/bin/env python3
"""Xeon admin API for the dashboard's System tab: services, updates, logs, OS power.

Runs on the xeon as the system user xeon-admin (xeon-admin.service), which can read but
not change anything: systemctl and `apt-get -s` need no privilege, and the journal is
readable through the systemd-journal group. Every change goes through one root helper
(xeon_admin_helper.py, installed as /usr/local/sbin/xeon-admin-helper) that sudo lets
only this user run, and that checks every argument again itself.

The browser calls this directly from the dashboard page (cross-origin, with CORS); the
Jetson never relays it. Same locks as the terminal (xeon_term.py, whose helpers this
reuses): Unix socket only, the peer must be root (tailscaled) per SO_PEERCRED, the exact
dashboard Origin, an allowed Tailscale login, an allowed Host. Every request also needs
the header X-Xeon-Admin: 1, which forces a CORS preflight.

  GET  /api/overview          OS, uptime, failed services, updates, reboot needed, last job
  GET  /api/services          every service: state, enabled, which actions are allowed
  GET  /api/updates           upgradable packages (a simulated apt-get upgrade)
  GET  /api/logs?priority=&unit=&since=&grep=&limit=    journal entries, newest first
  GET  /api/job               the latest update job and the end of its output
  POST /api/action            {"action": "unit", "verb": "restart", "unit": "x.service"} or
                              {"action": "refresh" | "upgrade" | "reboot" | "poweroff"}

  python3 xeon_admin.py --listen /run/xeon-admin/admin.sock \\
      --allow-origin https://rom-jetson.<tailnet>.ts.net:8443 --allow-user LOGIN [--allow-host NAME]
  python3 xeon_admin.py --dev --port 8768 --allow-origin http://127.0.0.1:8765   (changes are simulated)
"""

import argparse
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import xeon_admin_helper as policy  # noqa: E402  (the helper's rules, to show the right buttons)
from xeon_term import LOCAL_HOSTS, host_allowed, normalize_origin, peer_uid, unix_server  # noqa: E402

HELPER = "/usr/local/sbin/xeon-admin-helper"
SUDO = "/usr/bin/sudo"
JOBS_DIR = "/run/xeon-admin-jobs"
APT_STAMPS = ("/var/lib/apt/periodic/update-success-stamp", "/var/lib/apt/periodic/update-stamp",
              "/var/lib/apt/lists")
MAX_BODY = 1024
UPDATES_CACHE_S = 60
SERVICES_CACHE_S = 3  # overview and the services list both want it every few seconds
ACTION_COOLDOWN_S = 2
LOG_LIMIT_MAX = 1000
GREP_MAX = 200
JOB_LOG_LINES = 150
PRIORITIES = {"emerg": 0, "alert": 1, "crit": 2, "err": 3, "warning": 4, "notice": 5, "info": 6, "debug": 7}
SINCE = {"15m": "15 min ago", "1h": "1 hour ago", "24h": "24 hours ago", "7d": "7 days ago", "boot": None}
ACTIONS = ("unit", "refresh", "upgrade", "reboot", "poweroff")
INST_RE = re.compile(r"^Inst (\S+) (?:\[([^\]]*)\] )?\((\S+) (.*?) \[([^\]]*)\]\)")


# --------------------------------------------------------------------------
# Reading the system (no privileges)
# --------------------------------------------------------------------------
_running = threading.BoundedSemaphore(4)  # at most 4 commands at once, however many requests


def run(argv, timeout=20):
    with _running:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "SYSTEMD_COLORS": "0"})
    return r.stdout


def os_release(path="/etc/os-release"):
    try:
        with open(path, encoding="utf-8") as f:
            pairs = (line.rstrip("\n").split("=", 1) for line in f if "=" in line)
            return {k: v.strip('"') for k, v in pairs}
    except OSError:
        return {}


def uptime_s(path="/proc/uptime"):
    try:
        with open(path, encoding="ascii") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def parse_services(units_json, files_json):
    """Merge `systemctl list-units --all -o json` and `list-unit-files -o json` (services)."""
    enabled = {f.get("unit_file"): f.get("state") for f in json.loads(files_json or "[]")}
    seen, out = set(), []
    for u in json.loads(units_json or "[]"):
        name = u.get("unit", "")
        if not name.endswith(".service"):
            continue
        seen.add(name)
        out.append({"name": name, "description": u.get("description") or "", "load": u.get("load"),
                    "active": u.get("active"), "sub": u.get("sub"), "enabled": enabled.get(name) or "",
                    "actions": list(policy.allowed_verbs(name))})
    for name, state in enabled.items():  # installed but not loaded right now (e.g. disabled)
        if name and name not in seen and "@." not in name and state in ("enabled", "disabled"):
            out.append({"name": name, "description": "", "load": "not-loaded", "active": "inactive",
                        "sub": "dead", "enabled": state, "actions": list(policy.allowed_verbs(name))})
    rank = {"failed": 0, "active": 1, "activating": 1, "deactivating": 1, "reloading": 1}
    out.sort(key=lambda s: (rank.get(s["active"], 2), s["name"].lower()))
    return out


def parse_updates(sim_output):
    """Packages from `apt-get -s upgrade` output: Inst lines, plus kept-back names."""
    pkgs, kept, in_kept = [], [], False
    for line in sim_output.splitlines():
        m = INST_RE.match(line)
        if m:
            name, old, new, origins, arch = m.groups()
            pkgs.append({"name": name, "from": old or "", "to": new, "origin": origins, "arch": arch,
                         "security": "security" in origins.lower()})
            continue
        if line.startswith("The following packages have been kept back"):
            in_kept = True
        elif in_kept and line.startswith(" "):
            kept.extend(line.split())
        else:
            in_kept = False
    pkgs.sort(key=lambda p: (not p["security"], p["name"]))
    return pkgs, kept


def last_refresh():
    times = [os.path.getmtime(p) for p in APT_STAMPS if os.path.exists(p)]
    return max(times) if times else None


def reboot_required():
    if not os.path.exists("/run/reboot-required"):
        return None
    try:
        with open("/run/reboot-required.pkgs", encoding="utf-8") as f:
            return sorted({line.strip() for line in f if line.strip()})
    except OSError:
        return []


def journal_args(q):
    """journalctl argv from validated query values. Raises ValueError on bad input."""
    pick = lambda k, default="": (q.get(k) or [default])[0]  # noqa: E731
    argv = ["/usr/bin/journalctl", "--no-pager", "-o", "json", "-r",
            "--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER,_PID"]
    limit = pick("limit", "200")
    if not limit.isdigit() or not 1 <= int(limit) <= LOG_LIMIT_MAX:
        raise ValueError(f"limit must be 1 to {LOG_LIMIT_MAX}")
    argv += ["-n", limit]
    prio = pick("priority", "info")
    if prio not in PRIORITIES:
        raise ValueError("unknown priority")
    argv += ["-p", str(PRIORITIES[prio])]
    since = pick("since", "24h")
    if since not in SINCE:
        raise ValueError("unknown time range")
    argv += ["-b"] if SINCE[since] is None else ["--since", SINCE[since]]
    unit = pick("unit")
    if unit:
        if not policy.UNIT_RE.match(unit):
            raise ValueError("bad unit name")
        argv += ["-u", unit]
    grep = pick("grep")
    if grep:
        if len(grep) > GREP_MAX:
            raise ValueError("search text too long")
        argv += ["--case-sensitive=false", "-g", re.escape(grep)]  # plain text, not a pattern
    return argv


def parse_journal(lines):
    out = []
    for line in lines.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        msg = e.get("MESSAGE")
        if isinstance(msg, list):  # binary messages come as a byte array
            msg = bytes(b & 0xFF for b in msg if isinstance(b, int)).decode("utf-8", "replace")
        try:
            t = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
            prio = int(e.get("PRIORITY", 6))
        except (TypeError, ValueError):
            t, prio = 0, 6
        out.append({"t": t, "p": prio, "unit": e.get("_SYSTEMD_UNIT") or "",
                    "ident": e.get("SYSLOG_IDENTIFIER") or "", "msg": msg if isinstance(msg, str) else ""})
    return out


def latest_job(jobs_dir=JOBS_DIR):
    files = sorted(glob.glob(os.path.join(jobs_dir, "[0-9]*-[0-9]*.json")))
    if not files:
        return None
    try:
        with open(files[-1], encoding="utf-8") as f:
            job = json.load(f)
    except (OSError, ValueError):
        return None
    return job if isinstance(job, dict) and policy.JOB_ID_RE.match(str(job.get("id", ""))) else None


# --------------------------------------------------------------------------
# The admin model: cached reads, serialized actions
# --------------------------------------------------------------------------
class Admin:
    def __init__(self, dev=False):
        self.dev = dev
        self._lock = threading.Lock()  # one action at a time
        self._cache_lock = threading.Lock()
        self._updates = None  # (time, packages, kept)
        self._services = None  # (time, list)
        self._last_action = 0.0
        self._dev_job = None

    def services(self):
        cached = self._services
        if cached and time.time() - cached[0] < SERVICES_CACHE_S:
            return cached[1]
        out = parse_services(
            run(["/usr/bin/systemctl", "list-units", "--type=service", "--all", "--output=json", "--no-pager"]),
            run(["/usr/bin/systemctl", "list-unit-files", "--type=service", "--output=json", "--no-pager"]))
        self._services = (time.time(), out)
        return out

    def updates(self, fresh=False):
        with self._cache_lock:
            if fresh or not self._updates or time.time() - self._updates[0] > UPDATES_CACHE_S:
                out = run(["/usr/bin/apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade", "--with-new-pkgs"],
                          timeout=60)
                self._updates = (time.time(), *parse_updates(out))
            t, pkgs, kept = self._updates
        return {"packages": pkgs, "kept_back": kept, "checked": t, "last_refresh": last_refresh(),
                "reboot_required": reboot_required()}

    def job(self):
        job = self._dev_job if self.dev else latest_job()
        if not job:
            return None
        if not self.dev:
            log = run(["/usr/bin/journalctl", "--no-pager", "-o", "cat", "-n", str(JOB_LOG_LINES),
                       "-u", f"{policy.JOB_PREFIX}{job['id']}.service"])
            job = {**job, "log": log.splitlines()[-JOB_LOG_LINES:]}
        return job

    def overview(self):
        rel, services = os_release(), self.services()
        upd = self.updates()
        auto = run(["/usr/bin/systemctl", "is-enabled", "apt-daily-upgrade.timer"]).strip()
        return {
            "hostname": os.uname().nodename, "os": rel.get("PRETTY_NAME") or "Linux",
            "kernel": os.uname().release, "uptime_s": uptime_s(),
            "failed": [s["name"] for s in services if s["active"] == "failed"],
            "services": {"running": sum(s["active"] == "active" for s in services), "total": len(services)},
            "updates": {"count": len(upd["packages"]), "security": sum(p["security"] for p in upd["packages"]),
                        "last_refresh": upd["last_refresh"]},
            "reboot_required": upd["reboot_required"], "auto_updates": auto == "enabled",
            "job": self.job(), "dev": self.dev,
        }

    def act(self, body):
        """Validate an action request, then hand it to the root helper. -> (ok, message, extra)."""
        action = body.get("action") if isinstance(body, dict) else None
        if action not in ACTIONS:
            return False, "unknown action", {}
        args = [action]
        if action == "unit":
            verb, unit = body.get("verb"), body.get("unit")
            if verb not in policy.allowed_verbs(unit):
                return False, "that action isn't allowed on that unit", {}
            args = ["unit", verb, unit]
        if not self._lock.acquire(blocking=False):
            return False, "another action is still running", {}
        try:
            wait = self._last_action + ACTION_COOLDOWN_S - time.time()
            if wait > 0:
                return False, f"wait {int(wait) + 1} s between actions", {}
            self._last_action = time.time()
            result = self._dev_result(args) if self.dev else self._helper(args)
            self._services = None
            if action in ("refresh", "upgrade"):
                with self._cache_lock:
                    self._updates = None
            return bool(result.get("ok")), str(result.get("message", "")), {
                k: v for k, v in result.items() if k in ("job", "unit")}
        finally:
            self._lock.release()

    def _helper(self, args):
        try:
            r = subprocess.run([SUDO, "-n", HELPER, *args], capture_output=True, text=True, timeout=120,
                               check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})
        except subprocess.TimeoutExpired:
            return {"ok": False, "message": "the helper didn't answer in 120 s"}
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "message": (r.stderr or "no answer from the helper").strip()[:300]}

    def _dev_result(self, args):
        """--dev: nothing changes; say what would have run."""
        if args[0] in ("refresh", "upgrade"):
            job_id = time.strftime("%Y%m%d-%H%M%S")
            self._dev_job = {"id": job_id, "kind": args[0], "state": "done", "started": time.time(),
                             "finished": time.time(), "exit_code": 0,
                             "log": [f"(dev) would run: apt-get {'update' if args[0] == 'refresh' else 'upgrade'}"]}
            return {"ok": True, "message": f"(dev) apt {args[0]} simulated", "job": job_id}
        return {"ok": True, "message": "(dev) would run: xeon-admin-helper " + " ".join(args)}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Config:
    def __init__(self, hosts, origins, users, dev=False, peer_uids=frozenset({0})):
        self.hosts = frozenset(LOCAL_HOSTS | {h.strip().lower().rstrip(".") for h in hosts if h.strip()})
        self.origins = frozenset(filter(None, (normalize_origin(o) for o in origins)))
        self.users = frozenset(u.strip() for u in users if u.strip())
        self.dev = dev
        self.peer_uids = frozenset(peer_uids)


def refusal(headers, uid, cfg):
    """Why this request may not use the API, or None if it may."""
    if not cfg.dev and uid not in cfg.peer_uids:
        return "not proxied by tailscaled"
    if normalize_origin(headers.get("Origin")) not in cfg.origins:
        return "origin not allowed"
    who = headers.get("Tailscale-User-Login")
    if who not in cfg.users and not (cfg.dev and who is None):
        return "Tailscale login not allowed"
    if not host_allowed(headers.get("Host"), cfg.hosts):
        return "forbidden host (see --allow-host)"
    return None


def make_handler(admin, cfg):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *a):
            pass

        def _send(self, code, obj, extra=()):
            body = json.dumps(obj).encode()
            self.send_response(code)
            origin = normalize_origin(self.headers.get("Origin"))
            if origin in cfg.origins:  # only ever echo an allowed origin
                self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _gate(self):
            why = refusal(self.headers, peer_uid(self.connection), cfg)
            if why:
                print(f"admin: refused ({why}) origin={self.headers.get('Origin')!r} "
                      f"login={self.headers.get('Tailscale-User-Login')!r}", flush=True)
                self._send(403, {"ok": False, "message": why})
            return why is None

        def do_OPTIONS(self):  # CORS preflight
            if self._gate():
                self._send(200, {}, (
                    ("Access-Control-Allow-Methods", "GET, POST"),
                    ("Access-Control-Allow-Headers", "Content-Type, X-Xeon-Admin"),
                    ("Access-Control-Max-Age", "600")))

        def _marked(self):
            if self.headers.get("X-Xeon-Admin") != "1":
                self._send(403, {"ok": False, "message": "missing X-Xeon-Admin header"})
                return False
            return True

        def do_GET(self):
            if not self._gate() or not self._marked():
                return
            url = urlsplit(self.path)
            try:
                if url.path == "/api/overview":
                    self._send(200, admin.overview())
                elif url.path == "/api/services":
                    self._send(200, {"services": admin.services()})
                elif url.path == "/api/updates":
                    self._send(200, admin.updates())
                elif url.path == "/api/logs":
                    argv = journal_args(parse_qs(url.query))
                    self._send(200, {"entries": parse_journal(run(argv, timeout=30))})
                elif url.path == "/api/job":
                    self._send(200, {"job": admin.job()})
                else:
                    self._send(404, {"ok": False, "message": "not found"})
            except ValueError as e:
                self._send(400, {"ok": False, "message": str(e)})
            except subprocess.TimeoutExpired:
                self._send(504, {"ok": False, "message": "the system took too long to answer"})

        def do_POST(self):
            if not self._gate() or not self._marked():
                return
            if urlsplit(self.path).path != "/api/action":
                self._send(404, {"ok": False, "message": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not self.headers.get("Content-Type", "").startswith("application/json") or not 0 < length <= MAX_BODY:
                self._send(400, {"ok": False, "message": "expected a small JSON body"})
                return
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                body = None
            who = self.headers.get("Tailscale-User-Login") or "local (--dev)"
            ok, message, extra = admin.act(body)
            what = " ".join(str(body.get(k)) for k in ("action", "verb", "unit") if isinstance(body, dict) and body.get(k))
            print(f"admin: {who} asked for {what or '?'} -> {'ok' if ok else 'refused/failed'}: {message}", flush=True)
            self._send(200 if ok else 409, {"ok": ok, "message": message, **extra})

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description="Admin API for the xeon dashboard's System tab (Unix socket only)")
    ap.add_argument("--listen", metavar="PATH", help="Unix socket, e.g. /run/xeon-admin/admin.sock")
    ap.add_argument("--port", type=int, help="with --dev only: TCP port on 127.0.0.1")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME")
    ap.add_argument("--allow-origin", action="append", default=[], metavar="URL",
                    help="the dashboard page, e.g. https://rom-jetson.<tailnet>.ts.net:8443 (repeatable)")
    ap.add_argument("--allow-user", action="append", default=[], metavar="LOGIN",
                    help="Tailscale login allowed to use the API (repeatable)")
    ap.add_argument("--dev", action="store_true",
                    help="testing only: TCP, no root-peer or login checks, changes are simulated")
    args = ap.parse_args(argv)
    cfg = Config(args.allow_host, args.allow_origin, args.allow_user, args.dev)
    if not cfg.origins:
        ap.error("--allow-origin is required (the dashboard's address)")
    admin = Admin(dev=args.dev)
    if args.dev:
        if os.environ.get("INVOCATION_ID"):
            ap.error("--dev turns off the security checks; it can't run as a service")
        if args.port is None or args.listen:
            ap.error("--dev listens on TCP: give --port, not --listen")
        print("xeon_admin: --dev: TCP, NO root-peer or login checks, changes simulated. Testing only.", flush=True)
        server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(admin, cfg))
        server.daemon_threads = True
        where = f"http://127.0.0.1:{server.server_address[1]}"
    else:
        if not args.listen or args.port is not None:
            ap.error("give --listen PATH (TCP --port is only for --dev)")
        if not cfg.users:
            ap.error("--allow-user is required (your Tailscale login)")
        server = unix_server(args.listen, make_handler(admin, cfg))
        where = f"unix:{args.listen}"
    print(f"xeon_admin listening on {where}", flush=True)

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
        print("xeon_admin stopped.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
