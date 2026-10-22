"""
IPMI data source for Xeon BMC: runs `ipmitool` over LAN (IPMI 2.0, lanplus)
with a User-privilege account and parses its text output.

Why: Supermicro locks most of Redfish behind a paid license (SFT-DCMS / OOB),
but plain IPMI sensor, SEL and chassis reads are free and allowed for a
read-only "User" account. Read-only: only sdr/sensor/sel/chassis status/mc
info/fru reads are ever issued.

The password never goes on the command line (it would show in `ps`): ipmitool
gets a file path (-f) or the IPMI_PASSWORD environment variable (-E).
"""

import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone

IPMI_TIMEOUT = 20  # seconds per ipmitool call
# ipmitool prints this when the session can't be opened: wrong password,
# locked account, or BMC unreachable. Treated as "back off and retry later".
SESSION_ERRORS = ("unable to establish", "rakp", "unauthorized name", "invalid user name",
                  "insufficient privilege", "activate session")


class IpmiError(Exception):
    pass


class IpmiSessionError(IpmiError):
    pass


class Ipmi:
    """Read-only ipmitool wrapper."""

    def __init__(self, host, user, password=None, password_file=None,
                 ipmitool="ipmitool", timeout=IPMI_TIMEOUT):
        self.host = host
        self.timeout = timeout
        self.base = [ipmitool, "-I", "lanplus", "-H", host, "-U", user, "-N", "3", "-R", "2"]
        # TZ=UTC: ipmitool versions differ on whether SEL times print in local
        # time or UTC; force UTC and let the browser convert.
        self.env = dict(os.environ, TZ="UTC")
        if password_file:
            self.base += ["-f", password_file]
        else:
            self.base += ["-E"]
            self.env["IPMI_PASSWORD"] = password or ""
        self.sdr_cache = None

    def command(self, *args, privilege="USER"):
        """Polling asks for User privilege only; machine controls ask for Operator."""
        cmd = self.base + ["-L", privilege]
        if self.sdr_cache:
            cmd += ["-S", self.sdr_cache]
        return cmd + list(args)

    def run(self, *args, privilege="USER"):
        try:
            p = subprocess.run(self.command(*args, privilege=privilege), capture_output=True,
                               text=True, timeout=self.timeout, env=self.env)
        except FileNotFoundError:
            raise IpmiError("ipmitool is not installed (sudo apt install ipmitool)") from None
        except subprocess.TimeoutExpired:
            raise IpmiError(f"ipmitool timed out after {self.timeout}s") from None
        if p.returncode != 0:
            msg = " ".join((p.stderr or p.stdout).split())[:160] or f"exit {p.returncode}"
            if any(s in msg.lower() for s in SESSION_ERRORS):
                raise IpmiSessionError(msg)
            raise IpmiError(msg)
        return p.stdout

    def try_run(self, *args):
        """(output, None) or (None, error message). Session errors still raise."""
        try:
            return self.run(*args), None
        except IpmiSessionError:
            raise
        except IpmiError as e:
            return None, str(e)

    def cache_sdr(self):
        """Dump the sensor definitions once so later calls skip re-reading them."""
        fd, path = tempfile.mkstemp(prefix="xeon-bmc-sdr-")
        os.close(fd)
        try:
            self.sdr_cache = None
            self.run("sdr", "dump", path)
            self.sdr_cache = path
        except IpmiError:
            os.unlink(path)
            raise

    def close(self):
        if self.sdr_cache and os.path.exists(self.sdr_cache):
            os.unlink(self.sdr_cache)
        self.sdr_cache = None


# --------------------------------------------------------------------------
# Parsers for ipmitool text output
# --------------------------------------------------------------------------
_NUM = re.compile(r"^(-?\d+(?:\.\d+)?)\s*(.*)$")


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_sdr(text):
    """`sdr elist full` -> [{name, status, value, unit}]"""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5 or not parts[0]:
            continue
        m = _NUM.match(parts[4])
        value, unit = (float(m.group(1)), m.group(2)) if m else (None, parts[4])
        out.append({"name": parts[0], "status": parts[2].lower(), "value": value, "unit": unit})
    return out


def parse_thresholds(text):
    """`sensor` -> {name: {"warn": upper non-critical, "crit": upper critical}}"""
    out = {}
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 9 and parts[0]:
            out[parts[0]] = {"warn": _num(parts[7]), "crit": _num(parts[8])}
    return out


def parse_kv(text):
    """'Key   : Value' lines (chassis status, mc info, fru print) -> dict"""
    out = {}
    for line in (text or "").splitlines():
        key, sep, val = line.partition(":")
        if sep and key.strip() and key.strip() not in out:
            out[key.strip()] = val.strip()
    return out


