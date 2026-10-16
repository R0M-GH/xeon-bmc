# Xeon BMC

A live, read-only dashboard for a Supermicro server's BMC, built for my dual-Xeon
workstation (Supermicro X11DAi-N, 2× Xeon Gold 6252, Intel Optane persistent memory).

![Xeon BMC dashboard](docs/screenshot.png)

It talks to the BMC over the standard **Redfish** API and shows:

- Power state, health, board and BIOS version
- Live **POST code** with a rough boot-stage hint
- Both CPUs: model, cores, temperature
- A 16-slot **memory map**: DRAM, Optane PMem, empty, or faulted slots
- CPU temperature history (last 10 minutes), fan speeds, other sensors
- The BMC event log

**Live demo:** open the GitHub Pages link for this repo. With no BMC behind it, the
page simulates a full boot in your browser.

## How it works

```
browser ──> xeon_bmc.py (127.0.0.1:8765) ──Redfish/HTTPS──> BMC (192.168.137.50)
```

`xeon_bmc.py` is a small Python helper (standard library only) that logs into the BMC,
polls it every few seconds, and serves `index.html` plus a JSON endpoint
(`/api/state`). Browsers can't talk to the BMC directly (self-signed certificate,
no CORS), which is why the helper exists.

## Run it

Python 3.8+ only. No packages to install.

```bash
# Simulated data, no server needed
python3 xeon_bmc.py --demo

# Live
python3 xeon_bmc.py --host 192.168.137.50 --user ADMIN
# (asks for the BMC password; or set BMC_PASSWORD in the environment)
```

Then open <http://127.0.0.1:8765>. Press F11 for full screen.

| Option | Meaning |
|---|---|
| `--host` | BMC IP or hostname |
| `--user` | BMC user (Supermicro default `ADMIN`) |
| `--port` | Local port (default 8765) |
| `--interval` | Poll interval in seconds (default 3) |
| `--ca-cert` | Verify the BMC certificate against this file |
| `--demo` | Simulated data |

### From WSL on Windows

Demo mode works out of the box: run it in WSL and open <http://127.0.0.1:8765> in your
Windows browser.

For **live** mode, WSL's default network can't see the laptop's Ethernet-sharing subnet
(192.168.137.x). Either:

1. Turn on mirrored networking (Windows 11): create `C:\Users\<you>\.wslconfig` with
   ```ini
   [wsl2]
   networkingMode=mirrored
   ```
   then run `wsl --shutdown` in PowerShell and reopen WSL. Test with
   `curl -k https://192.168.137.50/redfish/v1/`.
2. Or run the same script with Windows Python from PowerShell:
   `py xeon_bmc.py --host 192.168.137.50 --user ADMIN`.

You can also open `index.html?demo` (or any copy of the page with no helper behind
it) to get the in-browser simulation.

## Safety

- **Read-only.** It never powers the machine on or off, changes settings, or clears logs.
- **Local only.** The helper listens on `127.0.0.1`. Don't expose it, and never put a
  BMC on the public internet. For remote access, use a VPN such as Tailscale.
- **No stored secrets.** The password is read from a prompt or the `BMC_PASSWORD`
  environment variable and never written to disk.
- Supermicro BMCs ship a self-signed certificate, so certificate checks are skipped
  for the BMC unless you pass `--ca-cert`. Use it on a network you trust.

## Known limits

- **Power draw** needs a PMBus server PSU. With a normal ATX PSU it shows "n/a".
- **POST code** uses Supermicro's Redfish `Managers/1/Snooping` endpoint. Some
  firmware or license levels don't expose it; the card says so.
- The boot-stage hint is approximate. Check the board manual's POST code table.

## License

MIT
