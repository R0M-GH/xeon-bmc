"""Tests for agent/xeon_admin.py and agent/xeon_admin_helper.py. Standard library only.
Nothing here runs a real systemctl, apt-get or sudo: those calls are replaced."""

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_admin as xa  # noqa: E402
import xeon_admin_helper as helper  # noqa: E402

ORIGIN = "https://rom-jetson.example.ts.net:8443"
USER = "rom@example.com"


class FakeHeaders(dict):
    def get(self, k, default=None):
        return super().get(k, default)


# --------------------------------------------------------------------------
# The root helper
# --------------------------------------------------------------------------
class HelperPolicy(unittest.TestCase):
    def test_normal_service_gets_every_verb(self):
        self.assertEqual(helper.allowed_verbs("docker.service"), ("start", "stop", "restart", "enable", "disable"))

    def test_templates_need_an_explicit_allow(self):
        for unit in ("minecraft@survival.service", "modprobe@evil.service", "ifup@eth0.service"):
            self.assertEqual(helper.allowed_verbs(unit), (), unit)
        with mock.patch.object(helper, "ALLOWED_TEMPLATES", frozenset({"minecraft@"})):
            self.assertEqual(helper.allowed_verbs("minecraft@survival.service"), helper.VERBS)

    def test_lifelines_can_restart_but_not_stop_or_disable(self):
        for unit in ("tailscaled.service", "xeon-admin.service", "ssh.service", "ssh.socket", "cockpit.socket",
                     "NetworkManager.service"):
            self.assertEqual(helper.allowed_verbs(unit), ("start", "restart", "enable"), unit)

    def test_plumbing_is_never_touched(self):
        for unit in ("systemd-journald.service", "dbus.service", "polkit.service", "user@1000.service",
                     "getty@tty1.service", "xeon-admin-job-20261022-010101.service", "debug-shell.service",
                     "console-getty.service", "rc-local.service", "plymouth-quit.service", "xeon-admin-reboot.timer"):
            self.assertEqual(helper.allowed_verbs(unit), (), unit)

    def test_bad_names_refused(self):
        for unit in ("", None, 42, "../etc/passwd.service", "-x.service", "x.target", "a b.service",
                     "x.service;reboot", "x.service\n", "docker", "x" * 300 + ".service",
                     "a\\x2db.service", "x.service\x00"):
            self.assertEqual(helper.allowed_verbs(unit), (), repr(unit))


