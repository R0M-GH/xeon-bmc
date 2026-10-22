# Xeon BMC

A live dashboard (read-only unless you enable controls) for a Supermicro server's BMC, built for my dual-Xeon
workstation (Supermicro X11DAi-N, 2× Xeon Gold 6252, Intel Optane persistent memory).

![Xeon BMC dashboard](docs/screenshot.png)

It reads the BMC over **IPMI** (via `ipmitool`) and the host through a small read-only
agent, and shows:

- A **header** that is also the control panel: the power button opens a menu (power on,
  shut down, reset, power cycle, force off, identify LED; each confirmed, off unless enabled),
  the Health pill shows open alarms, the BMC pill opens the BMC web page
- **Board**: an interactive diagram with sockets (temperature and load rings), every DIMM slot,
  fans, VRMs, chipset, BMC, ports and the PCIe cards in their real slots (SLOT6 is the top one).
  Click a part for a one-line summary, a chart and the key facts; with nothing selected it lists
  what needs attention
- **Performance**: a task-manager view. CPU, memory, each disk and each network link on the
  left with a small graph; the selected one gets full charts (10 min, 1 h or 24 h) and stats
- **Processes**: every process from the host agent, grouped by name, sortable and filterable
- **System**: Health (the BMC event log, where an alarm and its "cleared" entry show as one row
  with how long it lasted, and the board sensors), then, when the xeon's admin API is
  installed: services (restart, stop, start, start at boot or not, their logs, favorites pinned
  to the top), updates (check, install, full upgrade, watch the output), the system journal
  (with a live follow mode), and links into Cockpit. The power menu gains a clean
  Restart OS / Shut down OS. Changes ask for your password, like sudo
  (see [docs/system-tab.md](docs/system-tab.md))
- **Terminal**: a real shell on the xeon in the page (xterm.js), with Esc, Tab, Ctrl and arrow
  keys for phones. Opening one asks for your password. Shown only when the xeon's web terminal
  is installed (see below)
- **Alerts**: notifications to the installed app on your phone or laptop when the xeon turns
  off or stops answering, runs hot, logs a BMC alarm, a service fails, security updates wait,
  or an update job finishes (Settings, Alerts)
- **Settings**: theme, units, refresh rate, alerts, and links (BMC web page, Cockpit, remote desktop)

**Demo:** open `index.html?demo` (or any copy of the page with no helper behind it) and
it simulates a full boot in your browser.

## How it works

```
laptop / phone ──Tailscale HTTPS──> Jetson: tailscale serve :8443
                                      └─> xeon_bmc.py (127.0.0.1:8765)
                                            └─ipmitool (IPMI over LAN)─> BMC 192.168.137.50
                                               (Jetson Ethernet <-> xeon LAN1, private cable)
```

`xeon_bmc.py` is a small Python helper (standard library only) that polls the BMC every
few seconds and serves `index.html` plus a JSON endpoint (`/api/state`). Browsers can't
talk to the BMC directly, which is why the helper exists.

**Data sources** (`--source`):

- `ipmi` (default): runs `ipmitool -I lanplus -L USER` reads (`sdr`, `sensor`,
  `sel elist`, `chassis status`, `mc info`, `fru print`). Free, and works with a
  User-privilege account. IPMI can't report CPU models or DIMM sizes, so those come from
  `host_info.json`; live per-DIMM sensors still flag missing or unexpected modules.
- `redfish`: the original Redfish client. On this X11 board almost every endpoint
  returns `403 Not licensed ... SUM DCMS OOB` without Supermicro's paid license, so it
  is only useful if you buy one.

## Run it

Python 3.8+ and `ipmitool` (`sudo apt install ipmitool`). No Python packages.

```bash
# Simulated data, no server needed
python3 xeon_bmc.py --demo

# Live (from a machine that can reach the BMC, e.g. the Jetson)
python3 xeon_bmc.py --host 192.168.137.50 --user dashboard
# (asks for the BMC password; or set BMC_PASSWORD in the environment)

# Tests (standard library only)
python3 -m unittest discover -s tests -v
```

Then open <http://127.0.0.1:8765>. Press F11 for full screen.