def sel_time(date, time_str):
    """'10/15/2026', '01:15:12 PM UTC' -> '2026-10-15T13:15:12Z' (raw text on failure).
    ipmitool runs with TZ=UTC, so the printed time is UTC."""
    t = " ".join(time_str.split()[:2])
    try:
        return datetime.strptime(f"{date} {t}", "%m/%d/%Y %I:%M:%S %p").isoformat() + "Z"
    except ValueError:
        try:
            return datetime.strptime(f"{date} {time_str.split()[0]}", "%m/%d/%Y %H:%M:%S").isoformat() + "Z"
        except (ValueError, IndexError):
            return f"{date} {time_str}".strip()


def sel_severity(event, direction):
    ev = event.lower()
    if direction.lower().startswith("deasserted"):
        return "OK"
    if "non-critical" in ev:
        return "Warning"
    if "critical" in ev or "non-recoverable" in ev:
        return "Critical"
    return "Info"


def parse_sel(text, limit):
    """`sel elist` -> newest-first [{time, severity, message}]"""
    events = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 6:
            continue
        _, date, time_str, sensor, event, direction = parts[:6]
        detail = parts[6] if len(parts) > 6 else ""
        msg = f"{sensor}: {event}" if event else sensor
        if direction.lower().startswith("deasserted"):
            msg += " (cleared)"
        if detail:
            msg += f", {detail}"
        events.append({"time": sel_time(date, time_str), "severity": sel_severity(event, direction),
                       "message": msg, "sensor": sensor, "event": event,
                       "cleared": direction.lower().startswith("deasserted")})
    events.reverse()
    return events[:limit]


FOLD_WINDOW_S = 10  # alarms on one sensor this close together are one incident
SEVERITY_RANK = {"Info": 0, "OK": 0, "Warning": 1, "Critical": 2}


def _epoch(t):
    try:
        return datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _pair_clears(events):
    """Oldest-first rows. Each alarm swallows the later clear of the same sensor
    and condition and records how long it lasted. A clear whose alarm is older
    than what we read stays as its own row."""
    rows, open_alarms = [], {}  # (sensor, event) -> alarms not cleared yet
    for e in reversed(events):
        row = dict(e)
        if row.get("sensor") is None:
            rows.append(row)
            continue
        key = (row["sensor"], row.get("event"))
        alarms = open_alarms.pop(key, []) if row.get("cleared") else []
        end = _epoch(row["time"])
        for alarm in alarms:  # one clear ends every repeat of the same alarm
            start = _epoch(alarm["time"])
            alarm["_end"] = end
            alarm["resolved_after_s"] = int(end - start) if start is not None and end is not None else None
        if alarms:
            continue
        rows.append(row)
        if not row.get("cleared"):
            open_alarms.setdefault(key, []).append(row)
    return rows


def _merge_incidents(rows):
    """Merge resolved alarms on one sensor that start within FOLD_WINDOW_S of each
    other (a fan at 0 RPM trips both Lower Critical and Lower Non-recoverable)."""
    merged = []
    for row in rows:
        start = _epoch(row.get("time"))
        head = next((m for m in reversed(merged) if m.get("sensor") == row.get("sensor")), None)
        head_start = _epoch(head.get("time")) if head is not None else None
        # Every time must be real: "Pre-Init" entries (logged before the BMC clock
        # was set) have none, and those are never merged.
        if (row.get("sensor") is not None and "resolved_after_s" in row and start is not None
                and head_start is not None and head.get("_end") is not None and row.get("_end") is not None
                and start - head_start <= FOLD_WINDOW_S):
            if SEVERITY_RANK.get(row["severity"], 0) > SEVERITY_RANK.get(head["severity"], 0):
                head["severity"] = row["severity"]
            head["_end"] = max(head["_end"], row["_end"])
            head["resolved_after_s"] = int(head["_end"] - head_start)
            head["related"] = head.get("related", 0) + 1
            continue
        merged.append(row)
    return merged


def fold_events(events):
    """Newest-first events in, newest-first out: alarms joined with their clears,
    and one row per incident instead of four."""
    rows = _merge_incidents(_pair_clears(events))
    for r in rows:
        r.pop("_end", None)
    rows.reverse()
    return rows


# --------------------------------------------------------------------------
# Normalizers: parsed IPMI data -> dashboard state (same shape as Redfish)
# --------------------------------------------------------------------------
STATUS_HEALTH = {"ok": "OK", "nc": "Warning", "cr": "Critical", "nr": "Critical"}
_DIMM = re.compile(r"^(P[12])-DIMM([A-F][12]) Temp$", re.I)


