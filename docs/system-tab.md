# System tab: design, prototype and things to decide

Status on 2026-10-22: a working prototype on the branch `system-tab`, not installed yet.
The live dashboard on the Jetson is unchanged.

## What Rom asked for

- Software-level controls on the dashboard: restart (in the power menu), install updates,
  restart services.
- A whole section that does what Cockpit does.
- A backup of the current setup first, with nothing personal going to GitHub.

## What the prototype does

### A new System tab (between Health and Terminal)

At the top, six tiles. Click one to jump to its section.

| Tile | Shows |
|---|---|
| System | OS name, hostname, kernel |
| Up | time since the last start |
| Services | how many are running, or how many failed (red) |
| Updates | how many are waiting, how many are security fixes (yellow) |
| Restart | whether an update needs a restart; click to restart the OS |
| Auto updates | whether security fixes install by themselves (they do: unattended-upgrades is on) |

Below that, four sections:

- **Services**: every system service with its state (Running, Failed, Stopped, Done) and
  whether it starts at boot. Filter by All, Running, Failed or Stopped, or by name.
  Buttons: Restart, Stop, Start (each asks first) and Logs (opens Logs for that service).
- **Updates**: every package waiting, security fixes first. "Check for updates" runs
  `apt update`. "Install updates" runs `apt upgrade` and shows its output live while it
  runs. Packages that need a bigger upgrade are listed as held back.
- **Logs**: the system journal, newest first. Level (Errors, Warnings, Everything), time
  (1 h, 24 h, this boot, 7 days), one service, and text search.
- **Cockpit**: links straight to the Cockpit pages for everything the tab doesn't do yet
  (storage, networking, accounts, enable or disable at boot, and more).

### The power menu gets an "Operating system" section

| Item | What happens |
|---|---|
| Restart OS | Debian stops every service properly, then the xeon boots again |
| Shut down OS | Debian stops every service properly, then powers off |

Both make you type `xeon` to confirm, like the BMC's destructive actions. The old items are
now headed "Hardware (BMC)". The difference: BMC "Hard reset" is like pressing the reset
button, while "Restart OS" is a normal restart.

### Screens

