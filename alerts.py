"""What's worth a phone alert, decided from the dashboard's own state.

Alerts.check() looks at one state snapshot (BMC + host agent) and, when given, the xeon
admin API's overview (failed services, updates, the update job), compares with what it
saw before and returns the new alerts. It remembers what it already said, so each thing is
said once, plus once more when it's fine again where that's useful. The first look only
learns the current state: starting the dashboard doesn't replay old news, except the
updates summary, which is worth one alert. The BMC's event log arrives a little after start,
so its first non-empty read (or two minutes of empty ones) is only learned, too.
"""

import time

HOST_SILENT_S = 3 * 60  # the OS stopped answering this long while powered on
BMC_SILENT_S = 5 * 60  # the Jetson can't reach the BMC (cable, BMC reboot, breaker)
HOT_FOR_S = 2 * 60  # a temperature above its warning line this long
COOL_BELOW_C = 5  # ... and back under (warning - this) re-arms it
UPDATES_EVERY_S = 24 * 3600  # security updates waiting: at most once a day
ALERT_SEVERITIES = {"warning": "normal", "critical": "high"}
EVENTS_LEARN_CHECKS = 8  # an event log still empty after this many looks is really empty
MAX_EVENT_ALERTS = 3  # per look; more than that becomes one summary


def _severity(s):
    v = str(s or "").lower()
    return "critical" if ("crit" in v or "err" in v) else "warning" if "warn" in v else None


def alert(title, body, tag, urgency="normal", url="./#system"):
    return {"title": title, "body": body, "tag": tag, "urgency": urgency, "url": url}


