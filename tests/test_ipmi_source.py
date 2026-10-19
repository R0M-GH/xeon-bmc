"""Tests for ipmi_source.py using real ipmitool output from the X11DAi-N."""

import os
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ipmi_source as ip  # noqa: E402
import xeon_bmc as xb  # noqa: E402

SDR = """\
CPU1 Temp        | 01h | ok  |  3.1 | 38 degrees C
CPU2 Temp        | 02h | ok  |  3.2 | 40 degrees C
PCH Temp         | 0Ah | ok  |  7.1 | 47 degrees C
M2NVMeSSD Temp   | 4Bh | ns  |  7.48 | No Reading
FAN1             | 41h | ok  | 29.1 | 300 RPM
FAN2             | 42h | ns  | 29.2 | No Reading
FAN5             | 45h | nc  | 29.5 | 300 RPM
P1-DIMMA1 Temp   | B0h | ok  | 32.0 | 37 degrees C
P1-DIMMA2 Temp   | B1h | ok  | 32.1 | 46 degrees C
P1-DIMMB1 Temp   | B2h | ns  | 32.2 | No Reading
P2-DIMMD2 Temp   | D7h | ok  | 32.23 | 47 degrees C
12V              | 30h | ok  |  7.32 | 11.76 Volts
VBAT             | 33h | ok  | 40.0 | Presence Detected
Chassis Intru    | AAh | ok  | 23.0 |
"""

SENSOR = """\
CPU1 Temp        | 39.000     | degrees C  | ok    | 5.000     | 5.000     | 10.000    | 93.000    | 98.000    | 98.000
PCH Temp         | 47.000     | degrees C  | ok    | 5.000     | 5.000     | 10.000    | 85.000    | 90.000    | 105.000
M2NVMeSSD Temp   | na         |            | na    | na        | na        | na        | na        | na        | na
"""

CHASSIS = """\
System Power         : on
Power Overload       : false
Main Power Fault     : false
Cooling/Fan Fault    : false
"""

MC = """\
Device ID                 : 32
Firmware Revision         : 1.74
Product Name              : X11DAI-N
Additional Device Support :
    Sensor Device
"""

FRU = """\
 Board Mfg Date        : Mon 07 Oct 2019 04:24:00 PM EDT EDT
 Board Mfg             : Supermicro
 Board Product         : X11DAi-N
"""

SEL = """\
  96 | 10/15/2026 | 01:15:12 PM EDT | Fan FAN1 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  98 | 10/15/2026 | 01:15:17 PM EDT | Fan FAN1 | Lower Non-recoverable going low  | Deasserted | Reading 1700 > Threshold 0 RPM
  9a | 10/15/2026 | 11:42:08 PM EDT | Unknown #0xff |  | Asserted
  9c | 10/16/2026 | 01:00:00 AM EDT | Temperature CPU1 Temp | Upper Non-critical going high | Asserted | Reading 94 > Threshold 93 degrees C
"""

INFO = {
    "bios": "4.7", "hostname": "xeon",
    "cpus": [{"socket": "CPU1", "model": "Intel Xeon Gold 6252", "cores": 24}],
    "memory": [
        {"cpu": "P1", "slot": "A1", "kind": "dram", "gib": 16, "speed": 2666},
        {"cpu": "P1", "slot": "A2", "kind": "pmem", "gib": 128, "speed": 2666},
        {"cpu": "P1", "slot": "D1", "kind": "dram", "gib": 16, "speed": 2666},
        {"cpu": "P2", "slot": "D2", "kind": "pmem", "gib": 128, "speed": 2666},
    ],
}


