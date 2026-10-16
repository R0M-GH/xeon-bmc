#!/usr/bin/env bash
# Install or update the Xeon host agent (read-only task manager) on the xeon.
#
#   cd ~/xeon-bmc && sudo ./deploy/install-xeon-agent.sh
#
# - copies agent/xeon_agent.py to /opt/xeon-bmc
# - writes /etc/xeon-agent/config with this machine's Tailscale name (ALLOW_HOST)
# - installs and starts the xeon-agent systemd service (127.0.0.1:8766)
# - publishes it to the tailnet only with `tailscale serve` on HTTPS port 8766
#   (port 443 is left alone; T3 Code uses it). Never Funnel.
set -euo pipefail

PORT=8766  # fixed in xeon-agent.service (the agent's default port)
TS_HTTPS_PORT="${TS_HTTPS_PORT:-8766}"
APP_DIR=/opt/xeon-bmc
CONF_DIR=/etc/xeon-agent
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

TS_NAME="$(tailscale status --self --json | python3 -c \
  'import sys, json; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')" || true
if [ -z "$TS_NAME" ]; then
  echo "Could not read this machine's Tailscale name. Is Tailscale up?" >&2
  exit 1
fi

echo "==> Installing agent to $APP_DIR"
install -d -m 755 "$APP_DIR"
install -m 644 "$SRC_DIR/agent/xeon_agent.py" "$APP_DIR/"

echo "==> Writing $CONF_DIR/config"
install -d -m 755 "$CONF_DIR"
cat > "$CONF_DIR/config" <<CONF
ALLOW_HOST=$TS_NAME
CONF
chmod 644 "$CONF_DIR/config"

echo "==> Installing and starting xeon-agent.service"
install -m 644 "$SRC_DIR/deploy/xeon-agent.service" /etc/systemd/system/xeon-agent.service
systemctl daemon-reload
systemctl enable xeon-agent.service >/dev/null
systemctl restart xeon-agent.service

echo "==> Publishing to the tailnet: https://$TS_NAME:$TS_HTTPS_PORT/api/host"
tailscale serve --bg --https="$TS_HTTPS_PORT" "http://127.0.0.1:$PORT"

sleep 3  # first sample plus one interval, so rates are filled in
systemctl --no-pager --lines=8 status xeon-agent.service || true
echo
if curl -fsS -m 5 "http://127.0.0.1:$PORT/api/host" | python3 -c '
import sys, json
d = json.load(sys.stdin)
m = d["memory"]
print("%s | %s | CPU %.1f%% on %d CPUs, %d sockets | RAM %.1f/%.1f GiB, %d NUMA nodes | %d procs listed" % (
    d["hostname"], d["os"], d["cpu"]["total_pct"], len(d["cpu"]["per_cpu_pct"]),
    len(d["cpu"]["sockets"]), m["used_bytes"] / 2**30, m["total_bytes"] / 2**30,
    len(m["nodes"]), len(d["procs"])))'; then
  :
else
  echo "Agent did not answer yet; check: journalctl -u xeon-agent -n 50" >&2
fi
echo "Tailnet URL: https://$TS_NAME:$TS_HTTPS_PORT/api/host"
