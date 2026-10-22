"""Tests for alerts.py: what becomes a phone alert, and that each thing is said once."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import alerts as al  # noqa: E402


def snap(power="On", bmc=True, host=True, events=(), temps=()):
    return {"system": {"power": power}, "bmc": {"reachable": bmc}, "host": {"x": 1} if host else None,
            "events": list(events), "temps": list(temps)}


def titles(out):
    return [a["title"] for a in out]


class Hardware(unittest.TestCase):
    def setUp(self):
        self.a = al.Alerts()
        self.assertEqual(self.a.check(snap(), now=0), [])  # the first look only learns

    def test_power_off_and_on(self):
        out = self.a.check(snap(power="Off", host=False), now=10)
        self.assertEqual(titles(out), ["xeon turned off"])
        self.assertEqual(out[0]["urgency"], "high")
        self.assertEqual(self.a.check(snap(power="Off", host=False), now=600), [], "off isn't also 'not answering'")
        self.assertEqual(titles(self.a.check(snap(), now=700)), ["xeon is on"])

    def test_os_silent_while_powered(self):
        self.assertEqual(self.a.check(snap(host=False), now=10), [])
        self.assertEqual(titles(self.a.check(snap(host=False), now=10 + al.HOST_SILENT_S)), ["xeon not answering"])
        self.assertEqual(self.a.check(snap(host=False), now=2000), [], "said once")
        self.assertEqual(titles(self.a.check(snap(), now=2100)), ["xeon answering again"])

    def test_bmc_silent(self):
        self.assertEqual(self.a.check(snap(bmc=False), now=10), [])
        self.assertEqual(titles(self.a.check(snap(bmc=False), now=10 + al.BMC_SILENT_S)), ["Can't reach the BMC"])
        self.assertEqual(titles(self.a.check(snap(), now=1000)), ["BMC back"])

    def test_new_bmc_events_only(self):
        old = {"time": "2026-10-01T00:00:00Z", "severity": "Critical", "message": "old", "sensor": "FAN1"}
        a = al.Alerts()
        a.check(snap(events=[old]), now=0)
        new = {"time": "2026-10-22T00:00:00Z", "severity": "Critical", "message": "FAN2: Lower Critical", "sensor": "FAN2"}
        info = {"time": "2026-10-22T00:00:01Z", "severity": "Info", "message": "boot", "sensor": "OS"}
        clear = {**new, "time": "2026-10-22T00:00:02Z", "message": "FAN2 (cleared)", "cleared": True}
        out = a.check(snap(events=[clear, info, new, old]), now=10)
        self.assertEqual(titles(out), ["BMC critical: FAN2"])
        self.assertEqual(a.check(snap(events=[clear, info, new, old]), now=20), [])

    def test_event_log_arriving_late_is_learned_not_replayed(self):
        a = al.Alerts()
        a.check(snap(), now=0)  # the BMC's slow poll hasn't read the log yet
        history = [{"time": f"2026-10-0{i}T00:00:00Z", "severity": "Critical", "message": f"old {i}", "sensor": "FAN"}
                   for i in range(1, 9)]
        self.assertEqual(a.check(snap(events=history), now=15), [])

    def test_a_burst_becomes_one_summary(self):
        a = al.Alerts()
        a.check(snap(events=[{"time": "t0", "severity": "OK", "message": "boot"}]), now=0)
        burst = [{"time": f"t{i}", "severity": "Warning", "message": f"m{i}", "sensor": f"S{i}"} for i in range(1, 9)]
        out = a.check(snap(events=burst), now=15)
        self.assertEqual(len(out), al.MAX_EVENT_ALERTS + 1)
        self.assertEqual(out[-1]["title"], "5 more BMC events")

    def test_hot_for_two_minutes_then_cool(self):
        t = lambda c: [{"name": "CPU1 Temp", "c": c, "warn": 85}]  # noqa: E731
        self.assertEqual(self.a.check(snap(temps=t(88)), now=10), [])
        self.assertEqual(titles(self.a.check(snap(temps=t(89)), now=10 + al.HOT_FOR_S)), ["CPU1 Temp is hot"])
        self.assertEqual(self.a.check(snap(temps=t(84)), now=200), [], "not cool enough to re-arm")
        self.assertEqual(titles(self.a.check(snap(temps=t(70)), now=300)), ["CPU1 Temp back to normal"])

    def test_a_brief_spike_is_not_an_alert(self):
        t = lambda c: [{"name": "CPU1 Temp", "c": c, "warn": 85}]  # noqa: E731
        self.a.check(snap(temps=t(90)), now=10)
        self.a.check(snap(temps=t(70)), now=40)
        self.assertEqual(self.a.check(snap(temps=t(90)), now=10 + al.HOT_FOR_S), [])


def overview(failed=(), security=0, count=0, reboot=None, job=None):
    return {"failed": list(failed), "updates": {"security": security, "count": count},
            "reboot_required": reboot, "job": job}


class Software(unittest.TestCase):
    def test_new_failures_only(self):
        a = al.Alerts()
        a.check(snap(), overview(failed=["fwupd-refresh.service"]), now=0)
        out = a.check(snap(), overview(failed=["fwupd-refresh.service", "minecraft.service"]), now=60)
        self.assertEqual([x["body"].split()[0] for x in out], ["minecraft.service"])
        a.check(snap(), overview(failed=[]), now=120)
        self.assertEqual(len(a.check(snap(), overview(failed=["minecraft.service"]), now=180)), 1, "failed again")

    def test_security_updates_once_a_day(self):
        a = al.Alerts()
        self.assertEqual(titles(a.check(snap(), overview(security=67, count=68), now=0)),
                         ["67 security updates waiting"])
        self.assertEqual(a.check(snap(), overview(security=67, count=68), now=3600), [])
        self.assertEqual(len(a.check(snap(), overview(security=67, count=68), now=al.UPDATES_EVERY_S + 1)), 1)

    def test_reboot_needed_and_job_finished(self):
        a = al.Alerts()
        running = {"id": "20261022-010101", "state": "running", "kind": "upgrade"}
        a.check(snap(), overview(job=running), now=0)
        done = {**running, "state": "done", "reboot_required": True}
        out = a.check(snap(), overview(job=done, reboot=["linux-image-amd64"]), now=60)
        self.assertEqual(titles(out), ["Restart needed", "Updates finished"])
        self.assertIn("restart", out[1]["body"])
        self.assertEqual(a.check(snap(), overview(job=done, reboot=["x"]), now=120), [])

    def test_failed_job(self):
        a = al.Alerts()
        a.check(snap(), overview(job={"id": "1", "state": "running", "kind": "full-upgrade"}), now=0)
        out = a.check(snap(), overview(job={"id": "1", "state": "failed", "kind": "full-upgrade", "exit_code": 100}), now=60)
        self.assertEqual(titles(out), ["Full upgrade failed"])
        self.assertEqual(out[0]["urgency"], "high")

    def test_odd_input_is_ignored(self):
        a = al.Alerts()
        a.check({}, {}, now=0)
        a.check({"temps": [{"name": None}, {"name": "x", "c": "hot", "warn": 1}], "events": [{}]}, {"job": None}, now=1)


if __name__ == "__main__":
    unittest.main()