class ParserTests(unittest.TestCase):
    def test_parse_sdr(self):
        r = {x["name"]: x for x in ip.parse_sdr(SDR)}
        self.assertEqual(r["CPU1 Temp"]["value"], 38.0)
        self.assertEqual(r["CPU1 Temp"]["unit"], "degrees C")
        self.assertIsNone(r["FAN2"]["value"])
        self.assertEqual(r["FAN2"]["status"], "ns")
        self.assertEqual(r["12V"]["value"], 11.76)
        self.assertIsNone(r["VBAT"]["value"])
        self.assertIn("Chassis Intru", r)

    def test_parse_thresholds(self):
        th = ip.parse_thresholds(SENSOR)
        self.assertEqual(th["CPU1 Temp"], {"warn": 93.0, "crit": 98.0})
        self.assertEqual(th["M2NVMeSSD Temp"], {"warn": None, "crit": None})

    def test_parse_kv(self):
        self.assertEqual(ip.parse_kv(CHASSIS)["System Power"], "on")
        self.assertEqual(ip.parse_kv(MC)["Firmware Revision"], "1.74")
        self.assertEqual(ip.parse_kv(FRU)["Board Product"], "X11DAi-N")
        self.assertEqual(ip.parse_kv(None), {})

    def test_parse_sel_newest_first_with_severity(self):
        ev = ip.parse_sel(SEL, 12)
        self.assertEqual(len(ev), 4)
        self.assertEqual(ev[0]["time"], "2026-10-16T01:00:00Z")
        self.assertEqual(ev[0]["severity"], "Warning")
        self.assertEqual(ev[1]["message"], "Unknown #0xff")
        self.assertEqual(ev[1]["severity"], "Info")
        self.assertEqual(ev[2]["severity"], "OK")
        self.assertIn("(cleared)", ev[2]["message"])
        self.assertEqual(ev[3]["time"], "2026-10-15T13:15:12Z")
        self.assertEqual(ev[3]["severity"], "Critical")
        self.assertIn("Reading 0 < Threshold 100 RPM", ev[3]["message"])
        self.assertEqual(len(ip.parse_sel(SEL, 2)), 2)

    def test_sel_time_falls_back_to_raw(self):
        self.assertEqual(ip.sel_time("Pre-Init", "0000"), "Pre-Init 0000")


class NormalizerTests(unittest.TestCase):
    def test_thermal_splits_dimm_temps_and_fans(self):
        temps, fans, dimm = ip.thermal(ip.parse_sdr(SDR), ip.parse_thresholds(SENSOR))
        names = [t["name"] for t in temps]
        self.assertEqual(names, ["CPU1 Temp", "CPU2 Temp", "PCH Temp"])
        self.assertEqual(temps[0]["warn"], 93.0)
        self.assertEqual(temps[0]["crit"], 98.0)
        self.assertEqual([(f["name"], f["rpm"], f["health"]) for f in fans],
                         [("FAN1", 300.0, "OK"), ("FAN5", 300.0, "Warning")])
        self.assertEqual(dimm[("P1", "A2")], 46.0)
        self.assertNotIn(("P1", "B1"), dimm)

    def test_health(self):
        readings = ip.parse_sdr(SDR)
        self.assertEqual(ip.health_of(readings, ip.parse_kv(CHASSIS)), "Warning")  # FAN5 nc
        ok = [r for r in readings if r["status"] != "nc"]
        self.assertEqual(ip.health_of(ok, {}), "OK")
        self.assertEqual(ip.health_of(ok, {"Cooling/Fan Fault": "true"}), "Warning")
        self.assertIsNone(ip.health_of([], {}))

    def test_memory_powered_on_flags_missing_and_unexpected(self):
        dimm = {("P1", "A1"): 37.0, ("P1", "A2"): 46.0, ("P2", "D2"): 47.0, ("P2", "F1"): 30.0}
        mem = ip.memory(dimm, INFO, xb.SLOT_ORDER, powered=True)
        s = {(x["cpu"], x["slot"]): x for x in mem["slots"]}
        self.assertEqual(len(mem["slots"]), 16)
        self.assertEqual(s[("P1", "A1")]["kind"], "dram")
        self.assertEqual(s[("P1", "A1")]["temp"], 37.0)
        self.assertEqual(s[("P1", "A2")]["kind"], "pmem")
        self.assertEqual(s[("P1", "D1")]["kind"], "fault")   # configured, no reading
        self.assertEqual(s[("P2", "F1")]["kind"], "dram")    # unexpected reading
        self.assertIsNone(s[("P2", "F1")].get("gib"))
        self.assertEqual(s[("P2", "B1")]["kind"], "empty")
        self.assertEqual(mem["total_gib"], 32)

    def test_memory_powered_off_trusts_config(self):
        mem = ip.memory({}, INFO, xb.SLOT_ORDER, powered=False)
        s = {(x["cpu"], x["slot"]): x["kind"] for x in mem["slots"]}
        self.assertEqual(s[("P1", "D1")], "dram")
        self.assertEqual(s[("P2", "D2")], "pmem")


