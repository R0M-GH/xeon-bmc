#!/usr/bin/env python3
"""
Xeon BMC: a read-only live dashboard for a Supermicro BMC (Redfish).

Runs a tiny local web server on YOUR laptop that talks to the server's BMC
and serves a dashboard page. Nothing here can power the machine on or off,
change settings, or clear logs. It only reads.

Usage
-----
  Live (BMC on your network):
      python3 xeon_bmc.py --host 192.168.137.50 --user dashboard
      (you'll be asked for the BMC password; it is never saved)

  Demo (no BMC needed, simulates a full boot, good for testing / B-roll):
      python3 xeon_bmc.py --demo

  Then open  http://127.0.0.1:8765  in a browser.

Options
-------
  --host HOST        BMC IP or hostname
  --user USER        BMC username (Supermicro default: ADMIN)
  --port PORT        local port for the dashboard (default 8765)
  --interval SEC     fast poll interval (default 3)
  --ca-cert FILE     verify the BMC's TLS certificate against this file.
                     Without it, certificate checks are skipped for the BMC
                     only, because Supermicro BMCs ship a self-signed cert.
                     Only use that on your own LAN or over a VPN.
  --allow-host NAME  also accept this Host header (e.g. the Tailscale serve
                     name). Repeatable. Other names get a 403.
  --demo             simulated data, no BMC needed

Password: a systemd credential named "bmc-password" (see deploy/), the
BMC_PASSWORD environment variable, or the prompt. Use a read-only BMC user.

Safety
------
  * The dashboard only listens on 127.0.0.1 (this computer). Do not change that,
    and never expose the BMC itself to the internet.
  * Read-only: only HTTP GETs to the BMC, plus Redfish session login/logout.
    The default --source ipmi only runs ipmitool reads (sdr, sensor, sel
    elist, chassis status, mc info, fru print); see ipmi_source.py.

Standard library only. Python 3.8+.
"""

import argparse
import base64
import getpass
import json
import os
import re
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import agent_client
import alerts
import ipmi_source
import push
from admin_client import AdminClient
from bmc_common import EVENT_LIMIT, SLOT_ORDER, State, fmt_code, post_stage  # noqa: F401
from demo_source import DemoControls, demo_loop
from web import LOCAL_HOSTS, admin_origin, host_allowed, make_handler, term_origin  # noqa: F401

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FETCH_LIMIT = 30  # max log entries fetched one by one per slow poll
LOGIN_RETRY_SECONDS = 60  # retry session login at most this often
# systemd LoadCredential= name for the password (see deploy/xeon-bmc.service)
CREDENTIAL_NAME = "bmc-password"
ALERTS_EVERY_S = 15  # how often the alert rules look at the state
ADMIN_OVERVIEW_EVERY_S = 60  # how often they ask the xeon about services and updates


# --------------------------------------------------------------------------
# Redfish client (read-only)
# --------------------------------------------------------------------------
class Redfish:
    def __init__(self, host, user, password, ca_cert=None, timeout=8):
        self.base = "https://" + host
        self.user = user
        self.password = password
        self.timeout = timeout
        self.token = None
        self.session_uri = None
        self.last_login = 0.0
        self.login_error = None
        if ca_cert:
            self.ctx = ssl.create_default_context(cafile=ca_cert)
        else:
            # Supermicro BMCs use a self-signed certificate. Skip verification
            # for this one host only. Use on a trusted LAN / VPN only.
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def _request(self, method, path, body=None, auth=True):
        url = path if path.startswith("http") else self.base + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            if self.token:
                req.add_header("X-Auth-Token", self.token)
            else:
                cred = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
                req.add_header("Authorization", "Basic " + cred)
        return urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx)

    def login_due(self):
        """True when there is no session and the last attempt is old enough."""
        return self.token is None and time.time() - self.last_login >= LOGIN_RETRY_SECONDS

    def login(self):
        self.last_login = time.time()
        try:
            resp = self._request(
                "POST",
                "/redfish/v1/SessionService/Sessions",
                {"UserName": self.user, "Password": self.password},
                auth=False,
            )
            self.token = resp.headers.get("X-Auth-Token")
            self.session_uri = resp.headers.get("Location")
            resp.read()
            self.login_error = None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise PermissionError("BMC rejected the username or password") from None
            # Some firmware disables sessions: fall back to basic auth.
            self.token = None
            self.login_error = f"HTTP {e.code}"

    def logout(self):
        if self.token and self.session_uri:
            try:
                self._request("DELETE", self.session_uri).read()
            except Exception:
                pass
        self.token = None

    def get(self, path):
        try:
            with self._request("GET", path) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 401 and self.token:
                self.token = None
                self.login()
                with self._request("GET", path) as r:
                    return json.loads(r.read().decode("utf-8", "replace"))
            raise

    def try_get(self, path):
        try:
            return self.get(path), None
        except urllib.error.HTTPError as e:
            return None, f"HTTP {e.code}"
        except Exception as e:  # network, JSON
            return None, type(e).__name__

    def members(self, path, limit=None):
        """Expand a collection. Members already inline are used as-is; with
        `limit`, only the last `limit` linked members are fetched (Redfish log
        collections list oldest first)."""
        coll, err = self.try_get(path)
        if not coll:
            return [], err
        refs = coll.get("Members", [])
        if limit is not None:
            refs = refs[-limit:]
        out = []
        for m in refs:
            if any(not k.startswith("@odata") for k in m):  # inline object, not just a link
                out.append(m)
                continue
            uri = m.get("@odata.id")
            if uri:
                item, _ = self.try_get(uri)
                if item:
                    out.append(item)
        return out, None