| Option | Meaning |
|---|---|
| `--host` | BMC IP or hostname |
| `--user` | BMC user. Use a read-only one (see below), not `ADMIN` |
| `--port` | Local port (default 8765) |
| `--interval` | Poll interval in seconds (default 3) |
| `--ca-cert` | Verify the BMC certificate against this file |
| `--allow-host` | Extra Host name to accept, e.g. the Tailscale name (repeatable) |
| `--source` | `ipmi` (default) or `redfish` (needs the Supermicro license) |
| `--host-info` | Static CPU / DIMM facts for the ipmi source (default `host_info.json`) |
| `--password-file` | Read the BMC password from a file |
| `--check` | Log in, print whether each read works for this account, exit |
| `--term-url` | The xeon's web terminal for the Terminal tab, e.g. `wss://xeon.<tailnet>.ts.net:8767/term` |
| `--admin-url` | The xeon's admin API for the System tab, e.g. `https://xeon.<tailnet>.ts.net:8768` |
| `--cockpit-url` | Cockpit, for the System tab's links (default: the admin API's host, port 9090) |
| `--public-url` | This dashboard's own address (`https://rom-jetson.<tailnet>.ts.net:8443`): the Origin it uses to ask the xeon's admin API about alerts and the unlock |
| `--state-dir` | Where alert keys and devices are kept (e.g. `/var/lib/xeon-bmc`); alerts are off without it |
| `--demo` | Simulated data |

## Run it on the Jetson (always on, over Tailscale)

The BMC is cabled to the Jetson (Jetson Ethernet `192.168.137.2/24`, no gateway; BMC
static `192.168.137.50`). Only the Jetson can reach it.

1. **Read-only BMC user** (once, on the xeon, in-band, no BMC password needed):
   ```bash
   sudo ipmitool user set name 3 dashboard
    sudo ipmitool user set password 3 'Your-Pass1' 20   # leading space: not saved in history
   sudo ipmitool user priv 3 2 1                         # 2 = User = Redfish read-only
   sudo ipmitool channel setaccess 1 3 callin=on ipmi=on link=on privilege=2
   sudo ipmitool user enable 3
   ```
   This firmware rejects simple passwords with "Invalid data field in request": use
   8 to 16 characters with upper, lower, a digit and a symbol, and the `20` size.
2. **Install** (copy the repo to the Jetson, then):
   ```bash
   cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh
   ```
   It asks for the `dashboard` password once (hidden) and keeps it in
   `/etc/xeon-bmc/bmc-password` (root only). The service runs sandboxed with
   systemd `DynamicUser` and gets the password through `LoadCredential`.
3. Open `https://<jetson>.<tailnet>.ts.net:8443/` from any tailnet device.
4. On a phone, add it to the home screen so it opens like an app (full screen, its own icon,
   tabs along the bottom). iPhone: Safari, Share, Add to Home Screen. Android: Chrome menu,
   Add to Home screen (or Install app).

Update: copy the new files and re-run the script. Change the password:
`sudo RESET_PASSWORD=1 ./deploy/install-jetson.sh`. Logs: `journalctl -u xeon-bmc -f`.
Troubleshoot the account without printing the password:
`sudo python3 /opt/xeon-bmc/xeon_bmc.py --host 192.168.137.50 --user dashboard --password-file /etc/xeon-bmc/bmc-password --check`

### From WSL on Windows

Demo mode works out of the box: run it in WSL and open <http://127.0.0.1:8765> in your
Windows browser.

## Host agent (task manager)

`agent/xeon_agent.py` runs on the xeon itself and reports what the OS sees, which the
BMC cannot: CPU use per logical CPU and per socket, clock speed, load, memory and swap,
NUMA nodes (DRAM nodes with CPUs, and Optane PMem nodes without CPUs when the PMem is
onlined as system RAM), disk and network throughput, filesystem usage, and the top 12
processes by CPU. It is a single Python file (standard library only) that reads
`/proc` and `/sys` every 2 seconds and serves the latest snapshot as JSON:

```bash
python3 agent/xeon_agent.py            # then: curl http://127.0.0.1:8766/api/host
```

