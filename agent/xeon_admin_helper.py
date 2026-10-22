#!/usr/bin/python3 -I
"""Root helper for the System tab: the only code that changes anything on the xeon.

Installed as /usr/local/sbin/xeon-admin-helper (root:root 0755). sudo lets the
xeon-admin system user, and nobody else, run it without a password:

    xeon-admin ALL=(root) NOPASSWD: /usr/local/sbin/xeon-admin-helper

Every argument is checked here, so the policy holds even if the web service is fooled.
Actions (one JSON line on stdout: {"ok": bool, "message": str, ...}):

    unit start|stop|restart UNIT    a loaded .service/.socket/.timer, not a protected one
    refresh                         apt-get update, as a background job
    upgrade                         apt-get upgrade --with-new-pkgs, as a background job
    reboot | poweroff               clean OS restart / shutdown, 5 s after the call

Background jobs run as transient systemd units (xeon-admin-job-<id>), outside the web
service's sandbox; their output goes to the journal and their state to
/run/xeon-admin-jobs/<id>.json. `_job` is that unit's entry point and refuses sudo.
"""

import json
import os
import re
import subprocess
import sys
import time

SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
APT_GET = "/usr/bin/apt-get"
HELPER = "/usr/local/sbin/xeon-admin-helper"
JOBS_DIR = "/run/xeon-admin-jobs"
JOB_PREFIX = "xeon-admin-job-"
POWER_DELAY_S = 5  # long enough for the browser to get its answer first
UNIT_TIMEOUT_S = 90

UNIT_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9@._:-]{0,200}\.(service|socket|timer)\Z")
JOB_ID_RE = re.compile(r"\A[0-9]{8}-[0-9]{6}\Z")
VERBS = ("start", "stop", "restart")
# Never touched at all: the plumbing systemd, logins and D-Bus stand on, and units that are
# root gadgets (modprobe@ loads any module, debug-shell is a root shell on tty9).
NEVER_TOUCH_PREFIXES = ("systemd-", "dbus", "polkit", "user@", "user-runtime-dir@", "getty@",
                        "serial-getty@", "container-getty@", "console-getty.", "autovt@", "modprobe@",
                        "debug-shell.", "plymouth", "rc-local.", "cloud-", "emergency.", "rescue.",
                        "initrd-", "xeon-admin-")
# Templates (name@instance) pass the instance into the command; only these may be used.
ALLOWED_TEMPLATES = frozenset()
# Never stopped, only restarted: stopping them cuts the dashboard (or the way back in) off.
NEVER_STOP = frozenset({
    "tailscaled.service", "xeon-admin.service", "ssh.service", "sshd.service", "ssh.socket",
    "cockpit.socket", "cockpit.service", "NetworkManager.service", "networking.service",
    "wpa_supplicant.service",
})
# Only units installed the normal way; not generated ones or ones under /home or /opt.
UNIT_DIRS = ("/usr/lib/systemd/system/", "/lib/systemd/system/", "/etc/systemd/system/")
# Restarting these drops the connection that asked, so the call returns before it's done.
NO_WAIT = frozenset({"tailscaled.service", "xeon-admin.service", "xeon-term.service"})


def allowed_verbs(unit):
    """Which of start/stop/restart the dashboard may run on this unit name. Name-level policy
    only: unit_action() also applies it to the name systemd resolves an alias to."""
    if not isinstance(unit, str) or not UNIT_RE.match(unit) or unit.startswith(NEVER_TOUCH_PREFIXES):
        return ()
    if "@" in unit and unit.split("@", 1)[0] + "@" not in ALLOWED_TEMPLATES:
        return ()
    if "xeon-admin" in unit and unit != "xeon-admin.service":
        return ()
    return tuple(v for v in VERBS if not (v == "stop" and unit in NEVER_STOP))


def parse_show(text):
    """`systemctl show --property=...` output -> dict."""
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def run(argv, timeout=30):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                          env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})


def reply(ok, message, **extra):
    print(json.dumps({"ok": ok, "message": message, **extra}))
    return 0 if ok else 1