# --------------------------------------------------------------------------
# Normalizers: Redfish JSON -> dashboard state
# --------------------------------------------------------------------------
def health_of(obj):
    st = (obj or {}).get("Status") or {}
    return st.get("HealthRollup") or st.get("Health") or None


def norm_system(sysj):
    if not sysj:
        return {}
    ps = sysj.get("ProcessorSummary") or {}
    ms = sysj.get("MemorySummary") or {}
    return {
        "manufacturer": sysj.get("Manufacturer"),
        "model": sysj.get("Model"),
        "bios": sysj.get("BiosVersion"),
        "power": sysj.get("PowerState"),
        "health": health_of(sysj),
        "hostname": sysj.get("HostName"),
        "cpu_count": ps.get("Count"),
        "cpu_model": ps.get("Model"),
        "memory_gib": ms.get("TotalSystemMemoryGiB"),
        "boot_progress": ((sysj.get("BootProgress") or {}).get("LastState")),
    }


def norm_cpus(items):
    cpus = []
    for p in items:
        if (p.get("Status") or {}).get("State") == "Absent":
            continue
        cpus.append({
            "socket": p.get("Socket") or p.get("Id") or p.get("Name"),
            "model": (p.get("Model") or "").strip() or None,
            "cores": p.get("TotalCores"),
            "threads": p.get("TotalThreads"),
            "max_mhz": p.get("MaxSpeedMHz"),
            "health": health_of(p),
        })
    return cpus


def slot_name(dev):
    """Turn 'P1-DIMMA1' / 'P1_DIMMA1' / 'CPU1_DIMM_A1' into ('P1', 'A1')."""
    s = (dev.get("DeviceLocator") or dev.get("Name") or dev.get("Id") or "").upper()
    m = re.search(r"(?:P|CPU)\s*([12])\D*DIMM[\W_]*([A-F])[\W_]*([12])", s)
    if not m:
        return None, None
    return "P" + m.group(1), m.group(2) + m.group(3)


def is_pmem(dev):
    blob = json.dumps({k: dev.get(k) for k in (
        "MemoryType", "MemoryMedia", "MemoryDeviceType", "Model", "PartNumber", "Name")}).lower()
    return any(t in blob for t in ("optane", "3dxpoint", "intel3dxpoint", "dcpmm", "pmem", "nma1"))


