"""Shared state, constants and POST-code helpers for Xeon BMC."""

import json
import threading
import time
from collections import deque

HISTORY_SECONDS = 600  # keep 10 minutes of temperature / power history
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
            "host": None,  # xeon_agent.py snapshot (CPU/RAM/disk/net use), None when unreachable
            "host_error": None,
            "controls": {"enabled": False, "actions": {}, "destructive": []},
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

    def set(self, key, value):
        """Replace a top-level key outright (update() merges dicts)."""
        with self.lock:
            self.data[key] = value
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