class IpmiClientTests(unittest.TestCase):
    def test_password_never_in_argv(self):
        with_file = ip.Ipmi("bmc", "dashboard", password_file="/run/creds/pw")
        self.assertIn("-f", with_file.command("chassis", "status"))
        with_env = ip.Ipmi("bmc", "dashboard", password="s3cret!")
        cmd = with_env.command("chassis", "status")
        self.assertNotIn("s3cret!", " ".join(cmd))
        self.assertIn("-E", cmd)
        self.assertEqual(with_env.env["IPMI_PASSWORD"], "s3cret!")
        self.assertIn("USER", cmd)  # never ask for more than User privilege

    def fake_ipmitool(self, body):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "ipmitool")
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, stat.S_IRWXU)
        return path

    def test_run_classifies_errors(self):
        ok = ip.Ipmi("bmc", "u", password="p", ipmitool=self.fake_ipmitool("echo hello"))
        self.assertEqual(ok.run("x"), "hello\n")
        sess = ip.Ipmi("bmc", "u", password="p", ipmitool=self.fake_ipmitool(
            "echo 'Error: Unable to establish IPMI v2 / RMCP+ session' >&2; exit 1"))
        with self.assertRaises(ip.IpmiSessionError):
            sess.run("x")
        other = ip.Ipmi("bmc", "u", password="p", ipmitool=self.fake_ipmitool(
            "echo 'Invalid command' >&2; exit 1"))
        self.assertEqual(other.try_run("x"), (None, "Invalid command"))
        missing = ip.Ipmi("bmc", "u", password="p", ipmitool="/nonexistent/ipmitool")
        with self.assertRaises(ip.IpmiError):
            missing.run("x")


class LoopTests(unittest.TestCase):
    def fake(self):
        outputs = {("sdr", "elist", "full"): SDR, ("sensor",): SENSOR, ("chassis", "status"): CHASSIS,
                   ("mc", "info"): MC, ("fru", "print", "0"): FRU,
                   ("sel", "elist", "last", "36"): SEL}
        ipmi = mock.Mock(sdr_cache="cached")
        ipmi.run.side_effect = lambda *a: outputs[a]
        ipmi.try_run.side_effect = lambda *a: (outputs.get(a), None if a in outputs else "nope")
        return ipmi

    def run_once(self, ipmi):
        state = xb.State("live", "bmc")
        stop = threading.Event()
        waits = []
        stop.wait = lambda t: (waits.append(t), stop.set())
        ip.ipmi_loop(state, ipmi, INFO, xb.SLOT_ORDER, 3, stop, 12, 60)
        return state.snapshot(), waits

    def test_full_poll_fills_state(self):
        s, waits = self.run_once(self.fake())
        self.assertTrue(s["bmc"]["reachable"])
        self.assertEqual(s["bmc"]["firmware"], "1.74")
        self.assertEqual(s["system"]["model"], "X11DAi-N")
        self.assertEqual(s["system"]["power"], "On")
        self.assertEqual(s["system"]["bios"], "4.7")
        self.assertEqual(s["cpus"][0]["model"], "Intel Xeon Gold 6252")
        self.assertEqual(len(s["events"]), 4)
        self.assertFalse(s["post"]["available"])
        self.assertIn("license", s["post"]["note"])
        self.assertEqual(s["history"]["cpu1"], [38.0])
        self.assertEqual(waits, [3])

    def test_unexpected_error_keeps_the_poller_alive(self):
        ipmi = self.fake()
        state = xb.State("live", "bmc")
        stop = threading.Event()
        stop.wait = lambda t: stop.set()
        with mock.patch.object(state, "push_history", side_effect=ValueError("odd data")):
            ip.ipmi_loop(state, ipmi, INFO, xb.SLOT_ORDER, 3, stop, 12, 60)  # must not raise
        self.assertIn("odd data", state.snapshot()["bmc"]["error"])

    def test_session_error_backs_off(self):
        ipmi = self.fake()
        ipmi.run.side_effect = ip.IpmiSessionError("Unable to establish IPMI v2 / RMCP+ session")
        ipmi.try_run.side_effect = ip.IpmiSessionError("Unable to establish IPMI v2 / RMCP+ session")
        s, waits = self.run_once(ipmi)
        self.assertFalse(s["bmc"]["reachable"])
        self.assertIn("IPMI session", s["bmc"]["error"])
        self.assertEqual(waits[0], 60)

    def test_unreadable_event_log_shows_a_warning(self):
        ipmi = self.fake()
        orig = ipmi.try_run.side_effect
        ipmi.try_run.side_effect = lambda *a: (None, "Insufficient privilege level") \
            if a[0] == "sel" else orig(*a)
        s, _ = self.run_once(ipmi)
        self.assertIn("Can't read the event log", s["events"][0]["message"])


