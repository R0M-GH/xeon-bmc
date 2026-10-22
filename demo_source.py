"""Simulated boot for --demo: off, POST codes, memory training, OS, idle/load."""

import math
import random
import time

from bmc_common import SLOT_ORDER, post_stage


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
             "cores": 24, "threads": 48, "max_mhz": 3700, "temp_high_c": 88, "health": "OK"},
            {"socket": "CPU2", "model": "Intel(R) Xeon(R) Gold 6252 CPU @ 2.10GHz",
             "cores": 24, "threads": 48, "max_mhz": 3700, "temp_high_c": 88, "health": "OK"},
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
        demo_series = {"cpu": round(92 * load, 1), "mem_used": (14 + 10 * load) * 2 ** 30,
                       "disk.nvme1n1.r": 2e6 * load, "disk.nvme1n1.w": 8e6 * load, "disk.nvme1n1.busy": 12 * load,
                       "disk.nvme0n1.r": 0, "disk.nvme0n1.w": 0, "disk.nvme0n1.busy": 0,
                       "net.eno2np1.rx": 1e5 + 1e5 * load, "net.eno2np1.tx": 4e4 * load,
                       "net.tailscale0.rx": 2e4 * load, "net.tailscale0.tx": 6e4 * load} if os_up else None
        state.push_history(round(c1, 1), round(c2, 1), watts,
                           loads=(round(100 * load, 1), round(85 * load, 1)) if os_up else (None, None), extra=demo_series)
        stop.wait(min(interval, 1.0))



class DemoControls:
    """Pretends to run machine controls in --demo mode."""

    def __init__(self, actions, destructive=(), rescue=()):
        self.actions = actions
        self.destructive = frozenset(destructive)
        self.rescue = frozenset(rescue)

    def run(self, action):
        return True, f"Demo: would run '{self.actions[action]}'"
