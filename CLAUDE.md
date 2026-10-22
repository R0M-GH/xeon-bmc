# CLAUDE.md

Context for Claude Code working in this repo.

## What this is

Xeon BMC: a live dashboard for a Supermicro BMC plus the host itself, for Rom's dual-Xeon
workstation. Python standard library + one `ipmitool` binary, plain JS, no build step.

- `xeon_bmc.py`: entry point. Arg parsing, the Redfish client (only useful with a license),
  password handling, `--check`.
- `ipmi_source.py`: the default data source. Read-only `ipmitool -I lanplus -L USER` polls
  and parsers. Also the fixed list of machine-control commands (run with `-L OPERATOR`).
  Redfish on this board needs Supermicro's paid DCMS/OOB license (403 "Not licensed").
- `bmc_common.py` (State, constants, POST stages), `demo_source.py` (`--demo`),
  `web.py` (HTTP server: static allowlist, CSP, `/api/state`, `/api/control`),
  `agent_client.py` (polls the host agent).
- `agent/xeon_agent.py`: read-only task-manager agent that runs ON the xeon (reads /proc and
  /sys), serves `/api/host` on 127.0.0.1:8766, published with `tailscale serve`.
- `agent/xeon_term.py`: web terminal that runs ON the xeon as rom (`xeon-term.service`):
  login shells over a WebSocket (`/term` on the Unix socket `/run/xeon-term/term.sock`,
  published with `tailscale serve --https=8767 unix:...`). The dashboard's
  `--term-url` adds it to the CSP `connect-src` and shows the Terminal tab (`static/term.js`).
  The browser talks to the xeon directly; the Jetson never proxies shells. A shell needs rom's
  password first (or a 15-minute token from the last one): `agent/xeon_unlock.py`.