class HelperActions(unittest.TestCase):
    """main() with root faked and every command recorded instead of run."""

    def call(self, argv, responses=(), euid=0, env=None, unlocked=True, links=()):
        calls, answers, stamped = [], list(responses), []

        def fake_run(cmd, timeout=30):
            calls.append(cmd)
            out = answers.pop(0) if answers else ""
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        buf = io.StringIO()
        with mock.patch.object(helper, "run", fake_run), mock.patch("os.geteuid", return_value=euid), \
                mock.patch.object(helper, "unlocked", return_value=unlocked), \
                mock.patch.object(helper, "stamp_unlocked", lambda: stamped.append(1)), \
                mock.patch.object(helper, "install_links", return_value=list(links)), \
                mock.patch.dict(os.environ, env or {}, clear=False), redirect_stdout(buf):
            code = helper.main(argv)
        self.stamped = bool(stamped)
        return code, json.loads(buf.getvalue().strip().splitlines()[-1]), calls

    def test_every_change_needs_the_helpers_own_unlock(self):
        for argv in (["unit", "restart", "docker.service"], ["upgrade"], ["full-upgrade"], ["reboot"], ["poweroff"]):
            code, out, calls = self.call(argv, unlocked=False)
            self.assertEqual((out["ok"], out.get("locked"), calls), (False, True, []), argv)

    def test_a_change_renews_the_unlock_and_a_failure_does_not(self):
        self.call(["unit", "restart", "docker.service"], responses=[self.show("docker.service"), ""])
        self.assertTrue(self.stamped)
        self.call(["unit", "restart", "nope.service"], responses=[self.show("nope.service", "not-found")])
        self.assertFalse(self.stamped)

    def test_boot_switch_refuses_aliases_of_protected_units(self):
        _, out, calls = self.call(["unit", "disable", "evil.service"], responses=[self.show("evil.service")],
                                  links=["ssh.service"])
        self.assertFalse(out["ok"])
        self.assertIn("ssh.service", out["message"])
        self.assertEqual(len(calls), 1)

    def test_install_links_reads_only_the_install_section(self):
        with tempfile.NamedTemporaryFile("w", suffix=".service", delete=False) as f:
            f.write("[Unit]\nAlso=not-this.service\n[Service]\nExecStart=/bin/true\n"
                    "[Install]\nWantedBy=multi-user.target\nAlias=a.service b.service\nAlso=c.socket\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(helper.install_links(f.name), ["a.service", "b.service", "c.socket"])
        self.assertEqual(helper.install_links("/nonexistent/x.service"), ["(unreadable unit file)"])

    def test_needs_root(self):
        code, out, calls = self.call(["reboot"], euid=1000)
        self.assertEqual((code, out["ok"], calls), (1, False, []))

    @staticmethod
    def show(unit, load="loaded", path=None, boot="enabled"):
        return (f"Id={unit}\nLoadState={load}\nFragmentPath={path or '/usr/lib/systemd/system/' + unit}\n"
                f"UnitFileState={boot}\n")

    def test_restart_checks_the_unit_is_loaded_first(self):
        code, out, calls = self.call(["unit", "restart", "docker.service"], responses=[self.show("docker.service"), ""])
        self.assertTrue(out["ok"])
        self.assertEqual(calls[0], [helper.SYSTEMCTL, "show", "--property=Id,LoadState,FragmentPath,UnitFileState",
                                    "docker.service"])
        self.assertEqual(calls[1], [helper.SYSTEMCTL, "--no-ask-password", "restart", "docker.service"])

    def test_enable_and_disable_at_boot(self):
        _, out, calls = self.call(["unit", "enable", "docker.service"],
                                  responses=[self.show("docker.service", boot="disabled"), ""])
        self.assertTrue(out["ok"], out)
        self.assertEqual(calls[1], [helper.SYSTEMCTL, "--no-ask-password", "enable", "docker.service"])
        _, out, calls = self.call(["unit", "disable", "cron.service"], responses=[self.show("cron.service"), ""])
        self.assertTrue(out["ok"], out)
        self.assertEqual(calls[1][-2:], ["disable", "cron.service"])

    def test_boot_switch_only_between_enabled_and_disabled(self):
        for verb, boot in (("enable", "enabled"), ("disable", "disabled"), ("disable", "static"),
                           ("enable", "masked"), ("enable", "indirect"), ("disable", "")):
            _, out, calls = self.call(["unit", verb, "cron.service"], responses=[self.show("cron.service", boot=boot)])
            self.assertFalse(out["ok"], (verb, boot))
            self.assertEqual(len(calls), 1, (verb, boot))

    def test_lifelines_never_disabled(self):
        for unit in ("tailscaled.service", "ssh.service", "xeon-admin.service", "xeon-term.service"):
            _, out, calls = self.call(["unit", "disable", unit])
            self.assertFalse(out["ok"], unit)
            self.assertEqual(calls, [], unit)

    def test_unknown_unit_refused(self):
        code, out, calls = self.call(["unit", "restart", "nope.service"], responses=[self.show("nope.service", "not-found")])
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)

    def test_alias_is_judged_by_the_real_unit(self):
        # udev.service is an alias of systemd-udevd.service: the alias name passes the name check,
        # the real one doesn't.
        _, out, calls = self.call(["unit", "restart", "udev.service"], responses=[self.show("systemd-udevd.service")])
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)
        _, out, calls = self.call(["unit", "stop", "network-manager.service"],
                                  responses=[self.show("NetworkManager.service")])
        self.assertFalse(out["ok"])

    def test_units_outside_system_dirs_refused(self):
        for path in ("/home/rom/evil.service", "/opt/x/evil.service", "/run/systemd/generator/evil.service", ""):
            _, out, calls = self.call(["unit", "restart", "evil.service"], responses=[self.show("evil.service", path=path or "-")])
            self.assertFalse(out["ok"], path)
            self.assertEqual(len(calls), 1, path)

    def test_policy_enforced_by_the_helper_itself(self):
        for argv in (["unit", "stop", "tailscaled.service"], ["unit", "restart", "dbus.service"],
                     ["unit", "mask", "docker.service"], ["unit", "restart", "x.service;reboot"]):
            code, out, calls = self.call(argv)
            self.assertFalse(out["ok"], argv)
            self.assertEqual(calls, [], argv)

    def test_self_restart_does_not_wait(self):
        _, out, calls = self.call(["unit", "restart", "xeon-admin.service"], responses=[self.show("xeon-admin.service"), ""])
        self.assertIn("--no-block", calls[1])

    def test_upgrade_starts_a_transient_job(self):
        _, out, calls = self.call(["upgrade"], responses=["", ""])
        self.assertTrue(out["ok"])
        run_argv = calls[1]
        self.assertEqual(run_argv[0], helper.SYSTEMD_RUN)
        self.assertTrue(run_argv[1].startswith("--unit=xeon-admin-job-"))
        self.assertEqual(run_argv[-3:-1], ["_job", "upgrade"])
        self.assertRegex(out["job"], helper.JOB_ID_RE.pattern)

    def test_full_upgrade_job_never_removes_packages(self):
        _, out, calls = self.call(["full-upgrade"], responses=["", ""])
        self.assertTrue(out["ok"])
        self.assertEqual(calls[1][-3:-1], ["_job", "full-upgrade"])
        ran = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(helper, "JOBS_DIR", d), \
                mock.patch.object(helper.subprocess, "run", lambda argv, **kw: ran.append(argv) or SimpleNamespace(returncode=0)), \
                mock.patch.dict(os.environ, {"INVOCATION_ID": "abc"}, clear=False), redirect_stdout(io.StringIO()):
            os.environ.pop("SUDO_USER", None)
            helper.job_entry("full-upgrade", "20261022-010101")
            with open(os.path.join(d, "20261022-010101.json")) as f:
                self.assertEqual(json.load(f)["state"], "done")
        self.assertIn("--no-remove", ran[0])
        self.assertEqual(ran[0][-1], "full-upgrade")

    def test_only_one_job_at_a_time(self):
        _, out, calls = self.call(["refresh"], responses=["xeon-admin-job-x.service loaded active running\n"])
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)

    def test_power_is_delayed_so_the_answer_gets_back(self):
        _, out, calls = self.call(["reboot"], responses=["", "", ""])
        self.assertTrue(out["ok"])
        self.assertIn(f"--on-active={helper.POWER_DELAY_S}", calls[2])
        self.assertEqual(calls[2][-2:], [helper.SYSTEMCTL, "reboot"])

    def test_no_restart_while_updates_install(self):
        _, out, calls = self.call(["reboot"], responses=["xeon-admin-job-x.service loaded active running\n"])
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)

    def test_no_second_power_action(self):
        _, out, calls = self.call(["poweroff"], responses=["", "xeon-admin-reboot.timer loaded active waiting\n"])
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 2)

    def test_job_entry_only_from_systemd(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUDO_USER", None)
            os.environ.pop("INVOCATION_ID", None)
            _, out, _ = self.call(["_job", "upgrade", "20261022-010101"])
        self.assertFalse(out["ok"])

    def test_job_entry_refuses_sudo_and_bad_ids(self):
        _, out, _ = self.call(["_job", "upgrade", "20261022-010101"], env={"SUDO_USER": "xeon-admin"})
        self.assertFalse(out["ok"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUDO_USER", None)
            _, out, _ = self.call(["_job", "upgrade", "../../x"])
        self.assertFalse(out["ok"])

    def test_unknown_action(self):
        for argv in ([], ["rm", "-rf", "/"], ["unit", "restart"], ["reboot", "now"]):
            _, out, calls = self.call(argv)
            self.assertFalse(out["ok"], argv)
            self.assertEqual(calls, [], argv)


class HelperPassword(unittest.TestCase):
    """checkpw: the password arrives on stdin; wrong ones are counted in a root-only file."""
    real_unlock_user = staticmethod(helper.unlock_user)  # setUp replaces it

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.checked = []
        self.right = b"correct horse"
        patches = [mock.patch.object(helper, "PW_STATE_DIR", self.tmp.name),
                   mock.patch.object(helper, "unlock_user", return_value="rom"),
                   mock.patch.object(helper, "chkpwd", self.fake_chkpwd),
                   mock.patch.object(helper.time, "sleep"), mock.patch("os.geteuid", return_value=0)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def fake_chkpwd(self, user, password):
        self.checked.append((user, password))
        return password == self.right

    def check(self, password):
        buf = io.StringIO()
        with mock.patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(password))), redirect_stdout(buf):
            helper.main(["checkpw"])
        return json.loads(buf.getvalue())

    def test_right_and_wrong(self):
        self.assertTrue(self.check(self.right)["ok"])
        self.assertEqual(self.checked, [("rom", self.right)])
        self.assertTrue(helper.unlocked(), "a right password unlocks the helper for 15 minutes")
        out = self.check(b"nope")
        self.assertEqual((out["ok"], out["message"], out["wrong"]), (False, "wrong password", True))

    def test_lock_forgets_the_unlock(self):
        self.check(self.right)
        with redirect_stdout(io.StringIO()):
            helper.main(["lock"])
        self.assertFalse(helper.unlocked())

    def test_unlock_runs_out(self):
        self.check(self.right)
        with mock.patch.object(helper, "boottime", return_value=helper.boottime() + helper.UNLOCK_S + 1):
            self.assertFalse(helper.unlocked())

    def test_use_renews_it_but_never_past_twelve_hours(self):
        t0 = helper.boottime()
        with mock.patch.object(helper, "boottime", return_value=t0):
            self.check(self.right)
        t = t0
        while t < t0 + helper.UNLOCK_MAX_S + 3600:
            t += helper.UNLOCK_S - 60
            with mock.patch.object(helper, "boottime", return_value=t):
                if not helper.unlocked():
                    break
                helper.stamp_unlocked()  # a change
        self.assertLessEqual(t, t0 + helper.UNLOCK_MAX_S + helper.UNLOCK_S)
        self.assertGreater(t, t0 + helper.UNLOCK_MAX_S - helper.UNLOCK_S)

    def test_a_check_that_cant_run_is_not_a_guess(self):
        with mock.patch.object(helper, "chkpwd", return_value=None):
            for _ in range(6):
                out = self.check(b"whatever")
                self.assertNotIn("wrong", out)
        self.assertTrue(self.check(self.right)["ok"], "no lockout from failures to check")

    def test_unreadable_count_means_one_window_then_ok(self):
        with open(os.path.join(self.tmp.name, "fails.json"), "w") as f:
            f.write("{not json")
        self.assertIn("retry_after", self.check(self.right))
        self.assertEqual(self.checked, [])
        with mock.patch.object(helper, "boottime", return_value=helper.boottime() + helper.FAIL_WINDOW_S + 1):
            self.assertTrue(self.check(self.right)["ok"], "not locked forever")

    def test_five_wrong_lock_it_across_calls(self):
        for _ in range(5):
            self.assertFalse(self.check(b"nope")["ok"])
        out = self.check(self.right)
        self.assertFalse(out["ok"])
        self.assertGreater(out["retry_after"], 0)
        self.assertEqual(len(self.checked), 5, "the sixth try never reached unix_chkpwd")

    def test_bad_input_never_checked(self):
        for pw in (b"", b"a\0b", b"x" * (helper.MAX_PASSWORD_BYTES + 1)):
            out = self.check(pw)
            self.assertFalse(out["ok"])
            self.assertNotIn("wrong", out, "not a guess: not counted")
        self.assertEqual(self.checked, [])

    def test_no_unlock_user_no_check(self):
        with mock.patch.object(helper, "unlock_user", return_value=None):
            self.assertFalse(self.check(self.right)["ok"])
        self.assertEqual(self.checked, [])

    def test_unlock_user_file_must_be_roots_and_name_a_real_user(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("rom\n")
        self.addCleanup(os.unlink, f.name)
        real_unlock_user = self.real_unlock_user
        self.assertIsNone(real_unlock_user(f.name))  # owned by the test user, not root
        rootish = SimpleNamespace(st_uid=0, st_mode=0o100644)
        with mock.patch("os.stat", return_value=rootish), \
                mock.patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1000)):
            self.assertEqual(real_unlock_user(f.name), "rom")
        with mock.patch("os.stat", return_value=rootish), \
                mock.patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=0)):
            self.assertIsNone(real_unlock_user(f.name))  # never root's own password
        with mock.patch("os.stat", return_value=SimpleNamespace(st_uid=0, st_mode=0o100666)):
            self.assertIsNone(real_unlock_user(f.name))  # anyone could rewrite it


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------
UNITS = json.dumps([
    {"unit": "cron.service", "load": "loaded", "active": "active", "sub": "running", "description": "Cron"},
    {"unit": "bad.service", "load": "loaded", "active": "failed", "sub": "failed", "description": "Broken"},
    {"unit": "old.service", "load": "loaded", "active": "inactive", "sub": "dead", "description": "Old"},
    {"unit": "x.socket", "load": "loaded", "active": "active", "sub": "listening", "description": "not a service"},
])
FILES = json.dumps([
    {"unit_file": "cron.service", "state": "enabled"}, {"unit_file": "spare.service", "state": "disabled"},
    {"unit_file": "tmpl@.service", "state": "disabled"}, {"unit_file": "masked.service", "state": "masked"},
])
APT_SIM = """NOTE: This is only a simulation!
Reading package lists...
The following packages have been kept back:
  linux-image-amd64 firmware-misc
The following packages will be upgraded:
  curl tzdata
Inst curl [8.14.1-2] (8.14.1-2+deb13u1 Debian-Security:13/stable-security [amd64])
Inst tzdata [2025b-4] (2026a-0+deb13u1 Debian:13.2/stable [all])
Inst newdep (1.0-1 Debian:13.2/stable [amd64])
Conf curl (8.14.1-2+deb13u1 Debian-Security:13/stable-security [amd64])
"""


