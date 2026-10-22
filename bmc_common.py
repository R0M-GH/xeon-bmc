"""Shared state, constants and POST-code helpers for Xeon BMC."""

import json
import math
import re
import threading
import time
from collections import deque

HISTORY_SECONDS = 600  # keep 10 minutes of every series at full rate
LONG_BUCKET_S = 60  # the long history keeps one average per minute...
LONG_HISTORY_SECONDS = 86400  # ...for a day (resets when the dashboard restarts)
CORE_SERIES = ("cpu1", "cpu2", "watts", "load1", "load2")  # always present, even when empty
LONG_CORE_SERIES = ("cpu1", "cpu2", "load1", "load2")
SERIES_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")  # disk / interface names from the agent
MAX_DEVICES = 16  # per kind, so a confused agent can't grow the history without bound
MAX_SERIES = 64  # non-core columns in total (devices come and go; each lives a day in the long history)
SKIP_IFACES = re.compile(r"^(lo|veth|docker|br-|virbr)")  # container plumbing, not worth a graph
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
def _num(v):
    """A finite number from untrusted JSON, else None (NaN would break /api/state,
    and a 400-digit integer can't become a float)."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    return f if math.isfinite(f) else None


def socket_loads(host):
    """(CPU1 %, CPU2 %) from a host agent snapshot, sockets in id order.
    The agent is a separate machine: anything malformed reads as no data."""
    cpu = host.get("cpu") if isinstance(host, dict) else None
    socks = cpu.get("sockets") if isinstance(cpu, dict) else None
    by_id = {}
    for sock in socks if isinstance(socks, list) else []:
        if isinstance(sock, dict) and isinstance(sock.get("id"), int) and _num(sock.get("pct")) is not None:
            by_id[sock["id"]] = _num(sock["pct"])
    loads = [by_id[i] for i in sorted(by_id)]
    return (loads + [None, None])[0], (loads + [None, None])[1]


def host_series(host):
    """{series name: number} for the Performance graphs: total CPU, memory used,
    and each disk and network interface ("disk.nvme1n1.r", "net.eno2np1.tx")."""
    if not isinstance(host, dict):
        return {}
    cpu, mem = host.get("cpu"), host.get("memory")
    out = {"cpu": _num(cpu.get("total_pct")) if isinstance(cpu, dict) else None,
           "mem_used": _num(mem.get("used_bytes")) if isinstance(mem, dict) else None}
    devices = (("disk", host.get("disks"), "name", (("r", "read_bps"), ("w", "write_bps"), ("busy", "busy_pct"))),
               ("net", host.get("net"), "iface", (("rx", "rx_bps"), ("tx", "tx_bps"))))
    for prefix, items, name_key, fields in devices:
        for item in (items if isinstance(items, list) else [])[:MAX_DEVICES]:
            name = item.get(name_key) if isinstance(item, dict) else None
            if isinstance(name, str) and SERIES_NAME.match(name) and not (prefix == "net" and SKIP_IFACES.match(name)):
                for short, field in fields:
                    out[f"{prefix}.{name}.{short}"] = _num(item.get(field))
    return {k: v for k, v in out.items() if v is not None}


def _avg(total, count):
    return round(total / count, 1) if count else None


class SeriesTable:
    """Named columns sharing one time column "t". A new column is backfilled with
    None; a non-core column that holds only None after trimming is dropped (a disk
    or interface that went away)."""

    def __init__(self, core):
        self.core = core
        self.cols = {"t": deque(), **{k: deque() for k in core}}

    def append(self, t, sample):
        n = len(self.cols["t"])
        for key in sample:
            if key not in self.cols and len(self.cols) - 1 - len(self.core) < MAX_SERIES:
                self.cols[key] = deque([None] * n)
        self.cols["t"].append(t)
        for key, col in self.cols.items():
            if key != "t":
                col.append(sample.get(key))

    def trim(self, oldest):
        t = self.cols["t"]
        if not t or t[0] >= oldest:
            return
        while t and t[0] < oldest:
            for col in self.cols.values():
                col.popleft()
        for key in [k for k, col in self.cols.items()
                    if k != "t" and k not in self.core and all(v is None for v in col)]:
            del self.cols[key]

    def as_lists(self):
        return {k: list(v) for k, v in self.cols.items()}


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
            "history": {"t": [], **{k: [] for k in CORE_SERIES}},
            "host": None,  # xeon_agent.py snapshot (CPU/RAM/disk/net use), None when unreachable
            "host_error": None,
            "host_down_since": None,  # when the host agent stopped answering (epoch s)
            "controls": {"enabled": False, "actions": {}, "destructive": []},
            "term": None,  # {"url": wss://...} when the xeon's web terminal is configured
            "admin": None,  # {"url": https://..., "cockpit": https://...} for the System tab
        }
        self._short = SeriesTable(CORE_SERIES)
        self._long = SeriesTable(LONG_CORE_SERIES)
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

    def push_history(self, cpu1, cpu2, watts, loads=None, extra=None):
        """One sample per BMC poll. Load, memory, disk and network come from the latest
        host snapshot (--demo passes its own loads and series, since it has no agent)."""
        with self.lock:
            now = time.time()
            host = self.data.get("host")
            load1, load2 = loads if loads is not None else socket_loads(host)
            sample = {"cpu1": cpu1, "cpu2": cpu2, "watts": watts, "load1": load1, "load2": load2,
                      **host_series(host), **(extra or {})}
            self._short.append(now, sample)
            self._short.trim(now - HISTORY_SECONDS)
            self.data["history"] = self._short.as_lists()
            self._add_to_minute(now, sample)

    def _add_to_minute(self, now, sample):
        start = int(now // LONG_BUCKET_S) * LONG_BUCKET_S
        if self._bucket is not None and self._bucket["t"] != start:
            self._close_minute()
        if self._bucket is None:
            self._bucket = {"t": start, "sums": {}, "counts": {}}
        sums, counts = self._bucket["sums"], self._bucket["counts"]
        for key, val in sample.items():
            sums.setdefault(key, 0.0)
            counts.setdefault(key, 0)
            if val is not None:
                sums[key] += val
                counts[key] += 1

    def _close_minute(self):
        b, table = self._bucket, self._long
        self._bucket = None
        times = table.cols["t"]
        if times and b["t"] - times[-1] > 2 * LONG_BUCKET_S:  # no samples for a while:
            table.append(times[-1] + LONG_BUCKET_S, {})        # a null point breaks the line
        table.append(b["t"], {k: _avg(b["sums"][k], b["counts"][k]) for k in b["sums"]})
        table.trim(b["t"] - LONG_HISTORY_SECONDS)

    def long_history(self):
        """Per-minute averages for the last day (finished minutes only)."""
        with self.lock:
            return {**self._long.as_lists(), "bucket_s": LONG_BUCKET_S}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