def norm_memory(items):
    found = {}
    total = 0.0
    for d in items:
        cpu, slot = slot_name(d)
        state = (d.get("Status") or {}).get("State")
        cap = d.get("CapacityMiB") or 0
        if cpu is None:
            continue
        present = state not in ("Absent",) and cap > 0
        kind = "empty"
        if present:
            kind = "pmem" if is_pmem(d) else "dram"
            if kind == "dram":
                total += cap / 1024
        health = health_of(d)
        if state in ("Disabled", "UnavailableOffline") or (present and health and health != "OK"):
            kind = "fault"
        found[(cpu, slot)] = {
            "cpu": cpu, "slot": slot, "kind": kind,
            "gib": round(cap / 1024) if cap else None,
            "speed": d.get("OperatingSpeedMhz"),
            "health": health, "state": state,
            "part": (d.get("PartNumber") or "").strip() or None,
        }
    slots = []
    for cpu in ("P1", "P2"):
        for s in SLOT_ORDER:
            slots.append(found.get((cpu, s), {"cpu": cpu, "slot": s, "kind": "empty"}))
    return {"total_gib": round(total) if total else None, "slots": slots}


def norm_thermal(th):
    temps, fans = [], []
    for t in (th or {}).get("Temperatures", []):
        val = t.get("ReadingCelsius")
        if val is None:
            continue
        temps.append({
            "name": t.get("Name") or t.get("MemberId"),
            "c": val,
            "warn": t.get("UpperThresholdNonCritical"),
            "crit": t.get("UpperThresholdCritical"),
            "health": health_of(t),
        })
    for f in (th or {}).get("Fans", []):
        rpm = f.get("Reading")
        if rpm is None:
            continue
        fans.append({
            "name": f.get("Name") or f.get("FanName") or f.get("MemberId"),
            "rpm": rpm,
            "health": health_of(f),
        })
    return temps, fans


def cpu_temps(temps):
    c1 = c2 = None
    for t in temps:
        n = (t["name"] or "").lower()
        if "cpu1" in n.replace(" ", "") and c1 is None:
            c1 = t["c"]
        elif "cpu2" in n.replace(" ", "") and c2 is None:
            c2 = t["c"]
    return c1, c2


def norm_power(pw):
    for pc in (pw or {}).get("PowerControl", []):
        w = pc.get("PowerConsumedWatts")
        if w:
            return {"watts": w, "available": True}
    return {"watts": None, "available": False}


def norm_snooping(sn):
    """Supermicro OEM /Managers/1/Snooping. Field names vary by firmware."""
    if not sn:
        return None
    for key in ("PostCode", "POSTCode", "Code", "SnoopingCode", "Value"):
        if key in sn and sn[key] not in (None, ""):
            return str(sn[key])
    for v in sn.values():
        if isinstance(v, str) and re.fullmatch(r"(0x)?[0-9A-Fa-f]{2}", v.strip()):
            return v.strip()
    return None


def norm_events(items, limit=EVENT_LIMIT):
    ev = []
    for e in items:
        ev.append({
            "time": e.get("Created") or e.get("EventTimestamp"),
            "severity": e.get("Severity") or e.get("EntryType"),
            "message": e.get("Message") or e.get("Name") or "",
        })
    ev.sort(key=lambda x: x["time"] or "", reverse=True)
    return ev[:limit]


# --------------------------------------------------------------------------
# Pollers
# --------------------------------------------------------------------------
def live_loop(state, rf, interval, stop):
    tick = 0
    while not stop.is_set():
        try:
            if rf.login_due():
                rf.login()
            if tick % 10 == 0:  # slow: inventory, logs, manager
                mgr, _ = rf.try_get("/redfish/v1/Managers/1")
                cpus, _ = rf.members("/redfish/v1/Systems/1/Processors")
                mem, _ = rf.members("/redfish/v1/Systems/1/Memory")
                logs, _ = rf.members("/redfish/v1/Managers/1/LogServices/Log1/Entries",
                                     limit=LOG_FETCH_LIMIT)
                state.update(
                    bmc={"firmware": (mgr or {}).get("FirmwareVersion")},
                    cpus=norm_cpus(cpus),
                    memory=norm_memory(mem),
                    events=norm_events(logs),
                )
            sysj, err = rf.try_get("/redfish/v1/Systems/1")
            th, _ = rf.try_get("/redfish/v1/Chassis/1/Thermal")
            pw, _ = rf.try_get("/redfish/v1/Chassis/1/Power")
            sn, snerr = rf.try_get("/redfish/v1/Managers/1/Snooping")
            system = norm_system(sysj)
            temps, fans = norm_thermal(th)
            power = norm_power(pw)
            code = fmt_code(norm_snooping(sn))
            c1, c2 = cpu_temps(temps)
            auth_failed = err == "HTTP 401"
            if auth_failed:
                err = "BMC rejected the username or password (HTTP 401)"
            state.update(
                bmc={"reachable": sysj is not None, "error": err},
                system=system, temps=temps, fans=fans, power=power,
                post={"code": code, "stage": post_stage(code), "available": sn is not None},
            )
            state.push_history(c1, c2, power["watts"])
            if auth_failed:  # don't hammer the BMC with bad logins (lockout, audit log)
                stop.wait(LOGIN_RETRY_SECONDS)
        except PermissionError as e:
            state.update(bmc={"reachable": False, "error": str(e)})
            stop.wait(LOGIN_RETRY_SECONDS)
        except Exception as e:
            state.update(bmc={"reachable": False, "error": type(e).__name__ + ": " + str(e)[:120]})
        tick += 1
        stop.wait(interval)


