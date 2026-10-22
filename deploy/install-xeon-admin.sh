#!/usr/bin/env bash
# Install or update the admin API for the dashboard's System tab, on the xeon.
#
#   cd ~/xeon-bmc && sudo ./deploy/install-xeon-admin.sh
#
# - creates the system user xeon-admin (no login, no home) if missing
# - copies xeon_admin.py, xeon_term.py (shared locks), xeon_unlock.py (password unlock) and
#   xeon_admin_helper.py to /opt/xeon-bmc
# - installs the root helper as /usr/local/sbin/xeon-admin-helper (root:root 0755) and ONE
#   sudo rule, checked with visudo first: xeon-admin may run that helper, nothing else
# - writes /etc/xeon-admin/config: Tailscale name, dashboard origin, your Tailscale login
# - writes /etc/xeon-admin/unlock-user: the account whose password unlocks changes (you, the
#   account that ran sudo; UNLOCK_USER=<name> to pick another)
# - installs and starts xeon-admin.service (Unix socket /run/xeon-admin/admin.sock)
# - publishes it to the tailnet only with `tailscale serve` on HTTPS port 8768. Never Funnel.
# - checks the locks without changing anything (see the end), and offers to test your password
#
# Undo: sudo ./deploy/install-xeon-admin.sh --uninstall
set -euo pipefail

SOCK=/run/xeon-admin/admin.sock  # fixed in xeon-admin.service
TS_HTTPS_PORT="${TS_HTTPS_PORT:-8768}"
APP_DIR=/opt/xeon-bmc
CONF_DIR=/etc/xeon-admin
HELPER=/usr/local/sbin/xeon-admin-helper
SUDOERS=/etc/sudoers.d/xeon-admin
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

if [ "${1:-}" = "--uninstall" ]; then
  tailscale serve --https="$TS_HTTPS_PORT" off 2>/dev/null || true
  systemctl disable --now xeon-admin.service 2>/dev/null || true
  rm -f /etc/systemd/system/xeon-admin.service "$SUDOERS" "$HELPER" "$APP_DIR/xeon_admin.py" "$APP_DIR/xeon_admin_helper.py"
  rm -rf "$CONF_DIR" /run/xeon-admin-helper
  systemctl daemon-reload
  echo "Removed. Left in place: the xeon-admin user (userdel xeon-admin), favorites in"
  echo "/var/lib/xeon-admin, and $APP_DIR/xeon_unlock.py (the terminal uses it too)."
  exit 0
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

UNLOCK_USER="${UNLOCK_USER:-${SUDO_USER:-}}"
if [ -z "$UNLOCK_USER" ] || ! id "$UNLOCK_USER" >/dev/null 2>&1 || [ "$(id -u "$UNLOCK_USER")" -lt 1000 ]; then
  echo "Run this with sudo from your own account (or set UNLOCK_USER=<name>): its password unlocks changes." >&2
  exit 1
fi

echo "==> System user xeon-admin"
if ! id xeon-admin >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin xeon-admin
fi
shell="$(getent passwd xeon-admin | cut -d: -f7)"
if [ "$shell" != /usr/sbin/nologin ] && [ "$shell" != /bin/false ] || [ "$(id -u xeon-admin)" -ge 1000 ]; then
  echo "A xeon-admin account already exists and looks like a real login ($shell). Not touching it." >&2
  exit 1
fi

echo "==> Installing the service to $APP_DIR and the root helper to $HELPER"
# Root-owned and not writable by anyone else: xeon-admin imports its rules from here.
install -d -o root -g root -m 755 "$APP_DIR"
chown root:root "$APP_DIR" && chmod go-w "$APP_DIR"
install -o root -g root -m 644 "$SRC_DIR/agent/xeon_admin.py" "$SRC_DIR/agent/xeon_term.py" \
  "$SRC_DIR/agent/xeon_unlock.py" "$SRC_DIR/agent/xeon_admin_helper.py" "$APP_DIR/"
install -o root -g root -m 755 "$SRC_DIR/agent/xeon_admin_helper.py" "$HELPER"

echo "==> sudo rule: xeon-admin may run $HELPER only"
tmp="$(mktemp)"
printf '# Installed by xeon-bmc deploy/install-xeon-admin.sh. The helper checks its own arguments.\nxeon-admin ALL=(root) NOPASSWD: %s\n' "$HELPER" > "$tmp"
if ! visudo -cf "$tmp" >/dev/null; then
  rm -f "$tmp"
  echo "visudo rejected the sudo rule; nothing changed in /etc/sudoers.d" >&2
  exit 1
fi
install -o root -g root -m 440 "$tmp" "$SUDOERS"
rm -f "$tmp"

