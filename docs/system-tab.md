# System tab: design, prototype and things to decide

Status on 2026-10-22, second round: Rom answered the ten questions from the first prototype,
and this version builds what he asked for. It's on the branch `system-tab`, not installed
yet. The live dashboard on the Jetson is unchanged.

## What Rom decided (round 1's questions)

| # | Question | Decision | Done in this version |
|---|---|---|---|
| 1 | Name and place | Merge Health into System | Yes: System has a Health section; five tabs on phones |
| 2 | Protected services, favorites | List is right; favorites shown at the top of the same list | Yes: a star on each row |
| 3 | No password for changes | Ask for the user password, like sudo, for the terminal, restart, shut down and updates | Yes, for every change (see below) |
| 4 | Enable or disable at boot | Yes | Yes |
| 5 | Full upgrade | Yes | Yes, never removes packages |
| 6 | Notifications | Yes, from the app itself (like ntfy, not iMessage) | Yes: Web Push to the installed app |
| 7 | Live logs | Yes | Yes: a Follow button |
| 8 | More sections | Yes: Docker first, then disk health | Not yet: Docker isn't installed on the xeon (Phase 1) |
| 9 | Git history | "How would we clean it up?" | Explained below; nothing changed |
| 10 | Cockpit | Keep it | Kept |

## What's in it now

### One System tab (Health is inside it)

At the top, the tiles: **Hardware** (open BMC alarms, or OK), then System, Up, Services,
Updates, Restart, Auto updates. Click one to jump to its section. Below them, five sections:

- **Health**: the BMC event log and the sensors, as the old Health tab had them. The header's
  Health pill and old `#health` links open it. It works even without the admin service.
- **Services**: every service with its state and whether it starts at boot.
  - **Favorites**: tap the star on a row and it moves to the top of the same list, above a line.
    Favorites are kept on the xeon, so the phone and the laptop see the same ones.
  - **Start at boot**: the "starts at boot" / "manual" text is a button when it can change.
  - Buttons: Restart, Stop, Start, Logs.
- **Updates**: Check, Install, and when packages are held back, **Install held-back too**
  (a full upgrade). The job's output shows live.
- **Logs**: the journal with level, time, service and text filters, and **Follow**: new lines
  appear at the top every few seconds, like `journalctl -f`.
- **Cockpit**: links into Cockpit for everything else.

### Your password, like sudo

Every change asks for your password the first time, then stays unlocked for 15 minutes after
you last use it. That's the same as sudo. The button in the System tab's top right says
**Locked** or **Unlocked · 12 min · Lock**; click it to lock right away.

This covers:

- **System:** restart, stop and start services; start at boot on or off; check for updates;
  install updates and the full upgrade.
- **Power menu, OS:** Restart OS and Shut down OS.
- **Power menu, hardware (BMC):** Shut down, Hard reset, Power cycle and Force power off. The
  xeon gives the page a one-time pass for that one action, and the Jetson checks it with the
  xeon, so the Jetson never sees your unlock. Power on and Identify LED never need it.
  - **When the xeon is stuck:** Hard reset and Power cycle (only those two) go ahead without
    the password, but only when all three are true: the admin service doesn't answer, the
    xeon's separate monitoring agent has been silent for a full minute, and the BMC says it's
    powered on. A stuck OS can't check a password, and that's exactly when you need a reset.
    Slowing down one service isn't enough to trigger it.
- **Terminal:** opening a shell. Within the 15 minutes, a new shell opens without asking again.

Reading never asks: services, updates, logs, health.

How it works:

- **The password is checked on the xeon itself**, by the same program sudo's login check uses
  (`unix_chkpwd`). It's your normal password; nothing new to remember. Password managers
  (iCloud Keychain, Face ID fill) can fill it in.
- **It's never stored or logged.** It travels over the tailnet's HTTPS to the xeon once, goes to
  the checker on its input (never on a command line), and is thrown away. What's kept is a
  random token, only in the open page's memory: reloading the page locks again.
- **Wrong passwords are limited:** after 5 in 10 minutes, unlocking pauses until the oldest
  ages out. The root helper counts too, in a file, so restarting the service doesn't reset
  it. Only real wrong passwords count, not glitches. If you ever lock yourself out, wait 10
  minutes, or on the xeon: `sudo rm /run/xeon-admin-helper/fails.json`.
- **The root helper checks too.** It refuses any change unless it saw your right password in
  the last 15 minutes. So even if someone took over the web service, they'd still need your
  password.
- **The token belongs to your Tailscale login.** It's useless from anyone else's.
- **The terminal and the System tab unlock separately** (two services). One prompt each,
  each good for 15 minutes. Together that's at most 10 wrong guesses per 10 minutes.

What it protects against: someone holding your unlocked, signed-in phone or laptop. It can't
help if that person also knows your password, or if they come within 15 minutes of your last
change.

### Alerts on your phone (from the app)

