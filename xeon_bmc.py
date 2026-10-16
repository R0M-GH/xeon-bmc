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
import math
import os
import random
import re
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import ipmi_source

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_SECONDS = 600  # keep 10 minutes of temperature / power history
EVENT_LIMIT = 12  # events kept in the state object
LOG_FETCH_LIMIT = 30  # max log entries fetched one by one per slow poll
LOGIN_RETRY_SECONDS = 60  # retry session login at most this often
# Host headers always accepted. Anything else (DNS rebinding) gets a 403.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# systemd LoadCredential= name for the password (see deploy/xeon-bmc.service)
CREDENTIAL_NAME = "bmc-password"

# X11 dual-socket "2-1-1" layout: 8 slots per CPU. Order = physical grouping
# by memory controller (iMC0 = A/B/C, iMC1 = D/E/F).
SLOT_ORDER = ["A1", "A2", "B1", "C1", "D1", "D2", "E1", "F1"]


# --------------------------------------------------------------------------
# POST code hints (AMI Aptio + Intel Purley). Approximate stage only.
# --------------------------------------------------------------------------
def post_stage(code):
    """Return a short human hint for a POST code like '0xB2' or 'B2'."""
    if code is None:
        return None
    try:
        v = int(str(code).lower().replace("0x", ""), 16)
    except ValueError:
        return None
    if v == 0x00:
        return "Off or handed off to the OS"
    if 0x01 <= v <= 0x0F:
        return "Early CPU init (SEC)"
    if 0x10 <= v <= 0x2F:
        return "CPU / chipset init (PEI)"
    if 0x30 <= v <= 0x4F:
        return "Post-memory init (PEI)"
    if 0x50 <= v <= 0x5F:
        return "PEI error (often memory)"
    if 0x60 <= v <= 0x8F:
        return "Loading drivers (DXE)"
    if 0x90 <= v <= 0xAF:
        return "Finding boot devices (BDS)"
    if 0xB0 <= v <= 0xBF:
        return "Memory training"
    if 0xC0 <= v <= 0xDF:
        return "Late boot / option ROMs"
    if 0xE0 <= v <= 0xEF:
        return "Resume from sleep (S3)"
    if 0xF0 <= v <= 0xFF:
        return "BIOS recovery"
    return None


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------
class State:
    def __init__(self, mode, host):
        self.lock = threading.Lock()
        self.data = {
            "mode": mode,
            "ts": time.time(),
            "bmc": {"host": host, "firmware": None, "reachable": False, "error": None},
            "system": {},
            "post": {"code": None, "stage": None, "available": False},
            "cpus": [],
            "memory": {"total_gib": None, "slots": []},
            "temps": [],
            "fans": [],
            "power": {"watts": None, "available": False},
            "events": [],
            "history": {"t": [], "cpu1": [], "cpu2": [], "watts": []},
        }
        self._hist = {k: deque() for k in ("t", "cpu1", "cpu2", "watts")}

    def update(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k].update(v)
                else:
                    self.data[k] = v
            self.data["ts"] = time.time()

    def push_history(self, cpu1, cpu2, watts):
        with self.lock:
            now = time.time()
            for key, val in (("t", now), ("cpu1", cpu1), ("cpu2", cpu2), ("watts", watts)):
                self._hist[key].append(val)
            while self._hist["t"] and now - self._hist["t"][0] > HISTORY_SECONDS:
                for d in self._hist.values():
                    d.popleft()
            self.data["history"] = {k: list(v) for k, v in self._hist.items()}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))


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


def fmt_code(code):
    if code is None:
        return None
    c = str(code).strip().upper().replace("0X", "")
    return "0x" + c.zfill(2)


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


