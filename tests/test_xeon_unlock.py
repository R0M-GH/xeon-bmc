"""Tests for agent/xeon_unlock.py: the password check, tokens and the wrong-password limit."""

import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))
import xeon_unlock as xu  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Chkpwd(unittest.TestCase):
    def fake(self, code):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, code, b"", b"")
        return run, calls

    def test_password_goes_on_stdin_with_a_nul_never_in_argv(self):
        run, calls = self.fake(0)
        self.assertTrue(xu.chkpwd("rom", "s3cret pw", run=run))
        argv, kw = calls[0]
        self.assertEqual(argv, [xu.UNIX_CHKPWD, "rom", "nonull"])
        self.assertEqual(kw["input"], b"s3cret pw\0")
        self.assertNotIn("s3cret pw", " ".join(argv))

    def test_wrong_password(self):
        run, _ = self.fake(7)  # PAM_AUTH_ERR
        self.assertFalse(xu.chkpwd("rom", "nope", run=run))

    def test_bad_shapes_never_reach_the_helper(self):
        run, calls = self.fake(0)
        for bad in ("", None, 123, "a\0b", "x" * (xu.MAX_PASSWORD_BYTES + 1), "é" * 300):
            self.assertFalse(xu.chkpwd("rom", bad, run=run), repr(bad)[:20])
        self.assertEqual(calls, [])

    def test_helper_missing_or_hung_is_a_no(self):
        def gone(argv, **kw):
            raise FileNotFoundError(argv[0])

        def hung(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 15)
        self.assertFalse(xu.chkpwd("rom", "pw", run=gone))
        self.assertFalse(xu.chkpwd("rom", "pw", run=hung))


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.tokens = xu.Tokens(idle_s=900, max_age_s=3600, max_tokens=3, clock=self.clock)

    def test_valid_for_the_same_login_only(self):
        token, left = self.tokens.issue("rom@github")
        self.assertEqual(left, 900)
        self.assertGreater(self.tokens.check(token, "rom@github"), 0)
        self.assertEqual(self.tokens.check(token, "someone@else"), 0)
        self.assertEqual(self.tokens.check("x" * 43, "rom@github"), 0)
        self.assertEqual(self.tokens.check(None, "rom@github"), 0)

    def test_fifteen_idle_minutes_lock_again_and_use_extends(self):
        token, _ = self.tokens.issue("rom")
        self.clock.t += 800
        self.assertEqual(self.tokens.check(token, "rom"), 900)  # used: 15 minutes from now
        self.clock.t += 800
        self.assertGreater(self.tokens.check(token, "rom", touch=False), 0)
        self.clock.t += 200
        self.assertEqual(self.tokens.check(token, "rom"), 0)

    def test_never_longer_than_max_age(self):
        token, _ = self.tokens.issue("rom")
        for _ in range(5):
            self.clock.t += 800
            self.tokens.check(token, "rom")
        self.assertEqual(self.tokens.check(token, "rom"), 0)  # 4000 s > 3600 s

    def test_revoke_and_cap(self):
        a, _ = self.tokens.issue("rom")
        self.tokens.revoke(a)
        self.assertEqual(self.tokens.check(a, "rom"), 0)
        first, _ = self.tokens.issue("rom")
        self.clock.t += 1
        others = [self.tokens.issue("rom")[0] for _ in range(3)]
        self.assertEqual(self.tokens.check(first, "rom"), 0, "oldest dropped at the cap")
        self.assertTrue(all(self.tokens.check(t, "rom") for t in others))


class GrantTests(unittest.TestCase):
    def test_one_use_one_action_one_login_one_minute(self):
        clock = Clock()
        g = xu.Grants(ttl_s=60, clock=clock)
        a, _ = g.issue("rom", "reset")
        self.assertFalse(g.redeem(a, "rom", "power_off"))
        self.assertFalse(g.redeem(a, "rom", "reset"), "a wrong try uses it up too")
        b, _ = g.issue("rom", "reset")
        self.assertFalse(g.redeem(b, "other", "reset"))
        c, _ = g.issue("rom", "reset")
        clock.t += 61
        self.assertFalse(g.redeem(c, "rom", "reset"))
        d, _ = g.issue("rom", "reset")
        self.assertTrue(g.redeem(d, "rom", "reset"))
        self.assertFalse(g.redeem(d, "rom", "reset"))
        self.assertFalse(g.redeem(None, "rom", "reset"))

    def test_non_ascii_logins_work(self):
        t = xu.Tokens()
        token, _ = t.issue("röm@example.com")
        self.assertGreater(t.check(token, "röm@example.com"), 0)
        self.assertEqual(t.check(token, "rom@example.com"), 0)


class LimiterTests(unittest.TestCase):
    def test_five_failures_wait_until_the_oldest_ages_out(self):
        clock = Clock()
        lim = xu.FailLimiter(limit=5, window_s=600, clock=clock)
        for _ in range(4):
            lim.failed()
            clock.t += 10
        self.assertEqual(lim.wait_s(), 0)
        lim.failed()
        self.assertGreater(lim.wait_s(), 500)
        clock.t += 570
        self.assertEqual(lim.wait_s(), 0)

    def test_success_clears(self):
        lim = xu.FailLimiter(limit=2, window_s=600, clock=Clock())
        lim.failed()
        lim.succeeded()
        lim.failed()
        self.assertEqual(lim.wait_s(), 0)


if __name__ == "__main__":
    unittest.main()