The dashboard on the Jetson watches and sends a notification to the installed app (the
dashboard on your Home Screen) when:

| What | When |
|---|---|
| The xeon turned off / is on again | the BMC reports the power changed |
| The xeon isn't answering | powered on, but the OS silent for 3 minutes (stuck?) |
| Can't reach the BMC | 5 minutes without an answer (cable, BMC, or the breaker) |
| A temperature is hot | above its warning line for 2 minutes; again when it's back to normal |
| A BMC warning or critical event | a new one in the event log |
| A service failed | a new failure (each service once, until it recovers) |
| Security updates are waiting | at most once a day |
| A restart is needed | once, when an update asks for it |
| An update job finished or failed | when one you started ends |

Turn it on for each device in **Settings, Alerts**, then **Send a test**. On the iPhone this
works only in the Home Screen app (Share, Add to Home Screen, then open it from there; iOS
16.4 or newer). Tapping a notification opens the dashboard.

How it works: this is standard Web Push, the same thing ntfy uses for its web app, but built
in. The dashboard encrypts each message for your device and Apple's push service delivers it
without being able to read it. No account, no app store app, no third-party service. It
needs `python3-cryptography`, which Ubuntu already has on the Jetson.

## How it fits together

```
 your browser ──(page)──────────────────────────── Jetson: dashboard (xeon-bmc.service)
      │                                              alerts ──> Apple/Google push ──> your phone
      │                                              asks the xeon: overview, "is this unlocked?"
      ├──(HTTPS, tailnet only)──> xeon: terminal (as rom)  ── password check (unix_chkpwd)
      └──(HTTPS, tailnet only)──> xeon: admin API (user xeon-admin, can only read)
                                        │ sudo, one rule
                                        ▼
                         /usr/local/sbin/xeon-admin-helper (root): checks everything again,
                         including the password (checkpw)
```

### What the dashboard may and may not touch

| Rule | Services |
|---|---|
| Never touched | anything starting with `systemd-`, `dbus`, `polkit`, `user@`, `getty@` and the other console logins, `modprobe@`, `debug-shell`, `plymouth`, `rc-local`, `cloud-`, and the dashboard's own jobs |
| Restart only: never stopped or turned off at boot | `tailscaled`, `xeon-admin`, `ssh` (service and socket), `cockpit` (service and socket), `NetworkManager`, `networking`, `wpa_supplicant` |
| Template services (`name@something`) | refused unless listed (none yet) |
| Start at boot on/off | only between "enabled" and "disabled"; static, masked and other states are left alone |
| Everything else | start, stop, restart, boot on/off |

## Files

| File | Where it runs | What it is |
|---|---|---|
| `agent/xeon_unlock.py` | xeon | the password check, tokens and wrong-password limit |
| `agent/xeon_term.py` | xeon, as rom | the terminal; now asks for the password first |
| `agent/xeon_admin.py` | xeon | the API (reads, unlock, favorites, calls the helper) |
| `agent/xeon_admin_helper.py` | xeon, as root | the only code that changes anything, and checks the password |
| `push.py`, `alerts.py`, `admin_client.py` | Jetson | alerts, and the Jetson's questions to the xeon |
| `static/system.js` | browser | the System tab |
| `static/term.js` | browser | the Terminal tab |
| `static/alerts.js`, `static/sw.js` | browser | Settings, Alerts; the background script that shows them |
| `static/app.js` | browser | the password dialog, power menu |
| `deploy/*` | both | units and installers |

## Installing it (when you're happy with it)

All three steps update things that are running. Do them in this order.

1. **xeon, admin API:** `cd ~/xeon-bmc-next && sudo ./deploy/install-xeon-admin.sh`
   - Check: it ends with `All checks passed`. Two checks are new: the helper refuses a change
     while locked, and a wrong password gets "wrong password".
   - It then offers to test your real password: type it, or press Enter to skip. If you type
     it, it should say `password accepted`.
2. **xeon, terminal:** `cd ~/xeon-bmc-next && sudo ./deploy/install-xeon-term.sh`
   - This restarts the terminal service, so any open dashboard terminal closes.
   - Check: `Check passed`.
3. **Jetson:** `cd ~/xeon-bmc-next && sudo ./deploy/install-jetson.sh`
   - Check: it prints `System tab on: ...`. In `journalctl -u xeon-bmc -n 20` you should see
     `Alerts on: 0 device(s)`.
4. **Reload the dashboard** (Ctrl+Shift+R) and try:
   - System, Services: star `cron`, then Restart it. It asks for your password once.
   - Terminal: it asks for your password, then opens a shell.
   - On the iPhone, in the Home Screen app: Settings, Alerts, Turn on, then Send a test.

The copy in `~/xeon-bmc-next` on both machines is this version. Your `~/xeon-bmc` folders
still hold the current one.

### Going back

- Admin service: on the xeon, `sudo ./deploy/install-xeon-admin.sh --uninstall`.
- Terminal and dashboard: run the installers again from `~/xeon-bmc` (the old version).
- The exact dashboard before all of this: the git tag `deployed-2026-10-22`.