if __name__ == "__main__":
    unittest.main()


class ControlTests(unittest.TestCase):
    def test_polling_is_user_controls_are_operator(self):
        ipmi = ip.Ipmi("bmc", "dashboard", password_file="/pw")
        poll = ipmi.command("sdr", "elist", "full")
        self.assertEqual(poll[poll.index("-L") + 1], "USER")
        ctl = ipmi.command("chassis", "power", "on", privilege="OPERATOR")
        self.assertEqual(ctl[ctl.index("-L") + 1], "OPERATOR")

    def test_controls_run_fixed_commands_with_operator(self):
        ipmi = mock.Mock()
        ipmi.run.return_value = "Chassis Power Control: Up/On\n"
        ok, msg = ip.IpmiControls(ipmi).run("power_on")
        self.assertTrue(ok)
        self.assertIn("Up/On", msg)
        ipmi.run.assert_called_once_with("chassis", "power", "on", privilege="OPERATOR")

    def test_control_failure_is_reported(self):
        ipmi = mock.Mock()
        ipmi.run.side_effect = ip.IpmiError("Insufficient privilege level")
        ok, msg = ip.IpmiControls(ipmi).run("power_on")
        self.assertFalse(ok)
        self.assertIn("Insufficient privilege", msg)

    def test_controls_state_lists_destructive(self):
        st = ip.controls_state(True)
        self.assertTrue(st["enabled"])
        self.assertIn("reset", st["destructive"])
        self.assertNotIn("identify", st["destructive"])

    def test_no_fan_mode_controls(self):
        # Supermicro fan mode (raw 0x30 0x45) needs Administrator; the dashboard
        # account is Operator at most, so those buttons could never work.
        self.assertFalse([k for k in ip.CONTROL_ACTIONS if k.startswith("fan")])
        self.assertFalse([a for _, a in ip.CONTROL_ACTIONS.values() if a[0] == "raw"])

    def test_ipmitool_runs_in_utc(self):
        self.assertEqual(ip.Ipmi("bmc", "u", password="p").env["TZ"], "UTC")


# Real power-up glitch from 2026-10-19: both fans read 0 RPM for a few seconds.
GLITCH_SEL = """\
  a0 | 10/19/2026 | 06:06:10 AM UTC | Fan FAN5 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  a1 | 10/19/2026 | 06:06:10 AM UTC | Fan FAN5 | Lower Non-recoverable going low  | Asserted | Reading 0 < Threshold 0 RPM
  a2 | 10/19/2026 | 06:06:14 AM UTC | Fan FAN5 | Lower Non-recoverable going low  | Deasserted | Reading 1600 < Threshold 0 RPM
  a3 | 10/19/2026 | 06:06:14 AM UTC | Fan FAN5 | Lower Critical going low  | Deasserted | Reading 1600 < Threshold 100 RPM
  a4 | 10/19/2026 | 06:06:23 AM UTC | Fan FAN1 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  a5 | 10/19/2026 | 06:06:24 AM UTC | Fan FAN1 | Lower Non-recoverable going low  | Asserted | Reading 0 < Threshold 0 RPM
  a6 | 10/19/2026 | 06:06:30 AM UTC | Fan FAN1 | Lower Non-recoverable going low  | Deasserted | Reading 1700 < Threshold 0 RPM
  a7 | 10/19/2026 | 06:06:30 AM UTC | Fan FAN1 | Lower Critical going low  | Deasserted | Reading 1700 < Threshold 100 RPM
  a8 | 10/19/2026 | 07:00:00 AM UTC | Temperature CPU2 Temp | Upper Non-critical going high | Asserted | Reading 94 > Threshold 93 degrees C
"""


