#!/usr/bin/env bash
# Install or update the web terminal (the dashboard's Terminal tab) on the xeon.
#
#   cd ~/xeon-bmc && sudo ./deploy/install-xeon-term.sh
#
# - copies agent/xeon_term.py and agent/xeon_unlock.py (password unlock) to /opt/xeon-bmc
# - writes /etc/xeon-term/config: this machine's Tailscale name (ALLOW_HOST), the
#   dashboard page allowed to open terminals (ALLOW_ORIGIN, default the Jetson's
#   https://rom-jetson.<tailnet>:8443) and your Tailscale login (ALLOW_USER)
# - installs and starts xeon-term.service as the user who ran sudo, listening on the Unix
#   socket /run/xeon-term/term.sock (no TCP port)
# - publishes it to the tailnet only with `tailscale serve` on HTTPS port 8767. Never Funnel.
#
# Running this from the Terminal tab itself works, but the restart ends that terminal.
set -euo pipefail

SOCK=/run/xeon-term/term.sock  # fixed in xeon-term.service
TS_HTTPS_PORT="${TS_HTTPS_PORT:-8767}"
APP_DIR=/opt/xeon-bmc
CONF_DIR=/etc/xeon-term
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_AS="${RUN_AS:-${SUDO_USER:-}}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi
if [ -z "$RUN_AS" ] || ! id -u -- "$RUN_AS" >/dev/null 2>&1 || [ "$(id -u -- "$RUN_AS")" -eq 0 ]; then
  echo "Run it with sudo from your own account (or set RUN_AS=<user>); terminals never run as root." >&2
  exit 1
fi

TS_JSON="$(tailscale status --self --json)" || true
TS_NAME="$(printf '%s' "$TS_JSON" | python3 -c \
  'import sys, json; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)" || true
if [ -z "$TS_NAME" ]; then
  echo "Could not read this machine's Tailscale name. Is Tailscale up?" >&2
  exit 1
fi
ALLOW_ORIGIN="${ALLOW_ORIGIN:-https://rom-jetson.${TS_NAME#*.}:8443}"
ALLOW_USER="${ALLOW_USER:-$(printf '%s' "$TS_JSON" | python3 -c \
  'import sys, json; d = json.load(sys.stdin); print(d["User"][str(d["Self"]["UserID"])]["LoginName"])' 2>/dev/null)}" || true
if [ -z "$ALLOW_USER" ]; then
  echo "Could not read your Tailscale login; set ALLOW_USER=<login> and run again." >&2
  exit 1
fi

echo "==> Installing xeon_term.py and xeon_unlock.py to $APP_DIR"
install -d -m 755 "$APP_DIR"
install -m 644 "$SRC_DIR/agent/xeon_term.py" "$SRC_DIR/agent/xeon_unlock.py" "$APP_DIR/"

echo "==> Writing $CONF_DIR/config"
install -d -m 755 "$CONF_DIR"
cat > "$CONF_DIR/config" <<CONF
ALLOW_HOST=$TS_NAME
ALLOW_ORIGIN=$ALLOW_ORIGIN
ALLOW_USER=$ALLOW_USER
CONF
chmod 644 "$CONF_DIR/config"
echo "    page allowed: $ALLOW_ORIGIN"
echo "    Tailscale login allowed: $ALLOW_USER"
echo "    shells run as: $RUN_AS"

echo "==> Installing and starting xeon-term.service"
RUN_AS="$(id -un -- "$RUN_AS")"  # a name, never a number
sed "s/^User=.*/User=$RUN_AS/" "$SRC_DIR/deploy/xeon-term.service" > /etc/systemd/system/xeon-term.service
chmod 644 /etc/systemd/system/xeon-term.service
systemctl daemon-reload
systemctl enable xeon-term.service >/dev/null
systemctl restart xeon-term.service

echo "==> Publishing to the tailnet: wss://$TS_NAME:$TS_HTTPS_PORT/term"
tailscale serve --bg --https="$TS_HTTPS_PORT" "unix:$SOCK"

sleep 2
systemctl --no-pager --lines=5 status xeon-term.service || true
echo
# Both must be refused: root (like tailscaled) without the dashboard's Origin, and
# $RUN_AS's own programs no matter what they send. Proves the locks are on.
as_root="$(curl -s -m 5 --unix-socket "$SOCK" http://localhost/term)" || true
as_user="$(sudo -u "$RUN_AS" curl -s -m 5 --unix-socket "$SOCK" -H "Origin: $ALLOW_ORIGIN" \
  -H "Tailscale-User-Login: $ALLOW_USER" http://localhost/term)" || true
if [ "$as_root" = "origin not allowed" ] && [ "$as_user" = "not proxied by tailscaled" ]; then
  echo "Check passed: other web pages and local programs are refused."
else
  echo "Unexpected answers: root='$as_root' $RUN_AS='$as_user'. Check: journalctl -u xeon-term -n 50" >&2
fi
echo "Open the dashboard's Terminal tab: $ALLOW_ORIGIN/#terminal"