## Git history: how a cleanup would work (question 9)

What's in the old commits: your tailnet name (in one test file, fixed since), and your name and
email as the author of every commit. The repo is private, so none of it is visible now. There's
no password, key or serial number anywhere.

One thing worth knowing: the tailnet name is less secret than it looks. Every HTTPS
certificate Tailscale gets for `xeon` and `rom-jetson` is published in the public
certificate-transparency logs, which include the full name. The email is the part worth
hiding.

If the repo ever goes public, the cleanup is:

1. **On GitHub:** Settings, Emails, turn on **Keep my email addresses private** and **Block
   command line pushes that expose my email**. GitHub gives you a no-reply address
   (`<id>+<username>@users.noreply.github.com`).
2. **For new commits:** `git config --global user.email "<that no-reply address>"`.
3. **Rewrite the old ones** with `git filter-repo` (a well-known tool, `pip install
   git-filter-repo`):
   - `--mailmap` turns the old email into the no-reply one;
   - `--replace-text` turns the tailnet name into `tail0000` in every file of every commit.
4. **Force-push** every branch and tag (`git push --force --all && git push --force --tags`).

What it costs: every commit gets a new ID, so the `deployed-2026-10-22` tag and any other clone
(`~/xeon-bmc` copies are plain folders, not clones, so they're fine) need re-cloning. GitHub
may keep the old commits reachable by their old IDs for a while; for a private repo that
doesn't matter, and for a leak that matters you'd ask GitHub support to purge them. It takes
about ten minutes. Say the word and I'll prepare it as a dry run on a copy first.

## Backup and personal info

- **The running version is tagged** `deployed-2026-10-22` (commit d089791) and pushed.
- **A snapshot of both machines** is in the homelab repo at
  `backups/2026-10-22-before-system-tab/` (on the laptop only, kept out of git: it holds the
  tailnet name and your Tailscale login).
- **A true BMC settings backup** can only be made by you, in the BMC web page: Maintenance, IPMI
  Configuration, Save. It holds password hashes, so keep it out of git too.
- **New files kept off GitHub by design:** the alert key (`vapid.pem`) and devices
  (`push.json`) live only in `/var/lib/xeon-bmc` on the Jetson; favorites only in
  `/var/lib/xeon-admin` on the xeon.

## Security review

Three independent reviews checked this round:

- **Two broad reviews,** one for the xeon side and one for the Jetson and browser side. Neither
  found a way to get a shell or make a change without the password. They found real issues,
  all fixed:
  - The "xeon is down" bypass could be triggered by slowing the admin service. It now needs
    the independent evidence above, and only for reset and power cycle.
  - The Jetson saw your unlock token. It now only gets a one-time, one-action pass.
  - The root helper trusted the web service to check the password. It now checks for itself.
  - A connection could hold a terminal slot without sending a password. There's now a hard
    30 s limit.
  - Non-password errors counted as wrong passwords.
  - The alert sender could stop for good on one odd reply.
  - A restart could replay old BMC events as alerts.
  - `--public-url` missing silently turned the BMC password off. The dashboard now refuses
    to start that way.
  - Smaller items: no crash dumps of password memory, safer key file writes, devices listed
    by hash, a rate limit on test alerts.
- **A third, focused review** checked those fixes. It found no serious problems; its smaller
  findings are fixed too:
  - the helper's unlock now has a 12-hour cap and ends when the service restarts;
  - "xeon is down" now needs the agent to have answered at least once since the dashboard
    started;
  - locking also cancels passes already handed out;
  - a check that couldn't run doesn't count as a wrong password.

## To discuss next

1. **BMC rescue without the password.** Hard reset and Power cycle skip the password when the
   xeon has stopped answering (see above). One gap: the Jetson can't tell "the xeon's OS is
   down" from "the tailnet link between the Jetson and the xeon is down". So during a tailnet
   outage, someone holding your unlocked device could reset the xeon without the password.
   The other way: a separate dashboard password kept on the Jetson, which works in every case.
   Keep it as is?
2. **One unlock for both.** The terminal and System each ask once per 15 minutes. They could
   share one unlock; it means the two services trusting each other a little. Worth it?
3. **Face ID instead of typing.** Passkeys could replace the typed password with Face ID or
   Touch ID. It's more work (the checks need code the standard library doesn't have), but it's
   the nicest on a phone. Interested?
4. **Alert tuning.** Which alerts are too much? Quiet hours (nothing between 23:00 and 8:00
   unless it's critical)?
5. **Logs behind the password?** Reading logs needs no password now. Logs can hold things like
   a password typed into a username box by mistake. Lock them too?
6. **Docker and disk health** (question 8): Docker comes with Phase 1. When Docker is
   installed, I'll add a Containers section (list, start/stop/restart, logs, the same
   password). Disk health (SMART) can come before that if you want.
