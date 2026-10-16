# Xeon BMC

A live, read-only dashboard for a Supermicro server's BMC, built for my dual-Xeon
workstation (Supermicro X11DAi-N, 2× Xeon Gold 6252, Intel Optane persistent memory).

![Xeon BMC dashboard](docs/screenshot.png)

It reads the BMC over **IPMI** (via `ipmitool`, with a read-only account) and shows:

- Power state, health, board and BIOS version
- Live **POST code** with a rough boot-stage hint (Redfish source only, see Known limits)
- Both CPUs: model, cores, temperature
- A 16-slot **memory map**: DRAM, Optane PMem, empty, or faulted slots, with per-DIMM temperature
- CPU temperature history (last 10 minutes), fan speeds, other sensors
- The BMC event log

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

Update: copy the new files and re-run the script. Change the password:
`sudo RESET_PASSWORD=1 ./deploy/install-jetson.sh`. Logs: `journalctl -u xeon-bmc -f`.
Troubleshoot the account without printing the password:
`sudo python3 /opt/xeon-bmc/xeon_bmc.py --host 192.168.137.50 --user dashboard --password-file /etc/xeon-bmc/bmc-password --check`

### From WSL on Windows

Demo mode works out of the box: run it in WSL and open <http://127.0.0.1:8765> in your
Windows browser.

## Safety

- **Read-only.** It never powers the machine on or off, changes settings, or clears logs.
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