Desktop and phone screenshots from the local prototype (this laptop's services, not the
xeon's) were checked for: tiles, services, updates, logs, Cockpit links, the power menu,
the confirm dialog, and the phone layout (tiles two across, rows stacked, six tabs in the
bottom bar).

## How it works

```
 your browser ──(page)──────────────────────── Jetson: dashboard (xeon-bmc.service)
      │                                         only says where the xeon's API is
      └──(HTTPS, tailnet only)──> tailscaled on the xeon
                                     │ Unix socket /run/xeon-admin/admin.sock
                                     ▼
                       xeon-admin.service  (user xeon-admin: can read, can't change)
                                     │ sudo, one rule
                                     ▼
                       /usr/local/sbin/xeon-admin-helper  (root, checks everything again)
                                     │
                       systemctl, apt-get (in its own background unit), systemctl reboot
```

- **Reading** (services, updates, logs) needs no special rights. The service runs as its
  own user, `xeon-admin`, who can only read. The journal is readable through the
  `systemd-journal` group.
- **Changing** anything goes through one small root program, the helper. `sudo` lets the
  `xeon-admin` user, and nobody else, run it without a password. The helper only knows five
  actions: start, stop or restart a service; check for updates; install updates; restart;
  shut down. It checks every argument again itself, so even a fooled web service can't
  make it do anything else.
- **Update installs** run as a separate background job (`xeon-admin-job-<time>`), so
  closing the page doesn't stop them. Their output goes to the journal and shows in the tab.
- **Restart and shutdown** are scheduled 5 seconds out, so the dashboard gets its answer first.

### Locks (same as the Terminal)

The browser talks to the xeon directly. The Jetson only tells the page the address, so even
a broken Jetson can't send commands to the xeon. A request is answered only if all of
these hold:

1. It came through tailscaled. The service only listens on a Unix socket, and the kernel
   reports who connected.
2. It comes from the dashboard page (exact Origin). Other websites can't use it.
3. It carries your Tailscale login, which tailscaled sets itself.
4. It carries the header `X-Xeon-Admin: 1`. Browsers then ask permission first (CORS),
   and only the dashboard's address gets it.

There's no password, matching what you picked for the Terminal.

### What the dashboard may and may not touch

| Rule | Services |
|---|---|
| Never touched | anything starting with `systemd-`, `dbus`, `polkit`, `user@`, `getty@` and the other console logins, `modprobe@` (loads kernel modules), `debug-shell` (a root shell), `plymouth`, `rc-local`, `cloud-`, and the dashboard's own jobs |
| Restart only, never stop | `tailscaled`, `xeon-admin`, `ssh` (service and socket), `cockpit` (service and socket), `NetworkManager`, `networking`, `wpa_supplicant`. Stopping these would cut off the dashboard or the way back in |
| Template services (`name@something`) | refused unless listed (none yet). The part after `@` goes into the command, so each one needs a look first |
| Everything else | start, stop, restart |

The helper also:
- applies the rules to the real service, not the name typed, so an alias like `udev.service`
  is judged as `systemd-udevd.service`;
- only touches services installed the normal way (`/usr/lib/systemd/system` or
  `/etc/systemd/system`);
- refuses Restart OS or Shut down OS while updates are installing, or when one is already
  scheduled.

A security review (an independent second pass) checked all of this. It found no way from
the web service to arbitrary root. Its findings are all fixed: the alias and template
loopholes above, restart during an update, and an installer self-check that could have
rebooted the xeon (it now only asks about a service that doesn't exist).

## Files

| File | Where it runs | What it is |
|---|---|---|
| `agent/xeon_admin.py` | xeon | the API (reads, checks requests, calls the helper) |
| `agent/xeon_admin_helper.py` | xeon, as root | the only code that changes anything |
| `deploy/xeon-admin.service` | xeon | systemd unit, user `xeon-admin` |
| `deploy/install-xeon-admin.sh` | xeon | installer with self-checks, and `--uninstall` |
| `static/system.js` | browser | the System tab |
| `static/app.js` | browser | power menu section, shared confirm dialog |
| `deploy/install-jetson.sh` | Jetson | passes `--admin-url` and `--cockpit-url` |
| `tests/test_xeon_admin.py` | anywhere | tests; nothing real is run (systemctl, apt and sudo are faked) |

## Installing it (when you're happy with it)

The prototype is already copied to `~/xeon-bmc-next` on both machines. Your current
`~/xeon-bmc` folders are untouched.

1. On the **xeon**: `cd ~/xeon-bmc-next && sudo ./deploy/install-xeon-admin.sh`.
   Check: the end says `All checks passed`. Those checks change nothing; they prove the locks:
   - root without the dashboard is refused;
   - your account is refused;
   - the sudo rule works;
   - you can't use the helper without a password.
2. On the **Jetson**: `cd ~/xeon-bmc-next && sudo ./deploy/install-jetson.sh`.
   Check: it prints `System tab on: https://xeon.<tailnet>:8768`.
3. Reload the dashboard (Ctrl+Shift+R). A System tab appears.
4. First real test, harmless: Services, find `cron`, Restart. Then Updates, Check for updates.

### Going back

- Remove the admin service: on the xeon, `sudo ./deploy/install-xeon-admin.sh --uninstall`.
- Go back to the exact dashboard that ran before this work: the git tag `deployed-2026-10-22`.
  `cd ~/xeon-bmc && sudo ./deploy/install-jetson.sh` reinstalls it; that folder still holds it.

## Backup and personal info (done before this work)

- **The running version is tagged** `deployed-2026-10-22` (commit d089791) and pushed. The
  files installed on the Jetson and the xeon were compared against it: identical.
- **A full snapshot of both machines** is in the homelab repo at
  `backups/2026-10-22-before-system-tab/` (on this laptop only, kept out of git). It holds:
  - the installed app on both machines;
  - the service files, configs and `tailscale serve` setup;
  - the dashboard's state right then (what the BMC reported, including its event log).

  It contains your tailnet name and Tailscale login, so it stays off GitHub.
- **A true BMC settings backup** (users, network, alerts) can only be made by you, in the BMC
  web page: Maintenance, IPMI Configuration, Save. That file holds password hashes, so
  keep it out of git too.
- **Scan of the GitHub repo** (`R0M-GH/xeon-bmc`, private), every file in every commit:
  - Your tailnet name was in one test file. It's now a placeholder on this branch, but it's
    still in old commits.
  - Your name and email are the author of your
    own commits. That's normal for git, but visible if the repo ever goes public.
  - No passwords, keys, serial numbers or MAC addresses.

## To discuss tomorrow

1. **Name and place.** "System" next to "Terminal"? Or put the Terminal inside System?
   Phones now have six tabs at the bottom. It fits on an iPhone but it's tight.
2. **Protected services.** Is the never-touch / restart-only list right? Should some
   services (Docker, the Minecraft server later) be marked "favorites" and shown first?
3. **No password for changes.** Same choice as the Terminal: anyone holding your unlocked,
   signed-in phone or laptop could restart the xeon. Options: keep it, ask for a PIN only
   for Restart OS / Shut down OS / Install updates, or limit them to the laptop with a
   Tailscale ACL.
4. **Enable or disable at boot.** Not in the prototype (Cockpit does it). Add it?
5. **Full upgrade** (`apt full-upgrade`, needed for some kernel updates) isn't offered;
   held-back packages point to the Terminal. Add a button?
6. **Notifications.** Tell you when a service fails or a security update waits? (The
   dashboard only shows it while open.)
7. **Live logs.** Logs refresh on demand. A "follow" mode like `journalctl -f`?
8. **More sections** later: storage (SMART health, mounts), Docker containers, users.
9. **Git history.** Leave it as is (the repo is private), or rewrite it to drop the tailnet
   name and use GitHub's no-reply email, before it ever goes public?
10. **Cockpit.** Keep it as the backup way in, or remove it once the System tab covers
    enough? It runs as root behind your login, which is a bigger thing to keep safe than
    this tab.