| Option | Meaning |
|---|---|
| `--port` | Local port (default 8766) |
| `--interval` | Sample interval in seconds (default 2) |
| `--allow-host` | Extra Host name to accept, e.g. the Tailscale name (repeatable) |

Install on the xeon (copy the repo there first):

```bash
cd ~/xeon-bmc && sudo ./deploy/install-xeon-agent.sh
```

It copies the agent to `/opt/xeon-bmc`, writes `/etc/xeon-agent/config` with the
xeon's Tailscale name, starts the sandboxed `xeon-agent` service (systemd
`DynamicUser`, loopback traffic only), and publishes it with
`tailscale serve --https=8766`, so the dashboard reaches it at
`https://<xeon>.<tailnet>.ts.net:8766/api/host`. Logs: `journalctl -u xeon-agent -f`.

- **Read-only.** It only reads `/proc` and `/sys`. It cannot kill, renice or change
  anything, and it has no other endpoints.
- **Tailnet only.** It listens on `127.0.0.1`, answers only `localhost` or names given
  with `--allow-host`, and is published with `tailscale serve` (never Funnel).
- Process names and owners are visible to anyone on the tailnet who can reach
  the URL, so keep the tailnet ACLs tight.

## Web terminal

`agent/xeon_term.py` runs on the xeon and gives the dashboard's Terminal tab a real login
shell as `rom`, over a WebSocket. Standard library only; the screen is drawn by
[xterm.js](third_party/xterm/README.md), kept as unmodified copies in `static/`.

Install on the xeon (copy the repo there first), then re-run the Jetson installer so the
dashboard shows the tab:

```bash
cd ~/xeon-bmc && sudo ./deploy/install-xeon-term.sh     # on the xeon
cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh        # on the Jetson
```

The shell lives as long as the connection: switching tabs keeps it, reloading the page or
Disconnect ends it. Use `tmux` for anything that must keep running. Restarting
`xeon-term` ends every open terminal. Logs (who opened a shell, never what was typed):
`journalctl -u xeon-term -f`.

A connection gets a shell only when all of these hold:

- the page is the dashboard (`--allow-origin`). Browsers let any site open a WebSocket to
  any address, so this is what stops a random web page you visit;
- the Tailscale login is yours (`--allow-user`; `tailscale serve` sets that header itself);
- the connection comes from `tailscaled`. The terminal listens only on a Unix socket, and
  the kernel reports which user connected (root, for tailscaled), so a local program can't
  fake its way in with the right headers;
- the Host is local or the xeon's Tailscale name (DNS rebinding);
- the first message carries rom's password (checked by the same helper sudo's PAM uses), or
  a token from an unlock in the last 15 minutes. Five wrong passwords lock it for 10 minutes.

The password protects against someone holding one of your unlocked, signed-in devices. The
token lives only in the open page, so reloading it locks again. To keep a device out
entirely, use a Tailscale ACL on port 8767. For local testing, `--dev` listens on TCP without
the tailscaled and login checks and takes the password `dev` (it refuses to run under
systemd): `python3 agent/xeon_term.py --dev --port 8767 --allow-origin http://127.0.0.1:8765`,
then run the dashboard with `--term-url ws://127.0.0.1:8767/term`.

## Admin API (System tab)

`agent/xeon_admin.py` runs on the xeon as the user `xeon-admin`, which can read services,
updates and the journal but change nothing. Changes go through one root helper,
`/usr/local/sbin/xeon-admin-helper`, which sudo lets only `xeon-admin` run and which checks
every argument itself. Same locks as the terminal (Unix socket, tailscaled only, dashboard
Origin, your Tailscale login), plus CORS. Reading needs nothing more; every change needs your
password first (one unlock lasts 15 minutes from its last use, like sudo). Install on the
xeon, then re-run the Jetson installer:

```bash
cd ~/xeon-bmc && sudo ./deploy/install-xeon-admin.sh     # on the xeon (ends with self-checks)
cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh        # on the Jetson
```

