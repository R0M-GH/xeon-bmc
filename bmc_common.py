"""Shared state, constants and POST-code helpers for Xeon BMC."""

import json
import math
import threading
import time
from collections import deque

HISTORY_SECONDS = 600  # keep 10 minutes of temperature / power / load history
LONG_BUCKET_S = 60  # the long history keeps one average per minute...
LONG_HISTORY_SECONDS = 86400  # ...for a day (resets when the dashboard restarts)
HISTORY_KEYS = ("t", "cpu1", "cpu2", "watts", "load1", "load2")
LONG_KEYS = ("cpu1", "cpu2", "load1", "load2")
EVENT_LIMIT = 12  # events kept in the state object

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


def fmt_code(code):
    if code is None:
        return None
    c = str(code).strip().upper().replace("0X", "")
    return "0x" + c.zfill(2)


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------
def socket_loads(host):
    """(CPU1 %, CPU2 %) from a host agent snapshot, sockets in id order.
    The agent is a separate machine: anything malformed reads as no data."""
    cpu = host.get("cpu") if isinstance(host, dict) else None
    socks = cpu.get("sockets") if isinstance(cpu, dict) else None
    by_id = {}
    for sock in socks if isinstance(socks, list) else []:
        if not isinstance(sock, dict):
            continue
        sid, pct = sock.get("id"), sock.get("pct")
        # NaN/Infinity would make /api/state invalid JSON for the browser.
        if isinstance(sid, int) and isinstance(pct, (int, float)) and math.isfinite(pct):
            by_id[sid] = float(pct)
    loads = [by_id[i] for i in sorted(by_id)]
    return (loads + [None, None])[0], (loads + [None, None])[1]


def _avg(total, count):
    return round(total / count, 1) if count else None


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
            "history": {k: [] for k in HISTORY_KEYS},
            "host": None,  # xeon_agent.py snapshot (CPU/RAM/disk/net use), None when unreachable
            "host_error": None,
            "controls": {"enabled": False, "actions": {}, "destructive": []},
        }
        self._hist = {k: deque() for k in HISTORY_KEYS}
        self._long = {k: deque() for k in ("t",) + LONG_KEYS}
        self._bucket = None  # the minute being averaged: {"t", "sums", "counts"}

    def update(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k].update(v)
                else:
                    self.data[k] = v
            self.data["ts"] = time.time()

    def set(self, key, value):
        """Replace a top-level key outright (update() merges dicts)."""
        with self.lock:
            self.data[key] = value
            self.data["ts"] = time.time()

    def push_history(self, cpu1, cpu2, watts, loads=None):
        """One sample per BMC poll. Socket load comes from the latest host snapshot
        (--demo passes its own, since it has no agent)."""
        with self.lock:
            now = time.time()
            load1, load2 = loads if loads is not None else socket_loads(self.data.get("host"))
            sample = {"t": now, "cpu1": cpu1, "cpu2": cpu2, "watts": watts, "load1": load1, "load2": load2}
            for key in HISTORY_KEYS:
                self._hist[key].append(sample[key])
            while self._hist["t"] and now - self._hist["t"][0] > HISTORY_SECONDS:
                for d in self._hist.values():
                    d.popleft()
            self.data["history"] = {k: list(v) for k, v in self._hist.items()}
            self._add_to_minute(now, sample)

    def _add_to_minute(self, now, sample):
        start = int(now // LONG_BUCKET_S) * LONG_BUCKET_S
        if self._bucket is not None and self._bucket["t"] != start:
            self._close_minute()
        if self._bucket is None:
            self._bucket = {"t": start, "sums": dict.fromkeys(LONG_KEYS, 0.0), "counts": dict.fromkeys(LONG_KEYS, 0)}
        for key in LONG_KEYS:
            if sample[key] is not None:
                self._bucket["sums"][key] += sample[key]
                self._bucket["counts"][key] += 1

    def _close_minute(self):
        b, hist = self._bucket, self._long
        self._bucket = None
        if hist["t"] and b["t"] - hist["t"][-1] > 2 * LONG_BUCKET_S:  # no samples for a while:
            hist["t"].append(hist["t"][-1] + LONG_BUCKET_S)            # a null point breaks the line
            for key in LONG_KEYS:
                hist[key].append(None)
        hist["t"].append(b["t"])
        for key in LONG_KEYS:
            hist[key].append(_avg(b["sums"][key], b["counts"][key]))
        while hist["t"] and b["t"] - hist["t"][0] > LONG_HISTORY_SECONDS:
            for d in hist.values():
                d.popleft()

    def long_history(self):
        """Per-minute averages for the last day (finished minutes only)."""
        with self.lock:
            return {**{k: list(v) for k, v in self._long.items()}, "bucket_s": LONG_BUCKET_S}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