class Alerts:
    def __init__(self):
        self.started = False
        self.power = None
        self.bmc_lost_at = self.host_lost_at = None
        self.bmc_alerted = self.host_alerted = False
        self.events_seen = set()
        self.events_ready = False  # the event log's first real read has been learned
        self.checks = 0
        self.hot_since = {}  # sensor -> time it first read at or above warning
        self.hot_alerted = set()
        self.failed = None  # service names, None until the first overview
        self.updates_said_at = None
        self.reboot_said = False
        self.job = None  # (id, state)

    def check(self, snap, overview=None, now=None):
        now = time.time() if now is None else now
        out = []
        rules = [lambda: self._power(snap), lambda: self._reachability(snap, now), lambda: self._events(snap),
                 lambda: self._temps(snap, now)]
        if overview is not None:
            rules.append(lambda: self._software(overview, now))
        for rule in rules:
            try:
                out += rule()
            except (TypeError, ValueError, AttributeError, KeyError) as e:  # one odd field skips one rule
                print(f"alerts: skipped a rule: {type(e).__name__}: {e}", flush=True)
        self.started = True
        self.checks += 1
        return out

    # ---- hardware ------------------------------------------------------------
    def _power(self, snap):
        power = (snap.get("system") or {}).get("power")
        if power not in ("On", "Off"):
            return []
        before, self.power = self.power, power
        if before is None or before == power:
            return []
        if power == "Off":
            return [alert("xeon turned off", "The BMC reports the power is off.", "power", "high", "./")]
        return [alert("xeon is on", "The BMC reports the power is on again.", "power", "normal", "./")]

    def _reachability(self, snap, now):
        out = []
        bmc_up = bool((snap.get("bmc") or {}).get("reachable"))
        if bmc_up:
            if self.bmc_alerted:
                out.append(alert("BMC back", "The dashboard can reach the BMC again.", "bmc", url="./"))
            self.bmc_lost_at, self.bmc_alerted = None, False
        else:
            self.bmc_lost_at = self.bmc_lost_at or now
            if not self.bmc_alerted and now - self.bmc_lost_at >= BMC_SILENT_S:
                self.bmc_alerted = True
                out.append(alert("Can't reach the BMC", "No answer for 5 minutes. The cable, the BMC itself, "
                                 "or the power at the wall (breaker)?", "bmc", "high", "./"))
        host_up = snap.get("host") is not None
        if host_up or self.power != "On":  # off is its own alert; not answering then is normal
            if host_up and self.host_alerted:
                out.append(alert("xeon answering again", "The xeon's OS is reachable again.", "host", url="./"))
            self.host_lost_at, self.host_alerted = None, False
        else:
            self.host_lost_at = self.host_lost_at or now
            if not self.host_alerted and now - self.host_lost_at >= HOST_SILENT_S:
                self.host_alerted = True
                out.append(alert("xeon not answering", "It's powered on but the OS hasn't answered for 3 "
                                 "minutes. Stuck, or still booting?", "host", "high", "./"))
        return out

    @staticmethod
    def _event_key(e):
        return (e.get("time"), e.get("sensor"), e.get("message"))

    def _events(self, snap):
        events = [e for e in snap.get("events") or [] if isinstance(e, dict)]
        learning = not self.events_ready
        if learning and (events or self.checks >= EVENTS_LEARN_CHECKS):
            self.events_ready = True
        new = []
        for e in events:
            key = self._event_key(e)
            if key in self.events_seen:
                continue
            self.events_seen.add(key)
            sev = _severity(e.get("severity"))
            if not learning and sev and not e.get("cleared"):
                new.append((sev, e))
        if len(self.events_seen) > 2000:  # the BMC keeps a few hundred; don't grow forever
            self.events_seen = {self._event_key(e) for e in events}
        out = [alert(f"BMC {sev}: {e.get('sensor') or 'event'}", str(e.get("message") or ""),
                     f"event-{e.get('sensor') or 'bmc'}", ALERT_SEVERITIES[sev], "./#system")
               for sev, e in new[:MAX_EVENT_ALERTS]]
        if len(new) > MAX_EVENT_ALERTS:
            worst = "high" if any(sev == "critical" for sev, _ in new) else "normal"
            out.append(alert(f"{len(new) - MAX_EVENT_ALERTS} more BMC events", "See System, Health.",
                             "event-more", worst, "./#system"))
        return out

    def _temps(self, snap, now):
        out = []
        for t in snap.get("temps") or []:
            name, c, warn = t.get("name"), t.get("c"), t.get("warn")
            if not name or not isinstance(c, (int, float)) or not isinstance(warn, (int, float)):
                continue
            if c >= warn:
                since = self.hot_since.setdefault(name, now)
                if name not in self.hot_alerted and now - since >= HOT_FOR_S:
                    self.hot_alerted.add(name)
                    out.append(alert(f"{name} is hot", f"{c:.0f} °C for 2 minutes (warning at {warn:.0f} °C).",
                                     f"hot-{name}", "high", "./#system"))
            else:
                self.hot_since.pop(name, None)
                if name in self.hot_alerted and c < warn - COOL_BELOW_C:
                    self.hot_alerted.discard(name)
                    out.append(alert(f"{name} back to normal", f"{c:.0f} °C now.", f"hot-{name}", url="./#system"))
        return out

    # ---- software (the xeon's admin API) ------------------------------------------
    def _software(self, o, now):
        out = []
        failed = {f for f in o.get("failed") or [] if isinstance(f, str)}
        if self.failed is not None:
            for name in sorted(failed - self.failed):
                out.append(alert("Service failed", f"{name} stopped with an error. Open System, Services.",
                                 f"svc-{name}", "high"))
        self.failed = failed
        updates = o.get("updates") or {}
        security = updates.get("security") or 0
        if security and (self.updates_said_at is None or now - self.updates_said_at >= UPDATES_EVERY_S):
            self.updates_said_at = now
            n = updates.get("count") or security
            out.append(alert(f"{security} security update{'s' if security != 1 else ''} waiting",
                             f"{n} update{'s' if n != 1 else ''} in all. Install them from System, Updates.",
                             "updates"))
        elif not security:
            self.updates_said_at = None
        reboot = bool(o.get("reboot_required"))
        if reboot and not self.reboot_said and self.started:
            out.append(alert("Restart needed", "An update needs the xeon to restart to finish.", "reboot"))
        self.reboot_said = reboot
        job = o.get("job") or {}
        current = (job.get("id"), job.get("state")) if job.get("id") else None
        if current and self.job and self.job[0] == current[0] and self.job[1] == "running" and current[1] != "running":
            what = {"refresh": "Update check", "upgrade": "Updates", "full-upgrade": "Full upgrade"}.get(
                job.get("kind"), "Update job")
            ok = current[1] == "done"
            out.append(alert(f"{what} {'finished' if ok else 'failed'}",
                             ("A restart is needed to finish." if job.get("reboot_required") else "All done.") if ok
                             else f"apt exited with {job.get('exit_code')}. See System, Updates.",
                             "job", "normal" if ok else "high"))
        self.job = current
        return out
