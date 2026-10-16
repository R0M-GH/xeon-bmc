# CLAUDE.md

Context for Claude Code working in this repo.

## What this is

Xeon BMC: a read-only live dashboard for a Supermicro BMC (Redfish), for Rom's dual-Xeon
workstation. Two files do everything:

- `xeon_bmc.py`: Python 3 standard library only. Logs into the BMC via Redfish
  (`/redfish/v1/SessionService/Sessions`, falls back to basic auth), polls it, normalizes
  the JSON into one state object, serves `index.html` and `/api/state` on 127.0.0.1.
  `--demo` simulates a boot without a BMC.
- `index.html`: the whole UI (vanilla JS + inline SVG, no build step, no external
  requests). Polls `/api/state` every second. If no helper answers on first load, or the
  URL has `?demo`, it runs an in-browser simulation (this is what GitHub Pages shows).

## Hardware it targets

- Supermicro X11DAi-N, BMC firmware 01.74.19, Redfish 1.8, BIOS 4.7.
- 2× Xeon Gold 6252, 4× 16 GB DDR4 RDIMM, 4× 128 GB Optane DCPMM (planned App Direct,
  2 DRAM + 2 PMem per CPU: DRAM A1/D1, PMem A2/D2).
- DIMM slots per CPU (2-1-1 topology): A1 A2 B1 C1 | D1 D2 E1 F1.
- BMC at 192.168.137.50 on the laptop's Windows ICS subnet. ATX PSU, so no power reading.

## Redfish endpoints used

`Systems/1`, `Systems/1/Processors`, `Systems/1/Memory`, `Chassis/1/Thermal`,
`Chassis/1/Power`, `Managers/1`, `Managers/1/LogServices/Log1/Entries`,
`Managers/1/Snooping` (Supermicro OEM, POST code; response field name varies, parsed
defensively in `norm_snooping`).

## Rules (do not break)

- **Read-only.** Only GETs to the BMC, plus session login/logout. No power, reset,
  settings, or log-clear actions unless Rom explicitly asks, and then behind a confirm.
- **Bind to 127.0.0.1 only.** Never add a 0.0.0.0 default. Never suggest exposing the
  BMC or this helper to the internet; remote access goes through Tailscale.
- **No secrets in the repo.** Password comes from a prompt or `BMC_PASSWORD`. Never log
  it, never write it to disk, never commit `.env`. No photos of the BMC password sticker.
- **Untrusted strings.** BMC data goes into the DOM with `textContent`, never `innerHTML`.
- Keep it dependency-free (stdlib Python, no npm, no CDN) unless Rom asks.
- Writing style for docs: no em dashes.

## Dev loop

```bash
python3 xeon_bmc.py --demo      # then open http://127.0.0.1:8765
python3 -m py_compile xeon_bmc.py
```

Live testing needs the laptop on the server's network. From WSL that requires mirrored
networking (see README) or running the script with Windows Python instead.

## Ideas / backlog

- Event log severity filter; DIMM tooltip with temperature per DIMM if exposed.
- Optane region / namespace status (would need an agent on the host, not Redfish).
- Port the UI to the 5.25" bay status screen (small display, simplified layout).
- Optional ipmitool fallback for sensors when Redfish is unavailable.
