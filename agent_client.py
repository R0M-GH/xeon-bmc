"""Polls xeon_agent.py (CPU/RAM/disk/network use on the xeon) over Tailscale HTTPS."""

import json
import ssl
import urllib.request

AGENT_TIMEOUT = 5  # seconds


def fetch(url, ctx, timeout=AGENT_TIMEOUT):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def agent_loop(state, url, interval, stop):
    """Keep state["host"] fresh. The xeon being off is normal: host becomes None."""
    ctx = ssl.create_default_context()  # Tailscale serve certs are real; verify them
    while not stop.is_set():
        try:
            data = fetch(url, ctx)
            if not isinstance(data, dict):
                raise ValueError("unexpected agent response")
            state.set("host", data)
            state.update(host_error=None)
        except Exception as e:  # unreachable, TLS, JSON: show it, keep polling
            state.set("host", None)
            state.update(host_error=f"{type(e).__name__}: {str(e)[:100]}")
        stop.wait(interval)