def health_of(readings, chassis):
    """Worst sensor status, plus chassis fault flags."""
    rank = {"OK": 0, "Warning": 1, "Critical": 2}
    worst = "OK"
    for r in readings:
        h = STATUS_HEALTH.get(r["status"])
        if h and rank[h] > rank[worst]:
            worst = h
    faults = ("Main Power Fault", "Power Control Fault", "Cooling/Fan Fault", "Drive Fault")
    if worst == "OK" and any((chassis or {}).get(f) == "true" for f in faults):
        worst = "Warning"
    return worst if readings else None


def thermal(readings, thresholds):
    """-> (temps, fans, dimm_temps). DIMM temperatures go to the memory map."""
    temps, fans, dimm = [], [], {}
    for r in readings:
        if r["value"] is None:
            continue
        unit = r["unit"].lower()
        if "degrees c" in unit:
            m = _DIMM.match(r["name"])
            if m:
                dimm[(m.group(1).upper(), m.group(2).upper())] = r["value"]
                continue
            th = thresholds.get(r["name"], {})
            temps.append({"name": r["name"], "c": r["value"], "warn": th.get("warn"),
                          "crit": th.get("crit"), "health": STATUS_HEALTH.get(r["status"])})
        elif unit == "rpm":
            fans.append({"name": r["name"], "rpm": r["value"],
                         "health": STATUS_HEALTH.get(r["status"])})
    return temps, fans, dimm


def memory(dimm_temps, host_info, slot_order, powered):
    """Slot map from host_info.json, checked against live DIMM sensors.

    While the host is on, a DIMM temperature reading means the slot is
    populated. A configured DIMM with no reading is shown as a fault (missing
    or mapped out); an unexpected reading shows up as unknown DRAM. While the
    host is off, DIMM sensors read nothing, so the config is shown as is.
    """
    configured = {(m["cpu"], m["slot"]): m for m in (host_info or {}).get("memory", [])}
    slots = []
    for cpu in ("P1", "P2"):
        for s in slot_order:
            conf = configured.get((cpu, s))
            temp = dimm_temps.get((cpu, s))
            slot = {"cpu": cpu, "slot": s, "kind": "empty"}
            if conf:
                slot.update({k: conf.get(k) for k in ("kind", "gib", "speed", "part")})
                if powered and temp is None:
                    slot["kind"] = "fault"
            elif powered and temp is not None:
                slot["kind"] = "dram"
            if temp is not None:
                slot["temp"] = temp
            slots.append(slot)
    total = sum(m.get("gib") or 0 for m in configured.values() if m.get("kind") == "dram")
    return {"total_gib": total or None, "slots": slots}


# --------------------------------------------------------------------------
# Poller and self-check
# --------------------------------------------------------------------------
SEL_READ_FACTOR = 3
POST_NOTE = "Needs Supermicro's Redfish license (not available over IPMI)"


def cpu_temp(temps, n):
    return next((t["c"] for t in temps if t["name"].lower().replace(" ", "").startswith(f"cpu{n}")), None)


def slow_poll(state, ipmi, info, event_limit):
    """Thresholds, firmware, board and events. Each part may fail on its own."""
    if ipmi.sdr_cache is None:
        try:
            ipmi.cache_sdr()
        except IpmiSessionError:
            raise
        except IpmiError:
            pass  # works without the cache, just slower
    thresholds = parse_thresholds(ipmi.try_run("sensor")[0])
    mc = parse_kv(ipmi.try_run("mc", "info")[0])
    fru = parse_kv(ipmi.try_run("fru", "print", "0")[0])
    # Read extra entries: folding alarms with their clears shrinks the list.
    raw_limit = event_limit * SEL_READ_FACTOR
    sel, sel_err = ipmi.try_run("sel", "elist", "last", str(raw_limit))
    if sel is None:
        events = [{"time": None, "severity": "Warning", "message": f"Can't read the event log: {sel_err}"}]
    else:
        events = parse_sel(sel, raw_limit)
        try:
            events = fold_events(events)
        except Exception as e:  # an odd log entry must never stop the poller
            print(f"event folding failed, showing raw events: {type(e).__name__}: {e}", flush=True)
        events = events[:event_limit]
    cpus = [dict(c, health=None) for c in info.get("cpus", [])]
    state.update(
        bmc={"firmware": mc.get("Firmware Revision")},
        system={"manufacturer": fru.get("Board Mfg") or "Supermicro",
                "model": fru.get("Board Product") or mc.get("Product Name"),
                "bios": info.get("bios"), "hostname": info.get("hostname"),
                "cpu_count": len(cpus) or None, "boot_progress": None},
        cpus=cpus, events=events,
    )
    return thresholds


