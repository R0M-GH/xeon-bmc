#!/usr/bin/env python3
"""Xeon host agent: a tiny read-only "task manager" for a Linux workstation.

Reads /proc and /sys (nothing else, never writes) every --interval seconds in a
background thread and serves the latest snapshot as JSON on

    GET http://127.0.0.1:8766/api/host

Python 3.8+ standard library only. Binds 127.0.0.1 only; publish it to the
tailnet with `tailscale serve` (never Funnel). Requests whose Host header is not
local or given with --allow-host get a 403 (blocks DNS rebinding).

  python3 xeon_agent.py [--port 8766] [--interval 2] [--allow-host NAME ...]
"""

import argparse
import json
import os
import pwd
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# Filesystem roots, module level so tests can point them at a fake tree.
PROC = "/proc"
SYS = "/sys"
ETC = "/etc"

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
REAL_FS = frozenset({"ext4", "ext3", "ext2", "xfs", "btrfs", "zfs", "vfat", "f2fs"})
SKIP_DISK_PREFIXES = ("loop", "ram", "zram", "dm-")
MEM_KEYS = ("total_bytes", "used_bytes", "available_bytes", "cached_bytes",
            "swap_total_bytes", "swap_used_bytes")
SECTOR = 512  # /proc/diskstats always counts 512-byte sectors
TOP_PROCS = 40  # individual processes, busiest first
MAX_GROUPS = 300  # processes grouped by name (all of them, capped to bound the response)
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def log(msg):
    print(f"xeon_agent: {msg}", file=sys.stderr, flush=True)