CHECK_PATHS = [
    "/redfish/v1/Systems/1",
    "/redfish/v1/Systems/1/Processors",
    "/redfish/v1/Systems/1/Memory",
    "/redfish/v1/Chassis/1/Thermal",
    "/redfish/v1/Chassis/1/Power",
    "/redfish/v1/Managers/1",
    "/redfish/v1/Managers/1/LogServices/Log1/Entries",
    "/redfish/v1/Managers/1/Snooping",
]


def redfish_error(e):
    """Short message from a Redfish error body. Never includes credentials."""
    try:
        err = json.loads(e.read().decode("utf-8", "replace")).get("error", {})
        info = err.get("@Message.ExtendedInfo") or [{}]
        return (info[0].get("Message") or err.get("message") or "")[:100]
    except Exception:
        return ""


def run_check(rf, user):
    """Print the HTTP status of every endpoint the dashboard uses, then exit."""
    try:
        rf.login()
    except PermissionError as e:
        print(f"login: {e}")
        return 1
    print("login: " + ("session OK" if rf.token else f"no session ({rf.login_error}), using basic auth"))
    accounts, err = rf.members("/redfish/v1/AccountService/Accounts")
    role = next((a.get("RoleId") for a in accounts if a.get("UserName") == user), None)
    print(f"account role: {role or 'unknown (' + str(err or 'not visible') + ')'}")
    for path in CHECK_PATHS:
        try:
            with rf._request("GET", path) as r:
                print(f"{r.status}  {path}")
        except urllib.error.HTTPError as e:
            print(f"{e.code}  {path}  {redfish_error(e)}")
        except Exception as e:
            print(f"ERR  {path}  {type(e).__name__}")
    rf.logout()
    return 0


def read_password(user, host, password_file=None):
    """Password from --password-file, a systemd credential, BMC_PASSWORD, or a
    prompt. Never saved."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    paths = [password_file] if password_file else []
    if cred_dir:
        paths.append(os.path.join(cred_dir, CREDENTIAL_NAME))
    for path in paths:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                pw = f.read().rstrip("\r\n")
            if pw:
                return pw
    pw = os.environ.get("BMC_PASSWORD")
    if pw:
        return pw
    if not sys.stdin.isatty():
        sys.exit(f"No BMC password: set BMC_PASSWORD or the '{CREDENTIAL_NAME}' systemd credential.")
    return getpass.getpass(f"BMC password for {user}@{host}: ")


def password_path(password_file):
    """A non-empty file ipmitool can read the password from (never put it in argv)."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    candidates = ([password_file] if password_file else []) + \
                 ([os.path.join(cred_dir, CREDENTIAL_NAME)] if cred_dir else [])
    return next((p for p in candidates if os.path.exists(p) and os.path.getsize(p) > 0), None)


def make_ipmi(args):
    path = password_path(args.password_file)
    pw = None if path else read_password(args.user, args.host)
    return ipmi_source.Ipmi(args.host, args.user, password=pw, password_file=path)