def unit_action(verb, unit):
    if verb not in VERBS:
        return reply(False, "unknown verb")
    if verb not in allowed_verbs(unit):
        return reply(False, f"{verb} isn't allowed for {unit!r} from the dashboard")
    props = parse_show(run([SYSTEMCTL, "show", "--property=Id,LoadState,FragmentPath", unit]).stdout)
    if props.get("LoadState") != "loaded":
        return reply(False, f"{unit} isn't a loaded unit")
    real = props.get("Id", "")
    if verb not in allowed_verbs(real):  # an alias must not get around the policy
        return reply(False, f"{verb} isn't allowed for {real or unit!r} from the dashboard")
    if not props.get("FragmentPath", "").startswith(UNIT_DIRS):
        return reply(False, f"{real} isn't installed in a system unit directory")
    unit = real
    argv = [SYSTEMCTL, "--no-ask-password"]
    if unit in NO_WAIT:
        argv.append("--no-block")
    try:
        r = run([*argv, verb, unit], timeout=UNIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return reply(False, f"{verb} {unit} is still running after {UNIT_TIMEOUT_S} s")
    if r.returncode != 0:
        return reply(False, (r.stderr or r.stdout).strip()[:400] or f"systemctl exited {r.returncode}")
    return reply(True, f"{verb} {unit}: done" if unit not in NO_WAIT else f"{verb} {unit}: started")


def job_running():
    r = run([SYSTEMCTL, "list-units", "--no-legend", "--plain", "--state=activating,active",
             JOB_PREFIX + "*"])
    return bool(r.stdout.strip())


def start_job(kind):
    if job_running():
        return reply(False, "another update job is still running")
    job_id = time.strftime("%Y%m%d-%H%M%S")
    unit = JOB_PREFIX + job_id
    r = run([SYSTEMD_RUN, f"--unit={unit}", "--collect", "--quiet",
             f"--description=xeon dashboard: apt {kind}",
             "/usr/bin/python3", "-I", HELPER, "_job", kind, job_id])
    if r.returncode != 0:
        return reply(False, (r.stderr or r.stdout).strip()[:400] or "couldn't start the job")
    return reply(True, f"apt {kind} started", job=job_id, unit=unit + ".service")


def write_status(job_id, **status):
    os.makedirs(JOBS_DIR, mode=0o755, exist_ok=True)
    tmp = os.path.join(JOBS_DIR, f".{job_id}.json")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"id": job_id, **status}, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(JOBS_DIR, f"{job_id}.json"))


def job_entry(kind, job_id):
    """Runs inside the transient unit: apt with its output in the journal."""
    if os.environ.get("SUDO_USER") or kind not in ("refresh", "upgrade") or not JOB_ID_RE.match(job_id):
        return reply(False, "_job is started by the helper itself, not through sudo")
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "DEBIAN_FRONTEND": "noninteractive"}
    common = ["-q", "-o", "DPkg::Lock::Timeout=300"]
    argv = ([APT_GET, *common, "update"] if kind == "refresh" else
            [APT_GET, *common, "-y", "-o", "Dpkg::Options::=--force-confdef",
             "-o", "Dpkg::Options::=--force-confold", "upgrade", "--with-new-pkgs"])
    started = time.time()
    write_status(job_id, kind=kind, state="running", started=started)
    sys.stdout.flush()
    code = subprocess.run(argv, env=env, check=False).returncode
    write_status(job_id, kind=kind, state="done" if code == 0 else "failed", started=started,
                 finished=time.time(), exit_code=code, reboot_required=os.path.exists("/run/reboot-required"))
    return code


def power_pending():
    r = run([SYSTEMCTL, "list-units", "--all", "--no-legend", "--plain",
             "xeon-admin-reboot.*", "xeon-admin-poweroff.*"])
    return bool(r.stdout.strip())


def power(verb):
    if job_running():
        return reply(False, "an update job is still running; restarting now could break packages")
    if power_pending():
        return reply(False, "a restart or shutdown is already scheduled")
    unit = f"xeon-admin-{verb}"
    r = run([SYSTEMD_RUN, f"--unit={unit}", "--collect", "--quiet", f"--on-active={POWER_DELAY_S}",
             f"--description=xeon dashboard: {verb}", SYSTEMCTL, verb])
    if r.returncode != 0:
        return reply(False, (r.stderr or r.stdout).strip()[:400] or f"couldn't schedule {verb}")
    return reply(True, f"{'Restarting' if verb == 'reboot' else 'Shutting down'} in {POWER_DELAY_S} s")


def main(argv):
    if os.geteuid() != 0:
        return reply(False, "must run as root (through sudo)")
    match argv:
        case ["unit", verb, unit]:
            return unit_action(verb, unit)
        case ["refresh"] | ["upgrade"]:
            return start_job(argv[0])
        case ["reboot"] | ["poweroff"]:
            return power(argv[0])
        case ["_job", kind, job_id]:
            return job_entry(kind, job_id)
    return reply(False, "unknown action")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
