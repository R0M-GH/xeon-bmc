#!/usr/bin/python3 -I
"""Root helper for the System tab: the only code that changes anything on the xeon.

Installed as /usr/local/sbin/xeon-admin-helper (root:root 0755). sudo lets the
xeon-admin system user, and nobody else, run it without a password:

    xeon-admin ALL=(root) NOPASSWD: /usr/local/sbin/xeon-admin-helper

Every argument is checked here, so the policy holds even if the web service is fooled.
Actions (one JSON line on stdout: {"ok": bool, "message": str, ...}):

    unit start|stop|restart UNIT    a loaded .service/.socket/.timer, not a protected one
    unit enable|disable UNIT        start it at boot or not (same rules; never-stop units
                                    can't be disabled)
    refresh                         apt-get update, as a background job
    upgrade                         apt-get upgrade --with-new-pkgs, as a background job
    full-upgrade                    apt-get full-upgrade --no-remove (held-back packages,
                                    new kernels), as a background job; never removes anything
    reboot | poweroff               clean OS restart / shutdown, 5 s after the call
    checkpw                         is the password on stdin the unlock user's login password?
                                    (the user named in /etc/xeon-admin/unlock-user; at most 5
                                    wrong ones per 10 minutes, counted here, across restarts)
    lock                            forget the unlock now

Every change (unit, refresh, upgrade, full-upgrade, reboot, poweroff) also needs a right
password in the last 15 minutes, recorded here by checkpw and renewed by each change. The web
service asks for the password too; this makes it hold even if that service is taken over.

Background jobs run as transient systemd units (xeon-admin-job-<id>), outside the web
service's sandbox; their output goes to the journal and their state to
/run/xeon-admin-jobs/<id>.json. `_job` is that unit's entry point and refuses sudo.
"""

import fcntl
import json
import os
import pwd
import re
import subprocess
import sys
import time

SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
APT_GET = "/usr/bin/apt-get"
UNIX_CHKPWD = "/usr/sbin/unix_chkpwd"
UNLOCK_USER_FILE = "/etc/xeon-admin/unlock-user"
PW_STATE_DIR = "/run/xeon-admin-helper"
MAX_PASSWORD_BYTES = 512
FAIL_LIMIT, FAIL_WINDOW_S = 5, 600
UNLOCK_S = 15 * 60
UNLOCK_MAX_S = 12 * 3600  # however often it's used, a fresh password at least this often
CHANGES = frozenset({"unit", "refresh", "upgrade", "full-upgrade", "reboot", "poweroff"})
HELPER = "/usr/local/sbin/xeon-admin-helper"
JOBS_DIR = "/run/xeon-admin-jobs"
JOB_PREFIX = "xeon-admin-job-"
POWER_DELAY_S = 5  # long enough for the browser to get its answer first
UNIT_TIMEOUT_S = 90

UNIT_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9@._:-]{0,200}\.(service|socket|timer)\Z")
JOB_ID_RE = re.compile(r"\A[0-9]{8}-[0-9]{6}\Z")
USER_RE = re.compile(r"\A[a-z_][a-z0-9_-]{0,31}\Z")
VERBS = ("start", "stop", "restart", "enable", "disable")
STOPPING = frozenset({"stop", "disable"})  # what NEVER_STOP units are spared
JOB_KINDS = ("refresh", "upgrade", "full-upgrade")
# Never touched at all: the plumbing systemd, logins and D-Bus stand on, and units that are
# root gadgets (modprobe@ loads any module, debug-shell is a root shell on tty9).
NEVER_TOUCH_PREFIXES = ("systemd-", "dbus", "polkit", "user@", "user-runtime-dir@", "getty@",
                        "serial-getty@", "container-getty@", "console-getty.", "autovt@", "modprobe@",
                        "debug-shell.", "plymouth", "rc-local.", "cloud-", "emergency.", "rescue.",
                        "initrd-", "xeon-admin-")
# Templates (name@instance) pass the instance into the command; only these may be used.
ALLOWED_TEMPLATES = frozenset()
# Never stopped or disabled, only restarted: stopping them cuts the dashboard (or the way
# back in) off.
NEVER_STOP = frozenset({
    "tailscaled.service", "xeon-admin.service", "ssh.service", "sshd.service", "ssh.socket",
    "cockpit.socket", "cockpit.service", "NetworkManager.service", "networking.service",
    "wpa_supplicant.service", "xeon-term.service", "xeon-agent.service",
})
# Only units installed the normal way; not generated ones or ones under /home or /opt.
UNIT_DIRS = ("/usr/lib/systemd/system/", "/lib/systemd/system/", "/etc/systemd/system/")
# Restarting these drops the connection that asked, so the call returns before it's done.
NO_WAIT = frozenset({"tailscaled.service", "xeon-admin.service", "xeon-term.service"})


