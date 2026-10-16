# CLAUDE.md

Context for Claude Code working in this repo.

## What this is

Xeon BMC: a read-only live dashboard for a Supermicro BMC (Redfish), for Rom's dual-Xeon
workstation. Two files do everything:

- `xeon_bmc.py`: Python 3 standard library only. Polls the BMC, normalizes the data into
  one state object, serves `index.html` and `/api/state` on 127.0.0.1. `--demo`
  simulates a boot without a BMC. `--source redfish` keeps the original Redfish client.
- `ipmi_source.py`: the default data source. Runs read-only `ipmitool -I lanplus -L USER`
  commands and parses the text. Redfish on this board needs Supermicro's paid DCMS/OOB
  license (403 "Not licensed" for a User account), so IPMI is what actually works.
- `host_info.json`: static CPU models and DIMM layout that IPMI can't report.
- `index.html`: the whole UI (vanilla JS + inline SVG, no build step, no external
  requests). Polls `/api/state` every second. If no helper answers on first load, or the
  URL has `?demo`, it runs an in-browser simulation.
- `deploy/`: systemd unit + `install-jetson.sh` (runs it on the Jetson, password via
  `LoadCredential`, published with `tailscale serve --https=8443`).
- `tests/`: stdlib `unittest`. Run `python3 -m unittest discover -s tests`.

## Hardware it targets

- Supermicro X11DAi-N, BMC firmware 01.74.19, Redfish 1.8, BIOS 4.7.
- 2× Xeon Gold 6252, 4× 16 GB DDR4 RDIMM, 4× 128 GB Optane DCPMM (planned App Direct,
  2 DRAM + 2 PMem per CPU: DRAM A1/D1, PMem A2/D2).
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

- **Read-only.** Only GETs to the BMC, plus session login/logout. No power, reset,
  settings, or log-clear actions unless Rom explicitly asks, and then behind a confirm.
- **Bind to 127.0.0.1 only.** Never add a 0.0.0.0 default. Never suggest exposing the
  BMC or this helper to the internet; remote access goes through Tailscale (`serve`,
  never Funnel). Keep the Host header check; add names with `--allow-host`.
- **No secrets in the repo.** Password comes from a prompt or `BMC_PASSWORD`. Never log
  it, never write it to disk, never commit `.env`. No photos of the BMC password sticker.
- **Untrusted strings.** BMC data goes into the DOM with `textContent`, never `innerHTML`.
- Keep it dependency-free (stdlib Python, no npm, no CDN) unless Rom asks. Exception
  Rom approved: the `ipmitool` binary for the IPMI source.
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

## Ideas / backlog

- Event log severity filter; DIMM tooltip with temperature per DIMM if exposed.
- Optane region / namespace status (would need an agent on the host, not Redfish).
- Port the UI to the 5.25" bay status screen (small display, simplified layout).