def load_host_info(path):
    """Static facts IPMI can't report (CPU model, DIMM sizes). Optional."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        sys.exit(f"Can't read {path}: {e}")


def alerts_loop(state, rules, pusher, admin, stop):
    """Look at the state every ALERTS_EVERY_S and push whatever is new."""
    last_overview = 0.0
    while not stop.wait(ALERTS_EVERY_S):
        try:
            overview = None
            if admin and time.time() - last_overview >= ADMIN_OVERVIEW_EVERY_S:
                last_overview = time.time()
                overview = admin.overview()
            for a in rules.check(state.snapshot(), overview):
                print(f"alert: {a['title']}", flush=True)
                pusher.notify(a["title"], a["body"], a["tag"], a["url"], a["urgency"])
        except Exception as e:  # nothing may end alerts for good
            print(f"alerts: {type(e).__name__}: {e}", flush=True)


def make_pusher(args, ap):
    """Alerts need a place to keep keys and devices, and the crypto library."""
    if not args.state_dir:
        return None
    if not push.HAVE_CRYPTO:
        print("Alerts off: python3-cryptography isn't installed (sudo apt install python3-cryptography)", flush=True)
        return None
    try:
        # The contact push services see; Apple wants an https URL or a mailto: address.
        return push.Pusher(args.state_dir, args.public_url or "mailto:xeon-bmc@example.com")
    except OSError as e:
        ap.error(f"--state-dir: {e}")
    except ValueError as e:  # an unreadable vapid.pem: run without alerts rather than not at all
        print(f"Alerts off: {args.state_dir}/vapid.pem is unreadable ({e}); delete it to make a new one",
              flush=True)
        return None


def control_users(args):
    """Who may run controls. --demo without --control-user allows local, header-less
    requests (fake controls, nothing real to break)."""
    if args.control_user:
        return frozenset(args.control_user)
    return frozenset({None}) if args.demo else frozenset()


def main():
    ap = argparse.ArgumentParser(description="Read-only Supermicro BMC dashboard")
    ap.add_argument("--host")
    ap.add_argument("--user", default="ADMIN")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--ca-cert")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="extra Host name to accept, e.g. the Tailscale serve name (repeatable)")
    ap.add_argument("--password-file", metavar="PATH",
                    help="read the BMC password from this file (e.g. /etc/xeon-bmc/bmc-password)")
    ap.add_argument("--check", action="store_true",
                    help="log in, print whether each BMC read works for this account, and exit")
    ap.add_argument("--source", choices=("ipmi", "redfish"), default="ipmi",
                    help="ipmi (default; free, works with a read-only user) or redfish "
                         "(needs Supermicro's DCMS/OOB license on X11)")
    ap.add_argument("--host-info", default=os.path.join(HERE, "host_info.json"), metavar="PATH",
                    help="static CPU / DIMM facts for the ipmi source")
    ap.add_argument("--agent-url", metavar="URL",
                    help="xeon_agent.py endpoint for CPU/RAM/disk/net use, "
                         "e.g. https://xeon.<tailnet>.ts.net:8766/api/host")
    ap.add_argument("--enable-controls", action="store_true",
                    help="allow power / reset / fan-mode buttons (ipmi source; the BMC user "
                         "needs Operator privilege; every action asks for confirmation)")
    ap.add_argument("--control-user", action="append", default=[], metavar="LOGIN",
                    help="Tailscale login allowed to run controls (repeatable). tailscale serve "
                         "sets Tailscale-User-Login; requests without a matching one are refused")
    ap.add_argument("--term-url", metavar="URL",
                    help="the xeon's web terminal (agent/xeon_term.py) for the Terminal tab, "
                         "e.g. wss://xeon.<tailnet>.ts.net:8767/term")
    ap.add_argument("--admin-url", metavar="URL",
                    help="the xeon's admin API (agent/xeon_admin.py) for the System tab, "
                         "e.g. https://xeon.<tailnet>.ts.net:8768")
    ap.add_argument("--cockpit-url", metavar="URL",
                    help="Cockpit on the xeon, for the System tab's links, e.g. https://xeon.<tailnet>.ts.net:9090")
    ap.add_argument("--public-url", metavar="URL",
                    help="this dashboard's own address, e.g. https://rom-jetson.<tailnet>.ts.net:8443: the "
                         "Origin it uses to ask the xeon's admin API about alerts and the unlock")
    ap.add_argument("--state-dir", metavar="PATH",
                    help="where alert keys and devices are kept (e.g. /var/lib/xeon-bmc); alerts are off without it")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    allowed_hosts = frozenset(LOCAL_HOSTS | {h.strip().lower().rstrip(".")
                                             for h in args.allow_host if h.strip()})

    if not args.demo and not args.host:
        ap.error("--host is required (or use --demo)")
    connect_extra = []
    for flag, url, check in (("--term-url", args.term_url, term_origin), ("--admin-url", args.admin_url, admin_origin),
                             ("--cockpit-url", args.cockpit_url, admin_origin)):
        if url:
            try:
                origin = check(url)
            except ValueError as e:
                ap.error(f"{flag}: {e}")
            if flag != "--cockpit-url":  # Cockpit is only linked to, never fetched
                connect_extra.append(origin)
    if args.check and args.source == "ipmi":
        sys.exit(ipmi_source.run_check(make_ipmi(args)))
    if args.check:
        pw = read_password(args.user, args.host, args.password_file)
        sys.exit(run_check(Redfish(args.host, args.user, pw, ca_cert=args.ca_cert), args.user))

    state = State("demo" if args.demo else "live", "demo" if args.demo else args.host)
    stop = threading.Event()
    rf = ipmi = controller = None

    if args.demo:
        worker = threading.Thread(target=demo_loop, args=(state, args.interval, stop), daemon=True)
        if args.enable_controls:
            controller = DemoControls(ipmi_source.controls_state(True)["actions"], ipmi_source.DESTRUCTIVE_ACTIONS,
                                      ipmi_source.RESCUE_ACTIONS)
    elif args.source == "ipmi":
        ipmi = make_ipmi(args)
        worker = threading.Thread(target=ipmi_source.ipmi_loop, daemon=True, args=(
            state, ipmi, load_host_info(args.host_info), SLOT_ORDER, args.interval, stop,
            EVENT_LIMIT, LOGIN_RETRY_SECONDS))
        if args.enable_controls and not args.control_user:
            ap.error("--enable-controls needs at least one --control-user (your Tailscale login)")
        if args.enable_controls:
            controller = ipmi_source.IpmiControls(ipmi)
    else:
        pw = read_password(args.user, args.host, args.password_file)
        rf = Redfish(args.host, args.user, pw, ca_cert=args.ca_cert)
        if not args.ca_cert:
            print("Note: skipping TLS certificate checks for the BMC (self-signed). LAN/VPN only.")
        worker = threading.Thread(target=live_loop, args=(state, rf, args.interval, stop), daemon=True)
    worker.start()
    state.set("controls", ipmi_source.controls_state(controller is not None))
    state.set("term", {"url": args.term_url} if args.term_url else None)
    state.set("admin", {"url": args.admin_url.rstrip("/"), "cockpit": (args.cockpit_url or "").rstrip("/") or None}
              if args.admin_url else None)
    if args.agent_url:
        threading.Thread(target=agent_client.agent_loop, daemon=True,
                         args=(state, args.agent_url, max(args.interval, 2.0), stop)).start()
    admin = None
    if args.admin_url and args.public_url:
        try:
            admin = AdminClient(args.admin_url, admin_origin(args.public_url))
        except ValueError as e:
            ap.error(f"--public-url: {e}")
    elif args.admin_url and controller is not None:
        # Otherwise the power menu would say "needs your password" and not check it.
        ap.error("--admin-url with --enable-controls needs --public-url (this dashboard's own address)")
    elif args.admin_url:
        print("Note: no --public-url, so alerts can't read the xeon's services and updates.", flush=True)
    pusher = make_pusher(args, ap)
    if pusher:
        threading.Thread(target=alerts_loop, daemon=True, args=(state, alerts.Alerts(), pusher, admin, stop)).start()
        print(f"Alerts on: {len(pusher.devices.all())} device(s)", flush=True)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(
        state, allowed_hosts, controller, control_users(args), tuple(connect_extra), pusher=pusher,
        unlock_check=admin.check_grant if admin else None))
    print(f"Xeon BMC running: http://127.0.0.1:{args.port}   (Ctrl+C to quit)")

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)  # systemctl stop: still log out of the BMC
    try:
        server.serve_forever()
    finally:
        stop.set()
        if rf:
            rf.logout()
        if ipmi:
            ipmi.close()
        print("Stopped.")


if __name__ == "__main__":
    main()