def allowed_verbs(unit):
    """Which of VERBS the dashboard may run on this unit name. Name-level policy only:
    unit_action() also applies it to the name systemd resolves an alias to."""
    if not isinstance(unit, str) or not UNIT_RE.match(unit) or unit.startswith(NEVER_TOUCH_PREFIXES):
        return ()
    if "@" in unit and unit.split("@", 1)[0] + "@" not in ALLOWED_TEMPLATES:
        return ()
    if "xeon-admin" in unit and unit != "xeon-admin.service":
        return ()
    return tuple(v for v in VERBS if not (v in STOPPING and unit in NEVER_STOP))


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
    props = parse_show(run([SYSTEMCTL, "show", "--property=Id,LoadState,FragmentPath,UnitFileState",
                            unit]).stdout)
    if props.get("LoadState") != "loaded":
        return reply(False, f"{unit} isn't a loaded unit")
    real = props.get("Id", "")
    if verb not in allowed_verbs(real):  # an alias must not get around the policy
        return reply(False, f"{verb} isn't allowed for {real or unit!r} from the dashboard")
    if not props.get("FragmentPath", "").startswith(UNIT_DIRS):
        return reply(False, f"{real} isn't installed in a system unit directory")
    unit = real
    boot = props.get("UnitFileState", "")
    if verb in ("enable", "disable") and boot != ("disabled" if verb == "enable" else "enabled"):
        return reply(False, f"{unit} is {boot or 'unknown'} at boot; the dashboard only switches "
                            "enabled and disabled services")
    if verb in ("enable", "disable"):
        # systemctl also switches whatever [Install] names in Alias= and Also=: same rules for those.
        for other in install_links(props["FragmentPath"]):
            if verb not in allowed_verbs(other):
                return reply(False, f"{unit} would also {verb} {other}, which the dashboard may not")
    argv = [SYSTEMCTL, "--no-ask-password"]
    if unit in NO_WAIT:
        argv.append("--no-block")
    try:
        r = run([*argv, verb, unit], timeout=UNIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return reply(False, f"{verb} {unit} is still running after {UNIT_TIMEOUT_S} s")
    if r.returncode != 0:
        return reply(False, (r.stderr or r.stdout).strip()[:400] or f"systemctl exited {r.returncode}")
    if verb in ("enable", "disable"):
        return reply(True, f"{unit} {'starts' if verb == 'enable' else 'no longer starts'} at boot")
    return reply(True, f"{verb} {unit}: done" if unit not in NO_WAIT else f"{verb} {unit}: started")


def install_links(path):
    """Unit names in the [Install] section's Alias= and Also= lines of this unit file."""
    names, section = [], ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("["):
                    section = line
                elif section == "[Install]" and line.split("=", 1)[0].strip() in ("Alias", "Also"):
                    names += line.split("=", 1)[1].split()
    except OSError:
        return ["(unreadable unit file)"]
    return names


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
    # systemd-run sets INVOCATION_ID; sudo sets SUDO_USER. Only the first may run this.
    if (os.environ.get("SUDO_USER") or not os.environ.get("INVOCATION_ID") or kind not in JOB_KINDS
            or not JOB_ID_RE.match(job_id)):
        return reply(False, "_job is started by the helper itself, not through sudo")
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "DEBIAN_FRONTEND": "noninteractive"}
    common = ["-q", "-o", "DPkg::Lock::Timeout=300"]
    install = [APT_GET, *common, "-y", "-o", "Dpkg::Options::=--force-confdef",
               "-o", "Dpkg::Options::=--force-confold"]
    argv = {"refresh": [APT_GET, *common, "update"],
            "upgrade": [*install, "upgrade", "--with-new-pkgs"],
            # --no-remove: apt stops instead of removing anything a full upgrade would drop.
            "full-upgrade": [*install, "--no-remove", "full-upgrade"]}[kind]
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


# --------------------------------------------------------------------------
# Password check for the dashboard's unlock (like sudo's)
# --------------------------------------------------------------------------
def unlock_user(path=UNLOCK_USER_FILE):
    """The one account whose password unlocks the dashboard, from a root-owned file the
    installer writes. None unless it's sane: root's file, a real (uid >= 1000) user."""
    try:
        st = os.stat(path)
        with open(path, encoding="utf-8") as f:
            name = f.read().strip()
    except (OSError, ValueError):
        return None
    if st.st_uid != 0 or st.st_mode & 0o022 or not USER_RE.match(name):
        return None
    try:
        return name if pwd.getpwnam(name).pw_uid >= 1000 else None
    except KeyError:
        return None