- `agent/xeon_admin.py`: admin API for the System tab, runs ON the xeon as the system user
  `xeon-admin` (`xeon-admin.service`, Unix socket `/run/xeon-admin/admin.sock`, `tailscale
  serve --https=8768`). Reads services/updates/journal unprivileged; every change goes through
  `agent/xeon_admin_helper.py`, installed as `/usr/local/sbin/xeon-admin-helper` (root) with
  one sudoers rule for `xeon-admin`. Imports the locks from `xeon_term.py`. The browser calls it
  cross-origin (CORS); `--admin-url` / `--cockpit-url` on the dashboard. Every change needs the
  unlock (`POST /api/unlock`, password checked by the helper's `checkpw`). Favorites live in
  `/var/lib/xeon-admin`. Design and open questions: `docs/system-tab.md`.
- `agent/xeon_unlock.py`: the sudo-like unlock shared by the terminal and the admin API:
  `unix_chkpwd` (password on stdin), in-memory tokens (15 min from last use, bound to the
  Tailscale login), 5 wrong passwords per 10 minutes.
- `push.py` (Web Push: RFC 8291 encryption, VAPID, devices in `--state-dir`), `alerts.py` (what
  becomes an alert), `admin_client.py` (the Jetson's own reads from the xeon's admin API:
  `/api/overview` for alerts, `/api/unlocked` before destructive BMC actions). The page's
  side: `static/alerts.js` (Settings, Alerts) and `static/sw.js` (shows notifications only,
  served at `/sw.js`, caches nothing).
- `index.html` + `static/`: the UI. Tabs: Board, Performance, Processes, System (its Health
  section is the BMC event log and sensors; `#health` still works), Terminal (only when
  configured); the power menu lives in the header. `board.js` is the interactive board diagram (built once, updated
  in place; PCIe cards in `CONFIG.slots`), `details.js` the board's detail panel and
  "needs attention" list, `perf.js` the Performance and Processes tabs (history ranges via
  `/api/history`), `app.js` header/power menu/health/settings/polling, `charts.js` shared
  helpers, `system.js` the System tab, `term.js` the Terminal tab (lazy-loads the vendored xterm.js: `static/xterm*.{js,css}`,
  unmodified, provenance in `third_party/xterm/README.md`), `demo.js` the in-browser simulation (`?demo`, or when no helper answers).
  The password dialog (`XB.askPassword`) is in `app.js`; tokens stay in page memory only.
  `#cpu2` / `#slot-6` style hashes preselect a board part; `?range=24h` presets the charts.
  Phones (≤700 px): compact header, tabs as a bottom bar, and a portrait board drawing
  (`TALL` in `board.js`, rebuilt when the width crosses 700 px). Up to 900 px the Performance
  resources are a sideways strip; charts under 480 px wide put latest values in the legend.
  Icons and `static/manifest.webmanifest` make it installable to a home screen; regenerate
  the PNGs with `python3 tools/make_icons.py` (dev-only, needs Pillow) and keep
  `static/icon.svg` in step by hand. New static files must be added to `web.STATIC_FILES`.
- `host_info.json`: static CPU models and DIMM layout that IPMI can't report.
- `deploy/`: systemd units and installers for the Jetson (dashboard) and the xeon (agent).
- `tests/`: stdlib `unittest`. Run `python3 -m unittest discover -s tests`.

## Hardware it targets

- Supermicro X11DAi-N, BMC firmware 01.74.19, Redfish 1.8, BIOS 4.7.
- 2× Xeon Gold 6252, 4× 16 GB DDR4 RDIMM, 4× 128 GB Optane DCPMM (planned App Direct,
  2 DRAM + 2 PMem per CPU: DRAM A1/D1, PMem A2/D2). Optane M10 16 GB in the onboard M.2
  (`CONFIG.m2` in `board.js`; the BMC has no temperature sensor reading for it).
- DIMM slots per CPU (2-1-1 topology): A1 A2 B1 C1 | D1 D2 E1 F1.
- BMC static 192.168.137.50 on the board's LAN1, cabled straight to a Jetson Orin Nano
  (`rom-jetson`, Ethernet 192.168.137.2/24, no gateway; internet over Wi-Fi). Only the
  Jetson can reach the BMC. The dashboard runs there as `xeon-bmc.service` with the
  read-only BMC user `dashboard` (IPMI user 3, privilege User). T3 Code also runs on the
  Jetson and owns `tailscale serve` port 443, so the dashboard uses 8443.
- ATX PSU, so no power reading.

## Redfish endpoints (only with `--source redfish` and a license)

`Systems/1`, `Systems/1/Processors`, `Systems/1/Memory`, `Chassis/1/Thermal`,
`Chassis/1/Power`, `Managers/1`, `Managers/1/LogServices/Log1/Entries`,
`Managers/1/Snooping` (Supermicro OEM, POST code; response field name varies, parsed
defensively in `norm_snooping`).

## Rules (do not break)

- **Web terminal (Rom asked on 2026-10-22).** Full shell access as rom is the point of it.
  Its locks must all stay: Unix socket only, peer must be uid 0 (tailscaled) per SO_PEERCRED,
  exact Origin allowlist, Tailscale-User-Login allowlist, Host allowlist. Never go back to
  TCP with /proc/net/tcp owner lookups: a closed client's TIME_WAIT row reads uid 0. Never
  weaken or skip a lock (`--dev` is for laptop testing only, never in a unit file). Never log
  what's typed or printed. Shells never run as root. The Jetson must never proxy terminal traffic.
- **The unlock (Rom asked on 2026-10-22, against "a thief with my unlocked phone").** Opening
  a shell and every System-tab change need rom's own login password, like sudo. Passwords go
  only on stdin to `unix_chkpwd` (never argv, never logged, never stored, never in
  localStorage); tokens are random, in memory, bound to the Tailscale login, 15 minutes from
  last use. Keep both wrong-password limits (in-process and the helper's file). The helper
  checks only the user in root-owned `/etc/xeon-admin/unlock-user` (uid >= 1000), never root.
  The root helper keeps its own 15-minute unlock stamp (set by `checkpw`) and refuses every
  change without it. Destructive BMC power actions need a one-use pass the xeon issues after
  the unlock (`/api/grant`); the Jetson never sees the token. Only reset and power cycle may
  skip it, and only when the admin API is unreachable AND the host agent has been silent for
  60 s AND the BMC says power is on. Proceed only on "ok"; anything else refuses.
- **System tab (Rom asked on 2026-10-22).** Same locks as the terminal plus CORS (echo only an
  allowed Origin, never credentials) and the `X-Xeon-Admin: 1` header on every request. The
  web service never runs as root and never gets broader sudo: the only privileged code is
  the helper, which re-validates everything itself (unit regex anchored with `\A...\Z`,
  protected prefixes and never-stop set, loaded-unit check, fixed action list). Add an action
  to the helper and the API together, with tests that fake every command. Never pass user
  text to a shell. Logs and service data go into the DOM as text only. Every change is
  logged with the Tailscale login; never log journal contents. Boot on/off follows the same
  rules (NEVER_STOP units can't be disabled); full upgrade always runs with `--no-remove`.
- **Alerts (Rom asked on 2026-10-22: "from the app", not iMessage).** Web Push to the
  installed PWA. Crypto only from python3-cryptography (Ubuntu's package on the Jetson),
  never hand-rolled; keep the RFC 8291 test vector test. Subscription endpoints must stay on
  the push-service allowlist (no SSRF), sends never follow redirects. The service worker
  shows notifications and opens the dashboard; it must never cache or intercept fetches.
- **Read-only by default.** Polling only reads. Machine controls (power, reset,
  identify) exist because Rom asked on 2026-10-16: they are off unless `--enable-controls`,
  each is a fixed command in `ipmi_source.CONTROL_ACTIONS` (no user input reaches argv),
  every click needs a confirm (destructive ones need typing "xeon"), the endpoint requires
  an allowed `Tailscale-User-Login` (`--control-user`), same-origin + `X-Xeon-BMC: 1`, one
  action at a time and a 5 s cooldown. Never add log-clear or BMC
  settings changes. No fan mode: it needs Administrator (raw 0x30 0x45 answers 0xD4 at
  Operator), and the dashboard account must stay at Operator.
- **Bind to 127.0.0.1 only.** Never add a 0.0.0.0 default. Never suggest exposing the
  BMC or this helper to the internet; remote access goes through Tailscale (`serve`,
  never Funnel). Keep the Host header check; add names with `--allow-host`.
- **No secrets in the repo.** Password comes from a prompt or `BMC_PASSWORD`. Never log
  it, never write it to disk, never commit `.env`. No photos of the BMC password sticker.
- **Untrusted strings.** BMC and host data go into the DOM as text (`XB.el` uses text
  nodes), never `innerHTML`. Scripts load only from `static/` (CSP `script-src 'self'`).
- Keep it dependency-free (stdlib Python, no npm, no CDN) unless Rom asks. Exceptions
  Rom approved: the `ipmitool` binary for the IPMI source, xterm.js (6.0.0 +
  fit addon) copied unmodified into `static/` for the Terminal tab (2026-10-22), and
  python3-cryptography (the distro package) on the Jetson for alerts (2026-10-22). Alerts
  switch off cleanly without it.
- Never pass the BMC password in argv (`-P`); use `-f file` or `-E` (IPMI_PASSWORD).
- Writing style for docs: no em dashes.

## Dev loop

```bash
python3 xeon_bmc.py --demo      # then open http://127.0.0.1:8765
python3 -m py_compile xeon_bmc.py
python3 -m unittest discover -s tests
```

Live testing happens on the Jetson (only it can reach the BMC). From WSL, the `jetson`
SSH alias lives in the Windows config: use `/mnt/c/Windows/System32/OpenSSH/ssh.exe jetson`.
Deploy: copy the repo to `~/xeon-bmc` on the Jetson, then `sudo ./deploy/install-jetson.sh`.
On the xeon: `sudo ./deploy/install-xeon-agent.sh`, `sudo ./deploy/install-xeon-term.sh`,
`sudo ./deploy/install-xeon-admin.sh`.
Terminal locally: `python3 agent/xeon_term.py --dev --port 8798 --allow-origin http://127.0.0.1:8797`
plus `python3 xeon_bmc.py --demo --port 8797 --term-url ws://127.0.0.1:8798/term`.
System tab locally: `python3 agent/xeon_admin.py --dev --port 8799 --allow-origin http://127.0.0.1:8797`
plus `--admin-url http://127.0.0.1:8799 --public-url http://127.0.0.1:8797` on the dashboard
(reads this machine, changes simulated). With `--dev` the password is `dev` for both the
terminal and the admin API. Alerts locally: add `--state-dir /tmp/xb-state`.

## Ideas / backlog

- Event log severity filter; DIMM tooltip with temperature per DIMM if exposed.
- Optane region / namespace status (would need an agent on the host, not Redfish).
- Port the UI to the 5.25" bay status screen (small display, simplified layout).
