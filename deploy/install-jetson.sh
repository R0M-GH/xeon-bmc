#!/usr/bin/env bash
# Install or update the Xeon BMC dashboard on the Jetson.
#
#   cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh
#
# - copies the app to /opt/xeon-bmc
# - asks for the read-only BMC user's password once (input hidden) and stores it
#   root-only in /etc/xeon-bmc/bmc-password. Re-run with RESET_PASSWORD=1 to change it.
# - installs ipmitool if missing (the default data source; Redfish needs a license)
# - installs and starts the xeon-bmc systemd service (127.0.0.1:8765), polling the
#   xeon's host agent (AGENT_URL) and with machine controls on (ENABLE_CONTROLS=0 to turn off)
# - shows the Terminal tab for the xeon's web terminal (TERM_URL; ENABLE_TERM=0 to hide it)
# - shows the System tab's software sections for the xeon's admin API (ADMIN_URL, COCKPIT_URL;
#   ENABLE_ADMIN=0 to hide them); BMC power actions then ask for the same password
# - alerts to the installed app (Web Push): needs python3-cryptography, installed if missing
# - publishes it to the tailnet only with `tailscale serve` on HTTPS port 8443
#   (port 443 is left alone; T3 Code uses it). Never Funnel.
set -euo pipefail

BMC_HOST="${BMC_HOST:-192.168.137.50}"
BMC_USER="${BMC_USER:-dashboard}"
PORT="${PORT:-8765}"
TS_HTTPS_PORT="${TS_HTTPS_PORT:-8443}"
APP_DIR=/opt/xeon-bmc
CONF_DIR=/etc/xeon-bmc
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

if ! command -v ipmitool >/dev/null; then
  echo "==> Installing ipmitool"
  apt-get install -y ipmitool
fi
if ! python3 -c 'import cryptography' 2>/dev/null; then
  echo "==> Installing python3-cryptography (for alerts)"
  apt-get install -y python3-cryptography
fi

echo "==> Installing app to $APP_DIR"
install -d -m 755 "$APP_DIR"
install -m 644 "$SRC_DIR"/xeon_bmc.py "$SRC_DIR"/ipmi_source.py "$SRC_DIR"/bmc_common.py \
  "$SRC_DIR"/web.py "$SRC_DIR"/demo_source.py "$SRC_DIR"/agent_client.py \
  "$SRC_DIR"/admin_client.py "$SRC_DIR"/alerts.py "$SRC_DIR"/push.py \
  "$SRC_DIR"/index.html "$SRC_DIR"/host_info.json "$APP_DIR/"
install -d -m 755 "$APP_DIR/static"
install -m 644 "$SRC_DIR"/static/* "$APP_DIR/static/"

echo "==> Writing $CONF_DIR/config"
install -d -m 700 "$CONF_DIR"
# The xeon's task-manager agent (deploy/install-xeon-agent.sh), same tailnet.
AGENT_URL="${AGENT_URL:-https://xeon.${TS_NAME#*.}:8766/api/host}"
# Machine controls (power / reset / identify, each confirmed in the UI). Rom asked
# for them on 2026-10-16; they need the BMC account at Operator level to work.
# Only this Tailscale login may use them (tailscale serve sets Tailscale-User-Login).
CONTROL_USER="${CONTROL_USER:-$(tailscale status --self --json | python3 -c \
  'import sys, json; d = json.load(sys.stdin); print(d["User"][str(d["Self"]["UserID"])]["LoginName"])' 2>/dev/null)}" || true
EXTRA_ARGS=""
if [ "${ENABLE_CONTROLS:-1}" = "1" ]; then
  if [ -n "$CONTROL_USER" ]; then
    EXTRA_ARGS="--enable-controls --control-user $CONTROL_USER"
    echo "==> Machine controls on, allowed for Tailscale user: $CONTROL_USER"
  else
    echo "==> Could not read your Tailscale login; machine controls stay off" >&2
  fi
fi
# The xeon's web terminal (deploy/install-xeon-term.sh). The browser connects to it
# directly; this only tells the page where it is and allows it in the CSP.
if [ "${ENABLE_TERM:-1}" = "1" ]; then
  TERM_URL="${TERM_URL:-wss://xeon.${TS_NAME#*.}:8767/term}"
  EXTRA_ARGS="${EXTRA_ARGS:+$EXTRA_ARGS }--term-url $TERM_URL"
  echo "==> Terminal tab on: $TERM_URL"
fi
# The xeon's admin API (deploy/install-xeon-admin.sh) for the System tab, and Cockpit for
# its links. Like the terminal, the browser talks to the xeon directly.
if [ "${ENABLE_ADMIN:-1}" = "1" ]; then
  ADMIN_URL="${ADMIN_URL:-https://xeon.${TS_NAME#*.}:8768}"
  COCKPIT_URL="${COCKPIT_URL:-https://xeon.${TS_NAME#*.}:9090}"
  EXTRA_ARGS="${EXTRA_ARGS:+$EXTRA_ARGS }--admin-url $ADMIN_URL --cockpit-url $COCKPIT_URL"
  echo "==> System tab on: $ADMIN_URL (Cockpit links: $COCKPIT_URL)"
fi
# This dashboard's own address: the Origin it uses when it asks the xeon's admin API about
# alerts and the unlock, and the contact in its alert signatures.
EXTRA_ARGS="${EXTRA_ARGS:+$EXTRA_ARGS }--public-url https://$TS_NAME:$TS_HTTPS_PORT"
cat > "$CONF_DIR/config" <<EOF
BMC_HOST=$BMC_HOST
BMC_USER=$BMC_USER
PORT=$PORT
ALLOW_HOST=$TS_NAME
AGENT_URL=$AGENT_URL
EXTRA_ARGS=$EXTRA_ARGS
EOF
chmod 600 "$CONF_DIR/config"

if [ ! -s "$CONF_DIR/bmc-password" ] || [ "${RESET_PASSWORD:-0}" = "1" ]; then
  IFS= read -r -s -p "Password for BMC user '$BMC_USER' (input hidden): " pw
  echo
  if [ -z "$pw" ]; then
    echo "Empty password, aborting." >&2
    exit 1
  fi
  (umask 077 && printf '%s' "$pw" > "$CONF_DIR/bmc-password")
  unset pw
fi
chown root:root "$CONF_DIR/bmc-password"
chmod 600 "$CONF_DIR/bmc-password"

echo "==> Installing and starting xeon-bmc.service"
install -m 644 "$SRC_DIR/deploy/xeon-bmc.service" /etc/systemd/system/xeon-bmc.service
systemctl daemon-reload
systemctl enable xeon-bmc.service >/dev/null
systemctl restart xeon-bmc.service

echo "==> Publishing to the tailnet: https://$TS_NAME:$TS_HTTPS_PORT/"
tailscale serve --bg --https="$TS_HTTPS_PORT" "http://127.0.0.1:$PORT"

sleep 10  # first poll also walks inventory and logs
systemctl --no-pager --lines=8 status xeon-bmc.service || true
echo
if curl -fsS -m 5 "http://127.0.0.1:$PORT/api/state" | python3 -c \
  'import sys, json; b = json.load(sys.stdin)["bmc"]; print("BMC reachable:", b["reachable"], "| error:", b["error"])'; then
  :
else
  echo "Dashboard did not answer yet; check: journalctl -u xeon-bmc -n 50" >&2
fi
echo "Open: https://$TS_NAME:$TS_HTTPS_PORT/"