echo "==> Writing $CONF_DIR/config"
install -d -m 755 "$CONF_DIR"
cat > "$CONF_DIR/config" <<CONF
ALLOW_HOST=$TS_NAME
ALLOW_ORIGIN=$ALLOW_ORIGIN
ALLOW_USER=$ALLOW_USER
CONF
chmod 644 "$CONF_DIR/config"
# The helper reads this (root's file, not writable by others) to know whose password to check.
printf '%s\n' "$UNLOCK_USER" > "$CONF_DIR/unlock-user"
chown root:root "$CONF_DIR/unlock-user"
chmod 644 "$CONF_DIR/unlock-user"
echo "    page allowed: $ALLOW_ORIGIN"
echo "    Tailscale login allowed: $ALLOW_USER"
echo "    changes unlock with the password of: $UNLOCK_USER"

echo "==> Installing and starting xeon-admin.service"
install -m 644 "$SRC_DIR/deploy/xeon-admin.service" /etc/systemd/system/xeon-admin.service
systemctl daemon-reload
systemctl enable xeon-admin.service >/dev/null
systemctl restart xeon-admin.service

echo "==> Publishing to the tailnet: https://$TS_NAME:$TS_HTTPS_PORT/"
tailscale serve --bg --https="$TS_HTTPS_PORT" "unix:$SOCK"

sleep 2
systemctl --no-pager --lines=5 status xeon-admin.service || true
echo
msg() { python3 -c 'import sys, json; print(json.loads(sys.stdin.read() or "{}").get("message", "?"))' 2>/dev/null || echo "?"; }
# 1. root (like tailscaled) without the dashboard's Origin: refused.
c1="$(curl -s -m 5 --unix-socket "$SOCK" -H 'X-Xeon-Admin: 1' http://localhost/api/overview | msg)"
# 2. xeon-admin itself, perfect headers: refused (only tailscaled may connect).
c2="$(sudo -u xeon-admin curl -s -m 5 --unix-socket "$SOCK" -H "Origin: $ALLOW_ORIGIN" \
  -H "Tailscale-User-Login: $ALLOW_USER" -H 'X-Xeon-Admin: 1' http://localhost/api/overview 2>/dev/null | msg)"
# 3. the sudo rule works for xeon-admin, and the helper itself refuses changes until a right
#    password (it never gets as far as the unit, which doesn't exist anyway).
"$HELPER" lock >/dev/null 2>&1 || true
c3="$(sudo -u xeon-admin sudo -n "$HELPER" unit restart xeon-selftest-missing.service 2>/dev/null | msg)"
# 4. any other account (nobody) can't use the helper: sudo refuses before it runs.
#    Harmless on purpose: even if it ran, a missing unit changes nothing.
c4="$(sudo -u nobody sudo -n "$HELPER" unit restart xeon-selftest-missing.service 2>&1 | head -1)"
# 5. the password check works end to end (stdin through sudo to unix_chkpwd) and says no to
#    a wrong one. That counts as one wrong try, so the count is cleared before and after.
rm -f /run/xeon-admin-helper/fails.json
c5="$(printf '%s' 'xeon-selftest-not-the-password' | sudo -u xeon-admin sudo -n "$HELPER" checkpw 2>/dev/null | msg)"
rm -f /run/xeon-admin-helper/fails.json
echo "Checks:"
echo "  root without the dashboard's Origin -> $c1"
echo "  xeon-admin with perfect headers (not tailscaled) -> $c2"
echo "  xeon-admin asks the helper for a change while locked -> $c3"
echo "  nobody asks the helper -> $c4"
echo "  a wrong password -> $c5"
if [ "$c1" = "origin not allowed" ] && [ "$c2" = "not proxied by tailscaled" ] \
   && [[ "$c3" == "locked: enter your password first" ]] && [[ "$c4" != *'"ok"'* ]] && [ "$c5" = "wrong password" ]; then
  echo "All checks passed."
else
  echo "Some checks didn't match. Nothing was changed by them; see journalctl -u xeon-admin -n 50" >&2
fi

# Optional: prove your real password unlocks (it's sent to the helper on stdin, never stored).
if [ -t 0 ]; then
  IFS= read -r -s -p "Type $UNLOCK_USER's password to test the unlock (or just press Enter to skip): " pw || pw=""
  echo
  if [ -n "$pw" ]; then
    c6="$(printf '%s' "$pw" | sudo -u xeon-admin sudo -n "$HELPER" checkpw 2>/dev/null | msg)"
    echo "  your password -> $c6"
    "$HELPER" lock >/dev/null 2>&1 || true  # that test shouldn't leave the helper unlocked
  fi
  unset pw
fi
echo "Open the dashboard's System tab: $ALLOW_ORIGIN/#system"