def ipmi_loop(state, ipmi, info, slot_order, interval, stop, event_limit, retry_seconds):
    thresholds, tick = {}, 0
    while not stop.is_set():
        try:
            if tick % 10 == 0:  # slow: thresholds, firmware, board, event log
                thresholds = slow_poll(state, ipmi, info, event_limit) or thresholds
            readings = parse_sdr(ipmi.run("sdr", "elist", "full"))
            chassis = parse_kv(ipmi.try_run("chassis", "status")[0])
            power = {"on": "On", "off": "Off"}.get(chassis.get("System Power"))
            temps, fans, dimm = thermal(readings, thresholds)
            mem = memory(dimm, info, slot_order, power == "On")
            state.update(
                bmc={"reachable": True, "error": None},
                system={"power": power, "health": health_of(readings, chassis),
                        "memory_gib": mem["total_gib"]},
                temps=temps, fans=fans, memory=mem,
                power={"watts": None, "available": False},
                post={"code": None, "stage": None, "available": False, "note": POST_NOTE},
            )
            state.push_history(cpu_temp(temps, 1), cpu_temp(temps, 2), None)
        except IpmiSessionError as e:
            # Wrong password, locked account, or BMC down: don't hammer it.
            state.update(bmc={"reachable": False,
                              "error": f"Can't open an IPMI session (password, lockout or BMC down): {e}"})
            stop.wait(retry_seconds)
        except IpmiError as e:
            state.update(bmc={"reachable": False, "error": str(e)})
        except Exception as e:  # a parsing bug must not stop polling for good
            state.update(bmc={"reachable": False, "error": f"{type(e).__name__}: {str(e)[:120]}"})
        tick += 1
        stop.wait(interval)


CHECK_COMMANDS = [("sdr", "elist", "full"), ("sensor",), ("chassis", "status"),
                  ("mc", "info"), ("fru", "print", "0"), ("sel", "elist", "last", "3")]


def run_check(ipmi):
    """Print whether each ipmitool read works for this account, then a summary."""
    outputs = {}
    for args in CHECK_COMMANDS:
        name = " ".join(args)
        try:
            outputs[name] = ipmi.run(*args)
            print(f"OK    {name}  ({len(outputs[name].splitlines())} lines)")
        except IpmiSessionError as e:
            print(f"FAIL  {name}  session: {e}")
            return 1
        except IpmiError as e:
            print(f"FAIL  {name}  {e}")
    readings = parse_sdr(outputs.get("sdr elist full"))
    temps, fans, dimm = thermal(readings, {})
    print(f"temps: {len(temps)}  fans: {len(fans)}  DIMM sensors with readings: {len(dimm)}")
    print(f"power: {parse_kv(outputs.get('chassis status')).get('System Power')}")
    return 0


# --------------------------------------------------------------------------
# Machine controls (only with --enable-controls; the BMC account needs
# Operator privilege). Each is one fixed ipmitool command: no user input
# ever reaches the command line. No fan mode: Supermicro's raw 0x30 0x45
# needs Administrator, and the dashboard account stays at Operator.
# --------------------------------------------------------------------------
CONTROL_ACTIONS = {
    "power_on": ("Power on", ("chassis", "power", "on")),
    "soft_off": ("Shut down", ("chassis", "power", "soft")),
    "reset": ("Hard reset", ("chassis", "power", "reset")),
    "power_cycle": ("Power cycle", ("chassis", "power", "cycle")),
    "power_off": ("Force power off", ("chassis", "power", "off")),
    "identify": ("Identify LED", ("chassis", "identify", "30")),
}
DESTRUCTIVE_ACTIONS = ("soft_off", "reset", "power_cycle", "power_off")
# What gets a stuck xeon back. Only these may skip the password, and only when the OS is
# provably not answering (see web.py).
RESCUE_ACTIONS = ("reset", "power_cycle")


class IpmiControls:
    def __init__(self, ipmi):
        self.ipmi = ipmi
        self.actions = {k: label for k, (label, _) in CONTROL_ACTIONS.items()}
        self.destructive = frozenset(DESTRUCTIVE_ACTIONS)
        self.rescue = frozenset(RESCUE_ACTIONS)

    def run(self, action):
        label, args = CONTROL_ACTIONS[action]
        try:
            out = self.ipmi.run(*args, privilege="OPERATOR")
            return True, (" ".join(out.split()) or f"{label}: done")[:160]
        except IpmiError as e:
            return False, f"{label} failed: {e}"


def controls_state(enabled):
    return {"enabled": enabled,
            "actions": {k: label for k, (label, _) in CONTROL_ACTIONS.items()},
            "destructive": list(DESTRUCTIVE_ACTIONS)}
