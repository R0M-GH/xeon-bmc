"""Polls xeon_agent.py (CPU/RAM/disk/network use on the xeon) over Tailscale HTTPS."""

import json
import ssl
import time
import urllib.request

AGENT_TIMEOUT = 5  # seconds
MAX_RESPONSE_BYTES = 1 << 20
REQUIRED = {"cpu": dict, "memory": dict, "disks": list, "filesystems": list, "net": list, "procs": list}


def fetch(url, ctx, timeout=AGENT_TIMEOUT):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace"))


def valid(data):
    """Basic shape check so a broken or hostile agent can't break the UI."""
    if not isinstance(data, dict) or any(not isinstance(data.get(k), t) for k, t in REQUIRED.items()):
        return False
    return isinstance(data["cpu"].get("sockets"), list) and isinstance(data["cpu"].get("per_cpu_pct"), list)


def agent_loop(state, url, interval, stop):
    """Keep state["host"] fresh. The xeon being off is normal: host becomes None.
    host_down_since says when it stopped answering, but only once it has answered at least once:
    a wrong address or an agent that never ran is no evidence the OS went down (power actions
    use it as such, see web.py)."""
    ctx = ssl.create_default_context()  # Tailscale serve certs are real; verify them
    down_since, seen_up = None, False
    while not stop.is_set():
        try:
            data = fetch(url, ctx)
            if not valid(data):
                raise ValueError("unexpected agent response")
            down_since, seen_up = None, True
            state.set("host", data)
            state.update(host_error=None, host_down_since=None)
        except Exception as e:  # unreachable, TLS, JSON: show it, keep polling
            if seen_up:
                down_since = down_since or time.time()
            state.set("host", None)
            state.update(host_error=f"{type(e).__name__}: {str(e)[:100]}", host_down_since=down_since)
        stop.wait(interval)