def demo_loop(state, interval, stop):
    """Simulated boot: off -> POST codes -> memory training -> OS -> idle/load."""
    rnd = random.Random(42)
    boot = [
        ("0x19", 2), ("0x2B", 2), ("0xB0", 3), ("0xB7", 3), ("0xBF", 2),
        ("0x32", 2), ("0x4F", 2), ("0x60", 2), ("0x79", 2), ("0x92", 3),
        ("0xA0", 2), ("0xAD", 2), ("0x00", 0),
    ]
    slots = []
    for cpu in ("P1", "P2"):
        for s in SLOT_ORDER:
            if s in ("A1", "D1"):
                slots.append({"cpu": cpu, "slot": s, "kind": "dram", "gib": 16, "speed": 2666,
                              "health": "OK", "part": "MTA18ASF2G72PZ-2G9E1"})
            elif s in ("A2", "D2"):
                slots.append({"cpu": cpu, "slot": s, "kind": "pmem", "gib": 128, "speed": 2666,
                              "health": "OK", "part": "NMA1XBD128GQS"})
            else:
                slots.append({"cpu": cpu, "slot": s, "kind": "empty"})
    state.update(
        bmc={"host": "demo", "firmware": "01.74.19", "reachable": True, "error": None},
        cpus=[
            {"socket": "CPU1", "model": "Intel(R) Xeon(R) Gold 6252 CPU @ 2.10GHz",
             "cores": 24, "threads": 48, "max_mhz": 3700, "health": "OK"},
            {"socket": "CPU2", "model": "Intel(R) Xeon(R) Gold 6252 CPU @ 2.10GHz",
             "cores": 24, "threads": 48, "max_mhz": 3700, "health": "OK"},
        ],
        memory={"total_gib": 64, "slots": slots},
    )
    t0 = time.time()
    phase_start = t0
    idx = -1  # -1 = powered off
    base_events = [
        {"time": "2026-10-12T17:20:04", "severity": "OK", "message": "Chassis intrusion cleared"},
        {"time": "2026-10-12T17:18:51", "severity": "Warning",
         "message": "FAN3 lower critical: going low (150 RPM)"},
        {"time": "2026-10-12T17:18:40", "severity": "OK", "message": "BMC firmware 01.74.19 started"},
    ]
    events = list(base_events)
    c1 = c2 = 31.0
    while not stop.is_set():
        now = time.time()
        el = now - phase_start
        if idx == -1 and el > 4:
            idx, phase_start = 0, now
            events.insert(0, {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "severity": "OK",
                              "message": "Power on via front panel button"})
        elif 0 <= idx < len(boot) - 1 and el > boot[idx][1]:
            idx, phase_start = idx + 1, now
            if boot[idx][0] == "0x00":
                events.insert(0, {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "severity": "OK",
                                  "message": "OS boot: Debian GNU/Linux 13 (trixie)"})
        powered = idx >= 0
        os_up = idx == len(boot) - 1
        code = boot[idx][0] if powered else None
        load = 0.5 + 0.5 * math.sin((now - t0) / 25) if os_up else (0.35 if powered else 0)
        target1 = 31 + (9 + 30 * load if powered else 0)
        target2 = 31 + (7 + 28 * load if powered else 0)
        c1 += (target1 - c1) * 0.18 + rnd.uniform(-0.4, 0.4)
        c2 += (target2 - c2) * 0.18 + rnd.uniform(-0.4, 0.4)
        watts = round(95 + 230 * load + rnd.uniform(-6, 6)) if powered else 9
        fan = lambda base: round(base + (900 * load if powered else 0) + rnd.uniform(-25, 25)) if powered else 0
        temps = [
            {"name": "CPU1 Temp", "c": round(c1), "warn": 85, "crit": 90, "health": "OK"},
            {"name": "CPU2 Temp", "c": round(c2), "warn": 85, "crit": 90, "health": "OK"},
            {"name": "System Temp", "c": round(28 + 6 * load), "warn": 80, "crit": 85, "health": "OK"},
            {"name": "PCH Temp", "c": round(41 + 8 * load), "warn": 90, "crit": 95, "health": "OK"},
            {"name": "Peripheral Temp", "c": round(33 + 5 * load), "warn": 80, "crit": 85, "health": "OK"},
        ]
        fans = [
            {"name": "FAN1", "rpm": fan(700), "health": "OK"},
            {"name": "FAN2", "rpm": fan(680), "health": "OK"},
            {"name": "FAN3", "rpm": fan(560), "health": "OK"},
            {"name": "FAN4", "rpm": fan(1250), "health": "OK"},
            {"name": "FANA", "rpm": fan(1300), "health": "OK"},
        ]
        state.update(
            system={"manufacturer": "Supermicro", "model": "X11DAi-N", "bios": "4.7",
                    "power": "On" if powered else "Off", "health": "OK",
                    "hostname": "xeon", "cpu_count": 2, "memory_gib": 64,
                    "boot_progress": "OSRunning" if os_up else ("SystemHardwareInitializationComplete" if powered else None)},
            temps=temps, fans=fans,
            power={"watts": watts, "available": True},
            post={"code": code, "stage": post_stage(code) if powered else "Powered off", "available": True},
            events=events[:12],
        )
        state.push_history(round(c1, 1), round(c2, 1), watts)
        stop.wait(min(interval, 1.0))