class EventFoldTests(unittest.TestCase):
    def test_parse_sel_keeps_sensor_event_and_direction(self):
        ev = ip.parse_sel(GLITCH_SEL, 20)
        self.assertEqual(ev[-1]["sensor"], "Fan FAN5")
        self.assertEqual(ev[-1]["event"], "Lower Critical going low")
        self.assertFalse(ev[-1]["cleared"])
        self.assertTrue(ev[1]["cleared"])

    def test_alarm_and_its_clear_become_one_resolved_event(self):
        ev = ip.fold_events(ip.parse_sel(GLITCH_SEL, 20))
        fan1 = [e for e in ev if e["sensor"] == "Fan FAN1"]
        self.assertEqual(len(fan1), 1)  # 2 alarms + 2 clears -> one row
        self.assertEqual(fan1[0]["severity"], "Critical")
        self.assertEqual(fan1[0]["resolved_after_s"], 7)
        self.assertEqual(fan1[0]["related"], 1)
        self.assertNotIn("(cleared)", fan1[0]["message"])
        self.assertEqual(fan1[0]["time"], "2026-10-19T06:06:23Z")

    def test_sensors_are_not_merged_with_each_other(self):
        ev = ip.fold_events(ip.parse_sel(GLITCH_SEL, 20))
        self.assertEqual([e["sensor"] for e in ev], ["Temperature CPU2 Temp", "Fan FAN1", "Fan FAN5"])

    def test_open_alarm_stays_unresolved(self):
        ev = ip.fold_events(ip.parse_sel(GLITCH_SEL, 20))
        self.assertEqual(ev[0]["severity"], "Warning")
        self.assertNotIn("resolved_after_s", ev[0])

    def test_clear_without_its_alarm_is_kept(self):
        # The alarm is older than the slice of the log we read.
        ev = ip.fold_events(ip.parse_sel(GLITCH_SEL, 20)[:2])
        self.assertTrue(ev[-1]["cleared"])
        self.assertEqual(ev[-1]["severity"], "OK")

    def test_events_without_sensor_fields_pass_through(self):
        ev = [{"time": None, "severity": "Warning", "message": "Can't read the event log"}]
        self.assertEqual(ip.fold_events(ev), ev)

    def test_pre_init_timestamps_do_not_crash_folding(self):
        # Events logged before the BMC clock is set have no real date.
        sel = """\
  01 | Pre-Init |  0000 | Fan FAN1 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  02 | 10/19/2026 | 06:06:30 AM UTC | Fan FAN1 | Lower Critical going low  | Deasserted | Reading 1700 > Threshold 100 RPM
  03 | 10/19/2026 | 06:07:00 AM UTC | Fan FAN1 | Lower Non-recoverable going low  | Asserted | Reading 0 < Threshold 0 RPM
  04 | 10/19/2026 | 06:07:05 AM UTC | Fan FAN1 | Lower Non-recoverable going low  | Deasserted | Reading 1700 > Threshold 0 RPM
"""
        ev = ip.fold_events(ip.parse_sel(sel, 20))
        self.assertEqual(len(ev), 2)
        self.assertIsNone(ev[1]["resolved_after_s"])
        self.assertEqual(ev[0]["resolved_after_s"], 5)

    def test_repeated_alarm_is_closed_by_one_clear(self):
        sel = """\
  01 | 10/19/2026 | 06:00:00 AM UTC | Fan FAN1 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  02 | 10/19/2026 | 06:00:30 AM UTC | Fan FAN1 | Lower Critical going low  | Asserted | Reading 0 < Threshold 100 RPM
  03 | 10/19/2026 | 06:00:40 AM UTC | Fan FAN1 | Lower Critical going low  | Deasserted | Reading 1700 > Threshold 100 RPM
"""
        ev = ip.fold_events(ip.parse_sel(sel, 20))
        self.assertTrue(all("resolved_after_s" in e for e in ev))

    def test_slow_poll_falls_back_to_raw_events_if_folding_breaks(self):
        ipmi = mock.Mock(sdr_cache="cached")
        ipmi.try_run.side_effect = lambda *a: (GLITCH_SEL if a[0] == "sel" else "", None)
        state = xb.State("live", "bmc")
        with mock.patch.object(ip, "fold_events", side_effect=TypeError("boom")):
            ip.slow_poll(state, ipmi, INFO, 12)
        self.assertEqual(len(state.snapshot()["events"]), 9)