class Parsing(unittest.TestCase):
    def test_services_merge_sort_and_actions(self):
        out = xa.parse_services(UNITS, FILES)
        self.assertEqual([s["name"] for s in out], ["bad.service", "cron.service", "old.service", "spare.service"])
        cron = out[1]
        self.assertEqual((cron["enabled"], cron["actions"]), ("enabled", list(helper.VERBS)))
        self.assertEqual(out[3]["load"], "not-loaded")

    def test_updates(self):
        pkgs, kept = xa.parse_updates(APT_SIM)
        self.assertEqual([p["name"] for p in pkgs], ["curl", "newdep", "tzdata"])  # security first
        self.assertTrue(pkgs[0]["security"])
        self.assertEqual((pkgs[0]["from"], pkgs[0]["to"]), ("8.14.1-2", "8.14.1-2+deb13u1"))
        self.assertEqual(pkgs[1]["from"], "")  # a new dependency
        self.assertEqual(kept, ["linux-image-amd64", "firmware-misc"])

    def test_journal_args(self):
        argv = xa.journal_args({"priority": ["err"], "since": ["boot"], "unit": ["docker.service"],
                                "grep": ["a.b (c)"], "limit": ["50"]})
        self.assertIn("-b", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "3")
        self.assertEqual(argv[argv.index("-u") + 1], "docker.service")
        self.assertEqual(argv[argv.index("-g") + 1], r"a\.b\ \(c\)")  # plain text, not a pattern
        self.assertEqual(argv[argv.index("-n") + 1], "50")
        self.assertIn("-r", argv)
        argv = xa.journal_args({"after": ["s=ab12;i=3f;b=cd;m=1a;t=63;x=9e"], "since": ["24h"]})
        self.assertEqual(argv[argv.index("--after-cursor") + 1], "s=ab12;i=3f;b=cd;m=1a;t=63;x=9e")
        # journalctl refuses --since (or -b) with --after-cursor, and -r would read backwards.
        for flag in ("--since", "-b", "-r"):
            self.assertNotIn(flag, argv)

    def test_journal_errors_are_not_silent(self):
        def fake(argv, timeout=20):
            return subprocess.CompletedProcess(argv, 1, "", "Please specify only one of --since=, --cursor=\n")
        with mock.patch.object(xa, "run_full", fake):
            with self.assertRaises(RuntimeError):
                xa.read_journal(["journalctl"])
        with mock.patch.object(xa, "run_full", lambda argv, timeout=20: subprocess.CompletedProcess(argv, 1, "", "")):
            self.assertEqual(xa.read_journal(["journalctl"]), "", "no match is just empty")

    def test_journal_args_refuse_bad_input(self):
        for q in ({"limit": ["0"]}, {"limit": ["5000"]}, {"limit": ["-1"]}, {"priority": ["loud"]},
                  {"since": ["1y"]}, {"unit": ["--all"]}, {"unit": ["x;y.service"]}, {"grep": ["x" * 300]},
                  {"after": ["--merge"]}, {"after": ["s=1 x"]}, {"after": ["a" * 600]}):
            with self.assertRaises(ValueError, msg=q):
                xa.journal_args(q)

    def test_journal_entries(self):
        lines = "\n".join([
            json.dumps({"__REALTIME_TIMESTAMP": "1792600000000000", "PRIORITY": "3", "SYSLOG_IDENTIFIER": "sudo",
                        "_SYSTEMD_UNIT": "init.scope", "MESSAGE": "hello", "__CURSOR": "s=a;i=2"}),
            json.dumps({"__REALTIME_TIMESTAMP": "1792600000000001", "MESSAGE": [104, 105, 255], "__CURSOR": "s=a;i=1"}),
            "not json"])
        out, cursor = xa.parse_journal(lines)
        self.assertEqual(cursor, "s=a;i=2")  # the newest (first) entry's
        self.assertEqual(len(out), 2)
        self.assertEqual((out[0]["p"], out[0]["ident"], out[0]["msg"]), (3, "sudo", "hello"))
        self.assertEqual(out[1]["msg"], "hi�")

    def test_latest_job(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(xa.latest_job(d))
            for job_id, state in (("20261021-235959", "done"), ("20261022-010101", "running")):
                with open(os.path.join(d, f"{job_id}.json"), "w") as f:
                    json.dump({"id": job_id, "state": state}, f)
            self.assertEqual(xa.latest_job(d)["state"], "running")


# --------------------------------------------------------------------------
# Who may ask, and what
# --------------------------------------------------------------------------
class Access(unittest.TestCase):
    def setUp(self):
        self.cfg = xa.Config(["xeon.example.ts.net"], [ORIGIN], [USER])
        self.good = FakeHeaders({"Origin": ORIGIN, "Tailscale-User-Login": USER, "Host": "localhost"})

    def test_checks(self):
        self.assertIsNone(xa.refusal(self.good, 0, self.cfg))
        self.assertEqual(xa.refusal(self.good, 1000, self.cfg), "not proxied by tailscaled")
        self.assertEqual(xa.refusal(FakeHeaders({**self.good, "Origin": "https://evil.example"}), 0, self.cfg),
                         "origin not allowed")
        self.assertEqual(xa.refusal(FakeHeaders({**self.good, "Tailscale-User-Login": "x@y"}), 0, self.cfg),
                         "Tailscale login not allowed")
        self.assertIsNotNone(xa.refusal(FakeHeaders({**self.good, "Host": "evil.example"}), 0, self.cfg))

    def test_act_validates_before_the_helper(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", side_effect=AssertionError("must not be called")):
            for body in (None, [], {"action": "shell"}, {"action": "unit", "verb": "stop", "unit": "tailscaled.service"},
                         {"action": "unit", "verb": "restart", "unit": "systemd-logind.service"}):
                ok, _, _ = admin.act(body)
                self.assertFalse(ok, body)

    def test_act_calls_the_helper_and_rate_limits(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", return_value={"ok": True, "message": "done"}) as h:
            self.assertTrue(admin.act({"action": "unit", "verb": "restart", "unit": "cron.service"})[0])
            h.assert_called_once_with(["unit", "restart", "cron.service"])
            ok, msg, _ = admin.act({"action": "reboot"})
            self.assertFalse(ok)
            self.assertIn("wait", msg)

    def test_dev_mode_changes_nothing(self):
        admin = xa.Admin(dev=True)
        with mock.patch("subprocess.run", side_effect=AssertionError("must not run anything")):
            ok, msg, extra = admin.act({"action": "upgrade"})
        self.assertTrue(ok)
        self.assertIn("simulated", msg)
        self.assertEqual(admin.job()["id"], extra["job"])


class Favorites(unittest.TestCase):
    def test_kept_across_restarts_and_validated(self):
        with tempfile.TemporaryDirectory() as d:
            fav = xa.Favorites(d)
            self.assertTrue(fav.set("docker.service", True)[0])
            self.assertTrue(fav.set("minecraft.service", True)[0])
            self.assertTrue(fav.set("docker.service", False)[0])
            for unit, on in (("x;y.service", True), ("../a.service", True), ("cron.service", "yes")):
                self.assertFalse(fav.set(unit, on)[0])
            self.assertEqual(xa.Favorites(d).all(), ["minecraft.service"])
            self.assertEqual(os.stat(os.path.join(d, "favorites.json")).st_mode & 0o777, 0o600)

    def test_capped(self):
        fav = xa.Favorites()
        for i in range(xa.MAX_FAVORITES):
            fav.set(f"s{i}.service", True)
        self.assertFalse(fav.set("one-more.service", True)[0])


class Unlock(unittest.TestCase):
    def test_password_goes_to_the_helper_on_stdin(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", return_value={"ok": True}) as h, redirect_stdout(io.StringIO()) as out:
            code, answer = admin.unlock("hunter2!", USER)
        self.assertEqual(code, 200)
        h.assert_called_once_with(["checkpw"], stdin=b"hunter2!")
        self.assertGreater(admin.tokens.check(answer["token"], USER), 0)
        self.assertNotIn("hunter2", out.getvalue())

    def test_only_real_wrong_passwords_count(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", return_value={"ok": False, "message": "no unlock user set up"}):
            for _ in range(6):
                self.assertEqual(admin.unlock("pw", USER)[0], 502)
        self.assertEqual(admin.limiter.wait_s(), 0, "a broken setup doesn't lock you out")
        with mock.patch.object(admin, "_helper", return_value={"ok": False, "message": "wrong password", "wrong": True}):
            for _ in range(5):
                admin.unlock("pw", USER)
        self.assertGreater(admin.limiter.wait_s(), 0)

    def test_helper_lockout_is_passed_on(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", return_value={"ok": False, "message": "too many wrong passwords; "
                                                               "try again in 9 min", "retry_after": 500}):
            code, answer = admin.unlock("x", USER)
        self.assertEqual((code, answer["retry_after"]), (429, 500))
        self.assertNotIn("token", answer)

    def test_empty_or_huge_password_never_checked(self):
        admin = xa.Admin()
        with mock.patch.object(admin, "_helper", side_effect=AssertionError("must not be called")):
            for pw in ("", None, 5, "x" * 600):
                self.assertEqual(admin.unlock(pw, USER)[0], 400)


class FakeAdmin(xa.Admin):
    def overview(self, unlocked_for=0):
        return {"hostname": "x", "dev": False, "unlocked_for": unlocked_for}

    def services(self):
        return [{"name": "cron.service"}]


class Http(unittest.TestCase):
    """Over a real Unix socket; the test's own uid stands in for tailscaled."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "admin.sock")
        cfg = xa.Config([], [ORIGIN], [USER, "other@x"], peer_uids=frozenset({os.getuid()}))
        self.admin = FakeAdmin(dev=True)  # password "dev"; actions are simulated
        self.server = xa.unix_server(self.path, xa.make_handler(self.admin, cfg))
        self.out = redirect_stdout(io.StringIO())
        self.log = self.out.__enter__()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.out.__exit__(None, None, None)
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, headers, body=b""):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        s.connect(self.path)
        head = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        s.sendall(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n{head}\r\n".encode() + body)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        head, _, payload = data.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        hdrs = {k.lower(): v.strip() for k, _, v in (h.partition(":") for h in lines[1:])}
        return int(lines[0].split()[1]), hdrs, payload

    def good(self, **extra):
        return {"Origin": ORIGIN, "Tailscale-User-Login": USER, "X-Xeon-Admin": "1", **extra}

    def test_get_with_cors(self):
        code, hdrs, body = self.request("GET", "/api/overview", self.good())
        self.assertEqual(code, 200)
        self.assertEqual(hdrs["access-control-allow-origin"], ORIGIN)
        self.assertEqual(json.loads(body)["hostname"], "x")

    def test_marker_header_required(self):
        headers = self.good()
        del headers["X-Xeon-Admin"]
        self.assertEqual(self.request("GET", "/api/services", headers)[0], 403)

    def test_other_origin_gets_no_cors_and_no_data(self):
        code, hdrs, body = self.request("GET", "/api/overview", self.good(Origin="https://evil.example"))
        self.assertEqual(code, 403)
        self.assertNotIn("access-control-allow-origin", hdrs)
        self.assertNotIn(b"hostname", body)

    def test_preflight(self):
        code, hdrs, _ = self.request("OPTIONS", "/api/action", {"Origin": ORIGIN, "Tailscale-User-Login": USER})
        self.assertEqual(code, 200)
        self.assertIn("X-Xeon-Admin", hdrs["access-control-allow-headers"])
        self.assertIn("X-Xeon-Unlock", hdrs["access-control-allow-headers"])

    def test_action_needs_json(self):
        code, _, _ = self.request("POST", "/api/action", self.good(), b"action=reboot")
        self.assertEqual(code, 400)

    def test_bad_log_query_is_400(self):
        self.assertEqual(self.request("GET", "/api/logs?limit=99999", self.good())[0], 400)

    def post(self, path, obj, **headers):
        code, _, body = self.request("POST", path, self.good(**{"Content-Type": "application/json", **headers}),
                                     json.dumps(obj).encode())
        return code, json.loads(body)

    def test_changes_need_the_password(self):
        restart = {"action": "unit", "verb": "restart", "unit": "cron.service"}
        code, answer = self.post("/api/action", restart)
        self.assertEqual((code, answer["locked"]), (401, True))
        self.assertEqual(self.post("/api/unlock", {"password": "wrong-pass-xyz"})[0], 401)
        code, answer = self.post("/api/unlock", {"password": "dev"})
        self.assertEqual(code, 200)
        token = answer["token"]
        self.assertEqual(self.post("/api/action", restart, **{"X-Xeon-Unlock": token})[0], 200)
        code, _, body = self.request("GET", "/api/unlocked", self.good(**{"X-Xeon-Unlock": token}))
        self.assertTrue(json.loads(body)["unlocked"])
        code, _, body = self.request("GET", "/api/overview", self.good(**{"X-Xeon-Unlock": token}))
        self.assertGreater(json.loads(body)["unlocked_for"], 0)
        self.assertNotIn("wrong-pass-xyz", self.log.getvalue())  # passwords are never printed

    def test_token_is_bound_to_the_login_and_lock_forgets_it(self):
        token = self.post("/api/unlock", {"password": "dev"})[1]["token"]
        time.sleep(2.1)  # the action cooldown
        restart = {"action": "unit", "verb": "restart", "unit": "cron.service"}
        self.assertEqual(self.post("/api/action", restart, **{"X-Xeon-Unlock": token,
                                                              "Tailscale-User-Login": "other@x"})[0], 401)
        self.assertEqual(self.post("/api/lock", {}, **{"X-Xeon-Unlock": token})[0], 200)
        self.assertEqual(self.post("/api/action", restart, **{"X-Xeon-Unlock": token})[0], 401)

    def test_wrong_passwords_are_limited(self):
        for _ in range(5):
            self.assertEqual(self.post("/api/unlock", {"password": "wrong"})[0], 401)
        code, answer = self.post("/api/unlock", {"password": "dev"})
        self.assertEqual(code, 429)
        self.assertGreater(answer["retry_after"], 0)

    def test_bmc_pass_is_one_use_one_action_and_needs_the_unlock(self):
        self.assertEqual(self.post("/api/grant", {"action": "reset"})[0], 401)
        token = self.post("/api/unlock", {"password": "dev"})[1]["token"]
        self.assertEqual(self.post("/api/grant", {"action": "rm"}, **{"X-Xeon-Unlock": token})[0], 400)
        code, answer = self.post("/api/grant", {"action": "reset"}, **{"X-Xeon-Unlock": token})
        self.assertEqual(code, 200)
        grant = answer["grant"]

        def redeem(action, login=USER):
            _, _, body = self.request("GET", f"/api/grant?action={action}",
                                      self.good(**{"X-Xeon-Grant": grant, "Tailscale-User-Login": login}))
            return json.loads(body)["valid"]
        self.assertFalse(redeem("power_off"), "only for the action it was made for")
        code, answer = self.post("/api/grant", {"action": "reset"}, **{"X-Xeon-Unlock": token})
        grant = answer["grant"]
        self.assertFalse(redeem("reset", "other@x"), "only for the login it was made for")
        grant = self.post("/api/grant", {"action": "reset"}, **{"X-Xeon-Unlock": token})[1]["grant"]
        self.assertTrue(redeem("reset"))
        self.assertFalse(redeem("reset"), "used up")

    def test_locking_cancels_passes_already_given(self):
        token = self.post("/api/unlock", {"password": "dev"})[1]["token"]
        grant = self.post("/api/grant", {"action": "reset"}, **{"X-Xeon-Unlock": token})[1]["grant"]
        self.post("/api/lock", {}, **{"X-Xeon-Unlock": token})
        _, _, body = self.request("GET", "/api/grant?action=reset", self.good(**{"X-Xeon-Grant": grant}))
        self.assertFalse(json.loads(body)["valid"])

    def test_helper_locked_means_unlock_again(self):
        token = self.post("/api/unlock", {"password": "dev"})[1]["token"]
        restart = {"action": "unit", "verb": "restart", "unit": "cron.service"}
        with mock.patch.object(self.admin, "_dev_result", return_value={"ok": False, "locked": True, "message": "x"}):
            code, answer = self.post("/api/action", restart, **{"X-Xeon-Unlock": token})
        self.assertEqual((code, answer["locked"]), (401, True))
        self.assertEqual(self.admin.tokens.check(token, USER), 0, "that token is dropped")

    def test_favorites_need_no_password(self):
        code, answer = self.post("/api/favorite", {"unit": "cron.service", "on": True})
        self.assertEqual((code, answer["favorites"]), (200, ["cron.service"]))
        code, _, body = self.request("GET", "/api/services", self.good())
        self.assertEqual(json.loads(body)["favorites"], ["cron.service"])
        self.assertEqual(self.post("/api/favorite", {"unit": "rm -rf.service", "on": True})[0], 400)


if __name__ == "__main__":
    unittest.main()