# --------------------------------------------------------------------------
# Local web server (127.0.0.1 only)
# --------------------------------------------------------------------------
def host_allowed(host_header, allowed):
    """Accept only local or explicitly allowed Host names. Binding to
    127.0.0.1 alone does not stop DNS rebinding from a malicious web page."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    port = ""
    if h.startswith("["):  # "[::1]:8765"
        h, _, rest = h[1:].partition("]")
        if rest and not rest.startswith(":"):
            return False
        port = rest[1:]
    elif h.count(":") == 1:  # "name:8765"
        h, port = h.split(":", 1)
    if port and not port.isdigit():
        return False
    return h.rstrip(".") in allowed


def make_handler(state, allowed_hosts=frozenset(LOCAL_HOSTS)):
    page_path = os.path.join(HERE, "index.html")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not host_allowed(self.headers.get("Host"), allowed_hosts):
                self._send(403, b"forbidden host (see --allow-host)", "text/plain")
                return
            path = urlsplit(self.path).path  # ignore ?demo and other queries
            if path in ("/", "/index.html"):
                with open(page_path, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send(200, json.dumps(state.snapshot()).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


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
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    allowed_hosts = frozenset(LOCAL_HOSTS | {h.strip().lower().rstrip(".")
                                             for h in args.allow_host if h.strip()})

    if not args.demo and not args.host:
        ap.error("--host is required (or use --demo)")
    if args.check and args.source == "ipmi":
        sys.exit(ipmi_source.run_check(make_ipmi(args)))
    if args.check:
        pw = read_password(args.user, args.host, args.password_file)
        sys.exit(run_check(Redfish(args.host, args.user, pw, ca_cert=args.ca_cert), args.user))

    state = State("demo" if args.demo else "live", "demo" if args.demo else args.host)
    stop = threading.Event()
    rf = ipmi = None

    if args.demo:
        worker = threading.Thread(target=demo_loop, args=(state, args.interval, stop), daemon=True)
    elif args.source == "ipmi":
        ipmi = make_ipmi(args)
        worker = threading.Thread(target=ipmi_source.ipmi_loop, daemon=True, args=(
            state, ipmi, load_host_info(args.host_info), SLOT_ORDER, args.interval, stop,
            EVENT_LIMIT, LOGIN_RETRY_SECONDS))
    else:
        pw = read_password(args.user, args.host, args.password_file)
        rf = Redfish(args.host, args.user, pw, ca_cert=args.ca_cert)
        if not args.ca_cert:
            print("Note: skipping TLS certificate checks for the BMC (self-signed). LAN/VPN only.")
        worker = threading.Thread(target=live_loop, args=(state, rf, args.interval, stop), daemon=True)
    worker.start()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state, allowed_hosts))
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
