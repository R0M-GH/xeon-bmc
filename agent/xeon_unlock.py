"""Password unlock for the xeon's terminal and admin API, the way sudo does it.

Rom types his own login password (the one sudo asks for). It's checked by pam_unix's
helper, /usr/sbin/unix_chkpwd, which reads /etc/shadow for us: root may check any user,
anyone else only themselves (it drops its shadow group otherwise). The password is never
stored, logged or put in argv; it goes to unix_chkpwd on stdin.

A right password gets a random token, bound to the Tailscale login that asked. A token
lasts IDLE_S after its last use (like sudo's 15 minutes), never longer than MAX_AGE_S, and
lives only in this process's memory: restarting the service locks everything again.
"""

import hashlib
import hmac
import secrets
import subprocess
import threading
import time

UNIX_CHKPWD = "/usr/sbin/unix_chkpwd"
IDLE_S = 15 * 60
MAX_AGE_S = 12 * 3600
MAX_TOKENS = 16
MAX_PASSWORD_BYTES = 512
FAIL_LIMIT = 5  # wrong passwords ...
FAIL_WINDOW_S = 10 * 60  # ... within this long lock unlocking until the oldest ages out
CHKPWD_TIMEOUT_S = 15


def password_ok(password):
    """Shape check before anything runs: a non-empty str, no NUL (the helper's
    terminator), at most MAX_PASSWORD_BYTES as UTF-8."""
    if not isinstance(password, str) or not password or "\0" in password:
        return False
    return len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES


def chkpwd(user, password, run=subprocess.run):
    """True if `password` is `user`'s login password, according to unix_chkpwd."""
    if not password_ok(password):
        return False
    try:
        r = run([UNIX_CHKPWD, user, "nonull"], input=password.encode("utf-8") + b"\0",
                capture_output=True, timeout=CHKPWD_TIMEOUT_S, check=False,
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


class FailLimiter:
    """At most FAIL_LIMIT wrong passwords per FAIL_WINDOW_S; a right one clears the count."""

    def __init__(self, limit=FAIL_LIMIT, window_s=FAIL_WINDOW_S, clock=time.monotonic):
        self.limit, self.window_s, self.clock = limit, window_s, clock
        self._fails = []
        self._lock = threading.Lock()

    def wait_s(self):
        """Seconds until another try is allowed; 0 if it is now."""
        with self._lock:
            now = self.clock()
            self._fails = [t for t in self._fails if now - t < self.window_s]
            if len(self._fails) < self.limit:
                return 0
            return max(1, int(self._fails[0] + self.window_s - now) + 1)

    def failed(self):
        with self._lock:
            self._fails.append(self.clock())

    def succeeded(self):
        with self._lock:
            self._fails = []


class Tokens:
    """Unlock tokens in memory. Stored by their SHA-256, so a lookup's timing says
    nothing useful about a real token."""

    def __init__(self, idle_s=IDLE_S, max_age_s=MAX_AGE_S, max_tokens=MAX_TOKENS, clock=time.monotonic):
        self.idle_s, self.max_age_s, self.max_tokens, self.clock = idle_s, max_age_s, max_tokens, clock
        self._by_hash = {}  # sha256 hex -> {"login", "issued", "expires"}
        self._lock = threading.Lock()

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()

    def _prune(self, now):
        self._by_hash = {k: v for k, v in self._by_hash.items() if v["expires"] > now}

    def issue(self, login):
        """-> (token, seconds it lasts if unused)."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._prune(now)
            while len(self._by_hash) >= self.max_tokens:  # drop the one closest to expiring
                del self._by_hash[min(self._by_hash, key=lambda k: self._by_hash[k]["expires"])]
            self._by_hash[self._key(token)] = {"login": login, "issued": now, "expires": now + self.idle_s}
        return token, self.idle_s

    def check(self, token, login, touch=True):
        """Seconds left on this token for this login (0 = not valid). touch=True counts as
        a use: the 15 minutes start again."""
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            return 0
        key = self._key(token)
        with self._lock:
            now = self.clock()
            self._prune(now)
            entry = self._by_hash.get(key)
            if entry is None or not hmac.compare_digest(str(entry["login"]).encode(), str(login).encode()):
                return 0
            if touch:
                entry["expires"] = min(entry["issued"] + self.max_age_s, now + self.idle_s)
            return max(1, int(entry["expires"] - now))

    def revoke(self, token):
        if isinstance(token, str):
            with self._lock:
                self._by_hash.pop(self._key(token), None)

    def active(self):
        """How many tokens are still good."""
        with self._lock:
            self._prune(self.clock())
            return len(self._by_hash)


class Grants:
    """One-use, one-action passes (60 s) the browser hands to the Jetson for a BMC power
    action, so the Jetson never sees the unlock token itself."""

    def __init__(self, ttl_s=60, max_grants=16, clock=time.monotonic):
        self.ttl_s, self.max_grants, self.clock = ttl_s, max_grants, clock
        self._by_hash = {}  # sha256 hex -> (login, action, expires)
        self._lock = threading.Lock()

    def issue(self, login, action):
        grant = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._by_hash = {k: v for k, v in self._by_hash.items() if v[2] > now}
            while len(self._by_hash) >= self.max_grants:
                del self._by_hash[min(self._by_hash, key=lambda k: self._by_hash[k][2])]
            self._by_hash[Tokens._key(grant)] = (login, action, now + self.ttl_s)
        return grant, self.ttl_s

    def clear(self):
        with self._lock:
            self._by_hash = {}

    def redeem(self, grant, login, action):
        """True once for a live grant issued to this login for this action; then it's gone."""
        if not isinstance(grant, str) or not 20 <= len(grant) <= 100:
            return False
        with self._lock:
            entry = self._by_hash.pop(Tokens._key(grant), None)
        if entry is None or entry[2] <= self.clock():
            return False
        return (hmac.compare_digest(str(entry[0]).encode(), str(login).encode())
                and hmac.compare_digest(str(entry[1]).encode(), str(action).encode()))