def chkpwd(user, password):
    """pam_unix's own checker; as root it may check any user. Same idea as xeon_unlock.chkpwd,
    repeated here because this file must stand alone (python3 -I, no imports from /opt).
    -> True (right), False (wrong), None (couldn't check: not a guess)."""
    try:
        r = subprocess.run([UNIX_CHKPWD, user, "nonull"], input=password + b"\0", capture_output=True,
                           timeout=15, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 7: False}.get(r.returncode)  # 7 is PAM_AUTH_ERR


def boottime():
    """Seconds since boot, counting suspend; immune to the wall clock being set back.
    /run starts empty at every boot, so it's all these files need."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def state_dir():
    os.makedirs(PW_STATE_DIR, mode=0o700, exist_ok=True)
    return PW_STATE_DIR


def read_stamp():
    """-> (when the password was given, good until) in boot-clock seconds, or None."""
    try:
        with open(os.path.join(PW_STATE_DIR, "unlocked"), encoding="ascii") as f:
            given, until = (float(x) for x in f.read().split())
        return given, until
    except (OSError, ValueError):
        return None


def unlocked():
    """A right password within UNLOCK_S of now (or of the last change), and within
    UNLOCK_MAX_S however busy it's been."""
    stamp = read_stamp()
    return bool(stamp) and boottime() < stamp[1]


def stamp_unlocked(fresh=False):
    """fresh: a password was just given. Otherwise a change renews the 15 minutes, never past
    UNLOCK_MAX_S from the password."""
    now, old = boottime(), read_stamp()
    given = now if fresh or not old else old[0]
    path = os.path.join(state_dir(), "unlocked")
    with open(path + ".tmp", "w", encoding="ascii") as f:
        f.write(f"{given:.0f} {min(given + UNLOCK_MAX_S, now + UNLOCK_S):.0f}")
    os.replace(path + ".tmp", path)


def lock():
    try:
        os.unlink(os.path.join(PW_STATE_DIR, "unlocked"))
    except FileNotFoundError:
        pass
    return reply(True, "locked")


def check_password(stdin):
    user = unlock_user()
    if not user:
        return reply(False, "no unlock user set up; re-run install-xeon-admin.sh")
    password = stdin.read(MAX_PASSWORD_BYTES + 1)
    if not password or len(password) > MAX_PASSWORD_BYTES or b"\0" in password:
        return reply(False, "type your password")  # not a guess: doesn't count
    with open(os.path.join(state_dir(), "fails.json"), "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # one check at a time, across every helper process
        f.seek(0)
        now = boottime()
        try:
            fails = [float(t) for t in json.loads(f.read() or "[]")]
        except (ValueError, TypeError):
            fails = [now] * FAIL_LIMIT  # can't tell how many: wait out one full window
            f.seek(0)
            f.truncate()
            json.dump(fails, f)
            f.flush()
        fails = [t for t in fails if now - t < FAIL_WINDOW_S]
        if len(fails) >= FAIL_LIMIT:
            wait = int(min(fails) + FAIL_WINDOW_S - now) + 1
            return reply(False, f"too many wrong passwords; try again in {(wait + 59) // 60} min",
                         retry_after=wait)
        ok = chkpwd(user, password)
        if ok is None:
            return reply(False, "couldn't check the password (unix_chkpwd failed); see journalctl")
        if not ok:
            fails.append(now)
            time.sleep(1)
        f.seek(0)
        f.truncate()
        json.dump([] if ok else fails, f)
    if not ok:
        return reply(False, "wrong password", wrong=True)
    stamp_unlocked(fresh=True)
    return reply(True, "password accepted")


def main(argv):
    if os.geteuid() != 0:
        return reply(False, "must run as root (through sudo)")
    if argv and argv[0] in CHANGES:
        if not unlocked():
            return reply(False, "locked: enter your password first", locked=True)
        code = act(argv)
        if code == 0:
            stamp_unlocked()  # like sudo: each use starts the 15 minutes again
        return code
    match argv:
        case ["_job", kind, job_id]:
            return job_entry(kind, job_id)
        case ["checkpw"]:
            return check_password(sys.stdin.buffer)
        case ["lock"]:
            return lock()
    return reply(False, "unknown action")


def act(argv):
    match argv:
        case ["unit", verb, unit]:
            return unit_action(verb, unit)
        case ["refresh"] | ["upgrade"] | ["full-upgrade"]:
            return start_job(argv[0])
        case ["reboot"] | ["poweroff"]:
            return power(argv[0])
    return reply(False, "unknown action")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