def read(path, default=""):
    """Read a small text file; missing or unreadable files give `default`."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (OSError, ValueError):
        return default


def read_int(path, default=None):
    try:
        return int(read(path).strip())
    except ValueError:
        return default


def pct(part, whole):
    if not whole or whole <= 0:
        return 0.0
    return round(max(0.0, min(100.0, 100.0 * part / whole)), 1)


# --------------------------------------------------------------------------
# Parsers (pure functions over file text, unit-tested with fixtures)
# --------------------------------------------------------------------------
def parse_cpulist(text):
    """'0-3,8,10-11' -> [0, 1, 2, 3, 8, 10, 11]"""
    out = []
    for part in (text or "").strip().split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        try:
            out.extend(range(int(lo), int(hi or lo) + 1))
        except ValueError:
            continue
    return out


def parse_stat(text):
    """/proc/stat -> {"cpu": (busy, total), 0: (busy, total), ...} in ticks.
    total = user..steal (guest time is already inside user); idle = idle+iowait."""
    out = {}
    for line in (text or "").splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        try:
            vals = [int(v) for v in parts[1:9]]
        except ValueError:
            continue
        vals += [0] * (8 - len(vals))
        total = sum(vals)
        busy = total - vals[3] - vals[4]
        key = parts[0][3:]
        out["cpu" if key == "" else int(key)] = (busy, total)
    return out


def stat_delta_pct(prev, cur):
    """Percent busy between two (busy, total) samples."""
    if not prev or not cur:
        return 0.0
    return pct(cur[0] - prev[0], cur[1] - prev[1])


def parse_meminfo(text):
    """/proc/meminfo or node*/meminfo -> {key: bytes}. Node files prefix each
    line with 'Node N '."""
    out = {}
    for line in (text or "").splitlines():
        if line.startswith("Node "):
            parts = line.split(None, 2)
            line = parts[2] if len(parts) == 3 else ""
        key, _, rest = line.partition(":")
        fields = rest.split()
        if not key or not fields:
            continue
        try:
            n = int(fields[0])
        except ValueError:
            continue
        out[key.strip()] = n * 1024 if len(fields) > 1 and fields[1] == "kB" else n
    return out


def parse_diskstats(text):
    """/proc/diskstats -> {name: (sectors_read, sectors_written, io_ticks_ms)}"""
    out = {}
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) < 13:
            continue
        try:
            out[p[2]] = (int(p[5]), int(p[9]), int(p[12]))
        except ValueError:
            continue
    return out


def is_whole_disk(name, sys_block):
    """Whole block devices only. Partitions are not listed in /sys/block."""
    if name.startswith(SKIP_DISK_PREFIXES):
        return False
    if os.path.isdir(sys_block):
        return os.path.exists(os.path.join(sys_block, name))
    # No sysfs: guess from the name (sda1, nvme0n1p1, mmcblk0p1 are partitions).
    for prefix in ("nvme", "mmcblk"):
        if name.startswith(prefix):
            return "p" not in name[len(prefix):]
    return not name[-1:].isdigit()


def parse_net_dev(text):
    """/proc/net/dev -> {iface: (rx_bytes, tx_bytes)}"""
    out = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        iface, _, rest = line.partition(":")
        p = rest.split()
        if len(p) < 9:
            continue
        try:
            out[iface.strip()] = (int(p[0]), int(p[8]))
        except ValueError:
            continue
    return out


def _unescape_mount(s):
    # /proc/mounts escapes space, tab, newline and backslash as \ooo octal.
    for code, ch in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        s = s.replace(code, ch)
    return s


def parse_mounts(text):
    """/proc/mounts -> [(device, mount, fstype)] for real filesystems only,
    skipping snaps and repeated devices or mount points (first one wins)."""
    out, seen_dev, seen_mnt = [], set(), set()
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) < 3 or p[2] not in REAL_FS:
            continue
        dev, mnt = _unescape_mount(p[0]), _unescape_mount(p[1])
        if mnt.startswith("/snap/") or "/snapd/" in mnt or dev in seen_dev or mnt in seen_mnt:
            continue
        seen_dev.add(dev)
        seen_mnt.add(mnt)
        out.append((dev, mnt, p[2]))
    return out


def parse_pid_stat(text):
    """/proc/[pid]/stat -> (comm, ticks, threads, starttime) or None. comm
    may contain spaces and parens, so split on the last ')'."""
    if not text:
        return None
    lp, rp = text.find("("), text.rfind(")")
    if lp < 0 or rp < lp:
        return None
    rest = text[rp + 2:].split()  # rest[0] is field 3 (state)
    try:
        return text[lp + 1:rp], int(rest[11]) + int(rest[12]), int(rest[17]), int(rest[19])
    except (IndexError, ValueError):
        return None


def parse_os_release(text):
    for line in (text or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# --------------------------------------------------------------------------
# Readers over /proc and /sys
# --------------------------------------------------------------------------
def cpu_topology(cpus):
    """{cpu: (package_id, core_id)} from sysfs; single socket if missing."""
    out = {}
    for c in cpus:
        base = os.path.join(SYS, "devices/system/cpu", f"cpu{c}", "topology")
        pkg = read_int(os.path.join(base, "physical_package_id"), 0)
        core = read_int(os.path.join(base, "core_id"), c)
        out[c] = (max(pkg, 0), core)
    return out


def cpu_mhz(cpus):
    """{cpu: MHz} from cpufreq, falling back to /proc/cpuinfo."""
    out = {}
    for c in cpus:
        khz = read_int(os.path.join(SYS, "devices/system/cpu", f"cpu{c}", "cpufreq/scaling_cur_freq"))
        if khz:
            out[c] = khz / 1000.0
    if out:
        return out
    cur = None
    for line in read(os.path.join(PROC, "cpuinfo")).splitlines():
        key, _, val = line.partition(":")
        key = key.strip()
        try:
            if key == "processor":
                cur = int(val)
            elif key == "cpu MHz" and cur is not None:
                out[cur] = float(val)
        except ValueError:
            continue
    return out


def cpu_model():
    for line in read(os.path.join(PROC, "cpuinfo")).splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return None


def numa_nodes():
    base = os.path.join(SYS, "devices/system/node")
    try:
        names = sorted((n for n in os.listdir(base) if n.startswith("node") and n[4:].isdigit()),
                       key=lambda n: int(n[4:]))
    except OSError:
        return []
    nodes = []
    for n in names:
        mi = parse_meminfo(read(os.path.join(base, n, "meminfo")))
        cpus = parse_cpulist(read(os.path.join(base, n, "cpulist")))
        total = mi.get("MemTotal", 0)
        used = mi.get("MemUsed", total - mi.get("MemFree", total))
        nodes.append({"id": int(n[4:]), "kind": "dram" if cpus else "pmem", "cpus": cpus,
                      "total_bytes": total, "used_bytes": max(used, 0)})
    return nodes


def memory():
    mi = parse_meminfo(read(os.path.join(PROC, "meminfo")))
    total, avail = mi.get("MemTotal", 0), mi.get("MemAvailable", mi.get("MemFree", 0))
    return {
        "total_bytes": total, "used_bytes": max(total - avail, 0), "available_bytes": avail,
        "cached_bytes": mi.get("Cached", 0) + mi.get("Buffers", 0) + mi.get("SReclaimable", 0),
        "swap_total_bytes": mi.get("SwapTotal", 0),
        "swap_used_bytes": max(mi.get("SwapTotal", 0) - mi.get("SwapFree", 0), 0),
        "nodes": numa_nodes(),
    }


def filesystems():
    out = []
    for dev, mnt, fstype in parse_mounts(read(os.path.join(PROC, "mounts"))):
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        out.append({"mount": mnt, "device": dev, "fstype": fstype,
                    "total_bytes": st.f_blocks * st.f_frsize,
                    "used_bytes": (st.f_blocks - st.f_bfree) * st.f_frsize})
    return out


def iface_up(iface):
    state = read(os.path.join(SYS, "class/net", iface, "operstate")).strip()
    if state == "up":
        return True  # tun devices like tailscale0 report "unknown" but carry traffic
    return state == "unknown" and read(os.path.join(SYS, "class/net", iface, "carrier")).strip() == "1"


_users = {}


def user_name(uid):
    if uid not in _users:
        try:
            _users[uid] = pwd.getpwuid(uid).pw_name
        except (KeyError, OverflowError):
            _users[uid] = str(uid)
    return _users[uid]


def proc_uid(pid):
    for line in read(os.path.join(PROC, str(pid), "status")).splitlines():
        if line.startswith("Uid:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def scan_procs():
    """{(pid, starttime): (pid, comm, ticks, threads)}; vanished pids are skipped."""
    out = {}
    try:
        pids = [int(p) for p in os.listdir(PROC) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        st = parse_pid_stat(read(os.path.join(PROC, str(pid), "stat")))
        if st:
            out[(pid, st[3])] = (pid, st[0], st[1], st[2])
    return out


def proc_rss(pid):
    """Resident memory in bytes, or None if the process exited mid-scan."""
    statm = read(os.path.join(PROC, str(pid), "statm")).split()
    try:
        return int(statm[1]) * PAGE
    except (IndexError, ValueError):
        return None


def proc_totals(procs):
    return {"processes": len(procs), "threads": sum(v[3] for v in procs.values())}


def cpu_rows(procs, p_procs, dt):
    """[(cpu %, lifetime ticks, pid, comm, threads)], busiest first. 100% = one core, like top."""
    rows = []
    for key, (pid, comm, ticks, threads) in procs.items():
        old = p_procs.get(key)
        cpu = 100.0 * (ticks - old[2]) / CLK_TCK / dt if old and dt > 0 else 0.0
        rows.append((max(cpu, 0.0), ticks, pid, comm, threads))
    rows.sort(reverse=True)  # by cpu_pct, ties (first sample) by lifetime CPU time
    return rows


# --------------------------------------------------------------------------
# Sampler: keeps the previous raw counters and builds snapshots from deltas
# --------------------------------------------------------------------------
class Sampler:
    def __init__(self):
        self.prev = None  # (monotonic time, stat, diskstats, netdev, procs)
        self.lock = threading.Lock()
        self.body = b"{}"
        self.model, self.model_read = None, False  # CPU model string, read once

    def sample(self):
        now = time.monotonic()
        stat = parse_stat(read(os.path.join(PROC, "stat")))
        disks = parse_diskstats(read(os.path.join(PROC, "diskstats")))
        net = parse_net_dev(read(os.path.join(PROC, "net/dev")))
        procs = scan_procs()
        p_t, p_stat, p_disks, p_net, p_procs = self.prev or (now, {}, {}, {}, {})
        dt = now - p_t
        self.prev = (now, stat, disks, net, procs)

        def rate(cur, old):
            return round(max(cur - old, 0) / dt, 1) if dt > 0 else 0.0

        snap = {"ts": round(time.time(), 3)}
        snap.update(safe("host", self._host, {"hostname": socket.gethostname(), "os": None,
                                               "kernel": None, "uptime_s": 0, "load": []}))
        snap["cpu"] = safe("cpu", lambda: self._cpu(stat, p_stat),
                           {"total_pct": 0.0, "per_cpu_pct": [], "sockets": [], "model": None})
        snap["memory"] = safe("memory", memory, dict(dict.fromkeys(MEM_KEYS, 0), nodes=[]))
        sys_block = os.path.join(SYS, "block")
        snap["disks"] = [{
            "name": name,
            "model": read(os.path.join(sys_block, name, "device/model")).strip() or None,
            "read_bps": rate(v[0] * SECTOR, p_disks.get(name, v)[0] * SECTOR),
            "write_bps": rate(v[1] * SECTOR, p_disks.get(name, v)[1] * SECTOR),
            "busy_pct": pct(v[2] - p_disks.get(name, v)[2], dt * 1000.0),
        } for name, v in sorted(disks.items()) if is_whole_disk(name, sys_block)]
        snap["filesystems"] = safe("filesystems", filesystems, [])
        snap["net"] = [{"iface": i, "rx_bps": rate(v[0], p_net.get(i, v)[0]),
                        "tx_bps": rate(v[1], p_net.get(i, v)[1]), "up": iface_up(i), "addrs": []}
                       for i, v in net.items() if i != "lo"]
        snap["procs"] = safe("procs", lambda: self._procs(procs, p_procs, dt), [])
        snap["proc_groups"] = safe("proc_groups", lambda: self._proc_groups(procs, p_procs, dt), [])
        snap["proc_totals"] = safe("proc_totals", lambda: proc_totals(procs), {"processes": 0, "threads": 0})
        snap["gpus"] = []
        body = json.dumps(snap, separators=(",", ":")).encode()
        with self.lock:
            self.body = body
        return snap

    @staticmethod
    def _host():
        up = read(os.path.join(PROC, "uptime")).split()
        load = read(os.path.join(PROC, "loadavg")).split()
        try:
            loadavg = [float(x) for x in load[:3]]
            uptime = int(float(up[0])) if up else 0
        except ValueError:
            loadavg, uptime = [], 0
        return {
            "hostname": read(os.path.join(PROC, "sys/kernel/hostname")).strip()
                        or socket.gethostname(),
            "os": parse_os_release(read(os.path.join(ETC, "os-release"))),
            "kernel": read(os.path.join(PROC, "sys/kernel/osrelease")).strip() or None,
            "uptime_s": uptime,
            "load": loadavg,
        }

    def _cpu(self, stat, p_stat):
        cpus = sorted(k for k in stat if k != "cpu")
        per = [0.0] * ((cpus[-1] + 1) if cpus else 0)
        for c in cpus:
            per[c] = stat_delta_pct(p_stat.get(c), stat[c])
        topo, mhz = cpu_topology(cpus), cpu_mhz(cpus)
        if not self.model_read:
            self.model, self.model_read = cpu_model(), True
        sockets = []
        for sid in sorted({pkg for pkg, _ in topo.values()}):
            members = [c for c in cpus if topo[c][0] == sid]
            busy = sum(stat[c][0] - p_stat[c][0] for c in members if c in p_stat)
            total = sum(stat[c][1] - p_stat[c][1] for c in members if c in p_stat)
            freqs = [mhz[c] for c in members if c in mhz]
            sockets.append({"id": sid, "pct": pct(busy, total), "cpus": members,
                            "cores": len({topo[c][1] for c in members}), "threads": len(members),
                            "mhz_avg": round(sum(freqs) / len(freqs), 1) if freqs else None})
        return {"total_pct": stat_delta_pct(p_stat.get("cpu"), stat.get("cpu")),
                "per_cpu_pct": per, "sockets": sockets, "model": self.model}

    @staticmethod
    def _procs(procs, p_procs, dt):
        out = []
        for cpu, _, pid, comm, threads in cpu_rows(procs, p_procs, dt):
            mem, uid = proc_rss(pid), proc_uid(pid)
            if mem is None or uid is None:
                continue  # process exited mid-scan
            out.append({"pid": pid, "name": comm, "user": user_name(uid), "cpu_pct": round(cpu, 1),
                        "mem_bytes": mem, "threads": threads})
            if len(out) >= TOP_PROCS:
                break
        return out

    @staticmethod
    def _proc_groups(procs, p_procs, dt):
        """Every process, grouped by name (96 stress-ng-cpu workers -> one row)."""
        groups = {}
        for cpu, _, pid, comm, threads in cpu_rows(procs, p_procs, dt):
            mem, uid = proc_rss(pid), proc_uid(pid)
            if mem is None or uid is None:
                continue
            g = groups.setdefault(comm, {"name": comm, "count": 0, "cpu_pct": 0.0, "mem_bytes": 0,
                                         "threads": 0, "users": set()})
            g["count"] += 1
            g["cpu_pct"] += cpu
            g["mem_bytes"] += mem
            g["threads"] += threads
            g["users"].add(user_name(uid))
        rows = sorted(groups.values(), key=lambda g: (g["cpu_pct"], g["mem_bytes"]), reverse=True)
        return [dict(g, cpu_pct=round(g["cpu_pct"], 1), users=sorted(g["users"])[:3]) for g in rows[:MAX_GROUPS]]

    def snapshot_bytes(self):
        with self.lock:
            return self.body


def safe(label, fn, default):
    try:
        return fn()
    except Exception as e:  # one broken source must not stop the agent
        log(f"{label} failed: {e!r}")
        return default


def sampler_loop(sampler, interval, stop):
    while not stop.wait(interval):
        try:
            sampler.sample()
        except Exception as e:
            log(f"sample failed: {e!r}")


# --------------------------------------------------------------------------
# HTTP (127.0.0.1 only, GET /api/host only)
# --------------------------------------------------------------------------
def host_allowed(host_header, allowed):
    """Accept only local or explicitly allowed Host names (DNS rebinding)."""
    if not host_header:
        return False
    h = host_header.strip().lower()
    port = ""
    if h.startswith("["):  # "[::1]:8766"
        h, _, rest = h[1:].partition("]")
        if rest and not rest.startswith(":"):
            return False
        port = rest[1:]
    elif h.count(":") == 1:  # "name:8766"
        h, port = h.split(":", 1)
    if port and not port.isdigit():
        return False
    return h.rstrip(".") in allowed


def make_handler(sampler, allowed_hosts=LOCAL_HOSTS):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not host_allowed(self.headers.get("Host"), allowed_hosts):
                self._send(403, b"forbidden host (see --allow-host)", "text/plain")
            elif urlsplit(self.path).path == "/api/host":
                self._send(200, sampler.snapshot_bytes(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


def normalize_hosts(names):
    return frozenset(LOCAL_HOSTS | {n.strip().lower().rstrip(".") for n in names if n.strip()})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only host metrics agent (127.0.0.1 only)")
    ap.add_argument("--port", type=int, default=8766, help="local port (default 8766, 0 = any)")
    ap.add_argument("--interval", type=float, default=2.0, help="sample interval in seconds (default 2)")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="extra Host name to accept, e.g. the Tailscale name (repeatable)")
    args = ap.parse_args(argv)
    if args.interval < 0.5:
        ap.error("--interval must be at least 0.5")

    sampler = Sampler()
    sampler.sample()  # prime counters so the first request has data
    stop = threading.Event()
    threading.Thread(target=sampler_loop, args=(sampler, args.interval, stop), daemon=True).start()

    server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                 make_handler(sampler, normalize_hosts(args.allow_host)))
    server.daemon_threads = True
    print(f"xeon_agent listening on http://127.0.0.1:{server.server_address[1]}/api/host", flush=True)

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        print("xeon_agent stopped.", flush=True)


if __name__ == "__main__":
    main()
