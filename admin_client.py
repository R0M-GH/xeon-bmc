"""The Jetson's own reads from the xeon's admin API (agent/xeon_admin.py), server to server.

Two uses, both read-only:
- the alerts loop reads /api/overview (failed services, updates, the update job);
- before a destructive BMC power action, /api/grant redeems the one-use pass the browser got
  from the xeon after the unlock, so the power menu asks for the same password as the System
  tab. The Jetson never sees the unlock token itself.

The admin API only answers its dashboard page, so these requests say they come from it:
the dashboard's public origin (--public-url). Tailscale adds the Jetson owner's login.
"""

import http.client
import json
import ssl
import urllib.error
import urllib.request
from urllib.parse import quote

TIMEOUT_S = 4
MAX_RESPONSE_BYTES = 1 << 20
# From tailscale serve when the admin service behind it is down: the xeon is there but
# can't answer. Treated like no answer at all.
GATEWAY_DOWN = (502, 503, 504)


class AdminClient:
    def __init__(self, base_url, origin, timeout=TIMEOUT_S, opener=None):
        self.base = base_url.rstrip("/")
        self.origin = origin
        self.timeout = timeout
        ctx = ssl.create_default_context()  # Tailscale serve certs are real; verify them
        self._open = opener or urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)).open

    def _get(self, path, grant=None):
        headers = {"Origin": self.origin, "X-Xeon-Admin": "1", "Accept": "application/json"}
        if grant:
            headers["X-Xeon-Grant"] = grant
        req = urllib.request.Request(self.base + path, headers=headers)
        with self._open(req, timeout=self.timeout) as r:
            data = json.loads(r.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace"))
        if not isinstance(data, dict):
            raise ValueError("unexpected answer")
        return data

    def overview(self):
        """The admin overview, or None if the xeon didn't answer."""
        try:
            return self._get("/api/overview")
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def check_grant(self, grant, action):
        """-> "ok" (a good pass for this action, now used up), "locked" (none, or not good),
        "unreachable" (the xeon or its admin service isn't answering), or "error" (it answered,
        but not usefully, e.g. a configuration mismatch). Only "ok" is ever a yes; the caller
        decides what "unreachable" may allow, with its own evidence that the OS is down."""
        if not isinstance(grant, str) or len(grant) > 100:
            grant = None
        try:
            data = self._get("/api/grant?action=" + quote(str(action), safe=""), grant)
        except urllib.error.HTTPError as e:
            return "unreachable" if e.code in GATEWAY_DOWN else "error"
        except urllib.error.URLError as e:
            # Certificate problems are a configuration error, not an absent xeon.
            return "error" if isinstance(e.reason, ssl.SSLError) else "unreachable"
        except (TimeoutError, ConnectionError):
            return "unreachable"
        except (OSError, ValueError, http.client.HTTPException):
            return "error"
        return "ok" if data.get("valid") is True else "locked"