Every change is logged with who asked: `journalctl -u xeon-admin`. Remove it with
`sudo ./deploy/install-xeon-admin.sh --uninstall`. Design, rules and open questions:
[docs/system-tab.md](docs/system-tab.md). Local testing: `python3 agent/xeon_admin.py --dev
--port 8768 --allow-origin http://127.0.0.1:8765` (reads this machine, changes are simulated,
the password is `dev`), then the dashboard with `--admin-url http://127.0.0.1:8768
--public-url http://127.0.0.1:8765`.

## Alerts

The dashboard on the Jetson sends notifications to the installed app (Web Push) when
something needs you: the xeon turns off or stops answering, the BMC can't be reached, a
temperature stays above its warning line, the BMC logs a warning or critical event, a service
fails, security updates are waiting (at most once a day), a restart is needed, or an update
job finishes. Turn them on per device in Settings, Alerts. On an iPhone that works only in the
Home Screen app (Share, Add to Home Screen; iOS 16.4 or newer).

Messages are encrypted for each device (RFC 8291) and signed with the dashboard's own key
(VAPID); Apple's, Google's or Mozilla's push service delivers them and can't read them. It
needs `python3-cryptography` (the Jetson installer adds it if missing) and `--state-dir`
(the installer uses `/var/lib/xeon-bmc`). With `--admin-url` and `--public-url` it also reads
the xeon's services and updates.

## Machine controls

Off unless the dashboard runs with `--enable-controls` (the Jetson installer turns it on;
`ENABLE_CONTROLS=0` turns it off). The BMC account needs Operator privilege for them:

```bash
sudo ipmitool user priv 3 3 1
sudo ipmitool channel setaccess 1 3 callin=on ipmi=on link=on privilege=3
```

Only Tailscale logins passed with `--control-user` may run them (the installer fills in
yours). `tailscale serve` sets the `Tailscale-User-Login` header itself, so other tailnet
devices or scripts can't fake it. Polling asks the BMC for User privilege only; Operator is
requested just for an action you confirmed (the account itself still holds Operator). Destructive actions (shutdown, reset, power cycle, force off) make you type
`xeon`, and with the System tab installed they also need your password: the xeon gives the page
a one-time pass for that action, which the dashboard checks with the xeon. Hard reset and Power
cycle go ahead without it only when the xeon has provably stopped answering (admin API down,
host agent silent for a minute, BMC power on): that's when a reset is needed, and a stuck OS
can't check a password. Every action is logged with the Tailscale user who clicked it
(`journalctl -u xeon-bmc`). There is no fan-mode button: Supermicro only lets Administrator
change it, so use the BMC web page (Configuration, Fan Mode), or `sudo ipmitool raw 0x30 0x45 0x01 <mode>`
on the xeon itself.

## Safety

- **Read-only by default.** Polling only reads. Power, reset and identify controls exist only with `--enable-controls`, each behind a confirmation. It never changes BMC settings or clears logs.
- **The System tab changes the OS** (services, updates, restart) through one root helper with a
  fixed list of actions, behind the same locks as the terminal, and only after your password.
- **The Terminal tab is full access**, as rom, on purpose. It only appears with `--term-url`,
  needs your password, and the terminal service has its own locks (see Web terminal).
- **Local only.** The helper listens on `127.0.0.1` and only answers requests for
  `localhost`, `127.0.0.1` or names passed with `--allow-host` (blocks DNS rebinding).
  Never put a BMC on the public internet. For remote access, use Tailscale.
- **No secrets in the repo.** The password comes from a prompt, `BMC_PASSWORD`, or (on
  the Jetson) a root-only systemd credential. Use a read-only BMC user so a leak can't
  power anything off.
- Supermicro BMCs ship a self-signed certificate, so certificate checks are skipped
  for the BMC unless you pass `--ca-cert`. Use it on a network you trust.

## Known limits

- **Power draw** needs a PMBus server PSU. With a normal ATX PSU it shows "n/a".
- **POST code** uses Supermicro's Redfish `Managers/1/Snooping` endpoint, which needs
  the paid DCMS/OOB license on this board. With the default IPMI source the card says so.
- **Redfish** in general is license-gated here (see Data sources).
- The boot-stage hint is approximate. Check the board manual's POST code table.

## License

MIT
