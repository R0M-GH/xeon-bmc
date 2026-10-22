/* System tab: the BMC's hardware health, plus services, updates, logs and a clean OS
   restart/shutdown on the xeon through its admin API (agent/xeon_admin.py), and a Cockpit
   section for everything else.
   The browser calls the xeon directly (CORS); the Jetson only says where it is.
   Changes need Rom's password, like sudo: one unlock lasts 15 minutes from its last use.
   The token lives only in this page's memory (a reload locks again).
   Everything from the xeon goes into the page as text (XB.el), never as HTML. */
"use strict";
(function (XB) {
  const { $, el, setText } = XB;
  const VIEWS = ["health", "services", "updates", "logs", "cockpit"];
  const POLL_MS = 5000, JOB_POLL_MS = 2000, FOLLOW_MS = 3000, LOG_LIMIT = 300, PROBE_MS = 3000;
  // Cockpit pages worth jumping to (path under the Cockpit address).
  const COCKPIT_PAGES = [
    ["Overview", "/system", "Health, usage, hardware and the system's own settings"],
    ["Logs", "/system/logs", "The full journal with every filter"],
    ["Services", "/system/services", "Timers, sockets, targets"],
    ["Software updates", "/updates", "Update history and automatic update settings"],
    ["Storage", "/storage", "Disks, partitions, mounts, RAID, health (SMART)"],
    ["Networking", "/network", "Interfaces, firewall, bridges"],
    ["Accounts", "/users", "Users, groups, passwords, SSH keys"],
    ["Terminal", "/system/terminal", "Cockpit's own terminal (the Terminal tab is the same idea)"],
  ];
  const STATE = {
    failed: ["critical", "Failed"], activating: ["info", "Starting"], deactivating: ["info", "Stopping"],
    reloading: ["info", "Reloading"], inactive: ["neutral", "Stopped"],
  };
  // `systemctl list-unit-files` states, in words.
  const BOOT = { enabled: "starts at boot", disabled: "manual", static: "started by others", "enabled-runtime": "on until restart",
    masked: "blocked (masked)", indirect: "started by others", generated: "generated", alias: "alias", transient: "temporary" };
  const PRIO = ["Emergency", "Alert", "Critical", "Error", "Warning", "Notice", "Info", "Debug"];
  const JOB_NAMES = { refresh: ["Checking for updates", "Checked for updates"], upgrade: ["Installing updates", "Updates installed"],
    "full-upgrade": ["Installing all updates (full upgrade)", "Full upgrade done"] };

  let base = null, cockpitBase = null, view = null, snap = null;
  let overview = null, services = null, favorites = [], updates = null, job = null, logs = null, cursor = null;
  let svcFilter = "all", logQuery = { priority: "warning", since: "24h", unit: "", grep: "" };
  let timer = null, followTimer = null, following = false, loading = false, again = false, shownSig = "", tilesSig = "";
  let token = null, tokenUntil = 0, unlockUser = "", synced = false;

  /* ---------- talking to the xeon ---------- */
  /** -> { status, data }. Throws only when the xeon can't be reached at all. */
  async function request(path, opts = {}) {
    const headers = { "X-Xeon-Admin": "1", ...(opts.headers || {}) };
    if (token) headers["X-Xeon-Unlock"] = token;
    if (opts.body) headers["Content-Type"] = "application/json";
    const r = await fetch(base + path, { ...opts, headers, mode: "cors", credentials: "omit", cache: "no-store" });
    return { status: r.status, data: await r.json().catch(() => ({})) };
  }
  async function api(path) {
    const { status, data } = await request(path);
    if (status !== 200) throw new Error(data.message || `HTTP ${status}`);
    return data;
  }
  const post = (path, body) => request(path, { method: "POST", body: JSON.stringify(body) });
  function setStatus(text, kind) {
    setText($("sys-text"), text);
    const cls = "dot" + (kind ? " " + kind : "");
    if ($("sys-dot").className !== cls) $("sys-dot").className = cls;
  }
  const visible = () => !$("tab-system").hidden;

  async function refresh() {
    clearTimeout(timer);
    if (!base || !visible()) return;
    if (loading) { again = true; return; }  // run once more when this one finishes
    loading = true;
    try {
      overview = await api("/api/overview");
      job = overview.job;
      unlockUser = overview.unlock_user || "";
      if (token && !overview.unlocked_for) setToken(null);  // ran out, or the service restarted
      else if (token) tokenUntil = Date.now() + overview.unlocked_for * 1000;
      if (view === "services") {
        const r = await api("/api/services");
        services = r.services;
        favorites = r.favorites || [];
      }
      if (view === "updates") updates = await api("/api/updates");
      setStatus(overview.dev ? "Connected (dev: changes are simulated)" : "Connected to the xeon", "live");
    } catch (e) {
      setStatus(`Can't reach the xeon's admin service (${e.message}). On the xeon: systemctl status xeon-admin`, "bad");
    } finally {
      loading = false;
    }
    render();
    const running = job && job.state === "running";
    if (again) { again = false; refresh(); return; }
    if (visible()) timer = setTimeout(refresh, running ? JOB_POLL_MS : POLL_MS);
  }

  /* ---------- the unlock (like sudo) ---------- */
  const unlockedFor = () => (token && Date.now() < tokenUntil ? Math.ceil((tokenUntil - Date.now()) / 1000) : 0);
  function setToken(t, seconds) {
    token = t || null;
    tokenUntil = token ? Date.now() + seconds * 1000 : 0;
    renderLock();
  }
  function renderLock() {
    const b = $("sys-lock");
    b.hidden = !base;
    const left = unlockedFor();
    setText(b, left ? `Unlocked · ${Math.ceil(left / 60)} min · Lock` : "Locked");
    b.classList.toggle("open", !!left);
    b.title = left ? "Changes don't ask for your password until this runs out. Click to lock now."
      : "Changes ask for your password first. Click to unlock for 15 minutes.";
  }
  /** Ask for the password and unlock. -> true if unlocked. */
  function unlock(why) {
    return XB.askPassword({
      title: "Unlock changes", user: unlockUser,
      text: `${why || "Changes on the xeon need your password."} It stays unlocked for 15 minutes after you last use it, like sudo.`,
      verify: async (password) => {
        let r;
        try { r = await post("/api/unlock", { password }); } catch (e) { return { ok: false, message: "Can't reach the xeon: " + e.message }; }
        if (r.status === 200 && r.data.ok) { setToken(r.data.token, r.data.expires_in); return { ok: true }; }
        return { ok: false, message: r.data.message || `HTTP ${r.status}` };
      },
    });
  }
  async function lockNow() {
    if (!token) return;
    try { await post("/api/lock", {}); } catch (e) { /* forgetting it here is what matters */ }
    setToken(null);
    XB.toast("Locked");
  }

  async function act(body, confirm, why) {
    if (confirm && !(await XB.confirm(confirm))) return;
    try {
      if (!unlockedFor() && !(await unlock(why))) return;
      let r = await post("/api/action", body);
      if (r.status === 401 && r.data.locked) {  // ran out between the check and the click
        setToken(null);
        if (!(await unlock(why))) return;
        r = await post("/api/action", body);
      }
      XB.toast(r.data.message || (r.data.ok ? "Done" : `HTTP ${r.status}`), !r.data.ok);
    } catch (e) {
      XB.toast("Request failed: " + e.message, true);
    }
    setTimeout(refresh, 600);
  }

  /* ---------- overview tiles ---------- */
  function tile(label, value, sub, kind, onClick) {
    const t = el(onClick ? "button" : "div", { class: "sys-tile" + (kind ? " " + kind : ""), type: onClick ? "button" : null },
      el("span", { class: "sys-tile-label" }, label), el("span", { class: "sys-tile-value" }, value),
      el("span", { class: "sys-tile-sub" }, sub || ""));
    if (onClick) t.addEventListener("click", onClick);
    return t;
  }
  function ago(t) { return t ? XB.shortDuration(Math.max(0, Math.round(Date.now() / 1000 - t))) + " ago" : "never"; }
  function hardwareTile() {
    const s = snap || {}, day = Date.now() / 1000 - 86400;
    const open = (s.events || []).filter(e => XB.isOpenAlarm(e) && Date.parse(e.time) / 1000 > day);
    const crit = open.some(e => XB.sevKind(e.severity) === "critical");
    const reachable = s.bmc && s.bmc.reachable;
    return tile("Hardware", !reachable ? "BMC offline" : open.length ? `${open.length} open alarm${open.length > 1 ? "s" : ""}` : "OK",
      !reachable ? "no sensor readings" : open.length ? open[0].message : "sensors and event log",
      !reachable || crit ? "critical" : open.length ? "warning" : null, () => show("health"));
  }
  function renderTiles() {
    const o = overview, tiles = [hardwareTile()];
    if (o) {
      const failed = o.failed.length, up = o.updates;
      tiles.push(
        tile("System", o.os, `${o.hostname} · kernel ${o.kernel}`),
        tile("Up", XB.duration(o.uptime_s), "since the last start"),
        tile("Services", failed ? `${failed} failed` : `${o.services.running} running`,
          failed ? o.failed.slice(0, 2).join(", ") + (failed > 2 ? "…" : "") : "none failed",
          failed ? "critical" : null, () => { svcFilter = failed ? "failed" : "all"; show("services"); }),
        tile("Updates", up.count ? `${up.count} waiting` : "Up to date",
          up.security ? `${up.security} security · checked ${ago(up.last_refresh)}` : `checked ${ago(up.last_refresh)}`,
          up.security ? "warning" : null, () => show("updates")),
        tile("Restart", o.reboot_required ? "Needed" : "Not needed",
          o.reboot_required ? `for ${o.reboot_required.slice(0, 2).join(", ") || "an update"}` : "nothing waiting on one",
          o.reboot_required ? "warning" : null, o.reboot_required ? () => power("reboot") : null),
        tile("Auto updates", o.auto_updates ? "On" : "Off",
          o.auto_updates ? "security fixes install by themselves" : "turn on in Cockpit, Software updates"));
    }
    // Rebuilt only when something shown changed, so hover and focus survive the polls.
    const sig = JSON.stringify(tiles.map(t => t.textContent + t.className));
    if (sig === tilesSig) return;
    tilesSig = sig;
    $("sys-tiles").replaceChildren(...tiles);
  }

  /* ---------- services ---------- */
  function stateOf(s) {
    if (s.active === "active") return s.sub === "running" ? ["good", "Running"] : ["neutral", s.sub === "exited" ? "Done" : s.sub];
    return STATE[s.active] || ["neutral", s.active || "?"];
  }
  const FILTERS = {
    all: () => true, running: s => s.active === "active" && s.sub === "running",
    failed: s => s.active === "failed", stopped: s => s.active === "inactive",
  };
  function buildServices(body) {
    const search = el("input", { type: "search", class: "sys-search", id: "sys-svc-search", placeholder: "Filter services",
      autocomplete: "off", spellcheck: "false", "aria-label": "Filter services" });
    search.addEventListener("input", () => { shownSig = ""; renderServices(); });
    const filt = el("span", { class: "filters", role: "group", "aria-label": "Show" });
    Object.keys(FILTERS).forEach(k => {
      const b = el("button", { type: "button", "data-svc": k }, k[0].toUpperCase() + k.slice(1));
      b.addEventListener("click", () => { svcFilter = k; shownSig = ""; renderServices(); });
      filt.append(b);
    });
    body.append(el("div", { class: "sys-toolbar" }, el("h2", {}, "Services"), search, filt),
      el("div", { class: "sys-list", id: "sys-list" }));
  }
  function svcButton(label, verb, s, danger) {
    const b = el("button", { type: "button", class: "btn sys-btn" + (danger ? " danger-soft" : "") }, label);
    const text = verb === "stop"
      ? `Stop ${s.name}? It stays stopped until you start it or the xeon restarts${s.enabled === "enabled" ? " (it starts at boot)" : ""}.`
      : `${label} ${s.name}?` + (s.name === "xeon-term.service" ? " Every open terminal will close." : "")
        + (s.name === "tailscaled.service" ? " The dashboard loses the xeon for a few seconds." : "");
    b.addEventListener("click", () => act({ action: "unit", verb, unit: s.name },
      { title: `${label} ${s.name}`, text, ok: label, danger: verb !== "start" }));
    return b;
  }
  function bootCell(s) {
    const words = BOOT[s.enabled] || s.enabled;
    const verb = s.enabled === "enabled" ? "disable" : s.enabled === "disabled" ? "enable" : null;
    if (!verb || !s.actions.includes(verb)) return el("span", { class: "sys-boot muted" }, words);
    const b = el("button", { type: "button", class: "sys-boot sys-boot-btn",
      title: verb === "enable" ? "Click to start it at boot" : "Click to stop it starting at boot" }, words);
    b.addEventListener("click", () => act({ action: "unit", verb, unit: s.name }, verb === "enable"
      ? { title: `Start ${s.name} at boot`, ok: "Start at boot",
        text: "It will start every time the xeon starts. This doesn't start it now." }
      : { title: `Don't start ${s.name} at boot`, ok: "Turn off at boot", danger: true,
        text: "It won't start by itself after the next restart. This doesn't stop it now." }));
    return b;
  }
  async function toggleFavorite(name, on) {
    try {
      const r = await post("/api/favorite", { unit: name, on });
      if (r.data.favorites) favorites = r.data.favorites;
      if (!r.data.ok) XB.toast(r.data.message, true);
    } catch (e) { XB.toast("Request failed: " + e.message, true); }
    shownSig = "";
    renderServices();
  }
  function serviceRow(s) {
    const [kind, label] = stateOf(s), can = (v) => s.actions.includes(v), fav = favorites.includes(s.name);
    const running = s.active === "active" || s.active === "activating";
    const actions = el("span", { class: "sys-actions" });
    if (running && can("restart")) actions.append(svcButton("Restart", "restart", s));
    if (running && can("stop")) actions.append(svcButton("Stop", "stop", s, true));
    if (!running && can("start")) actions.append(svcButton("Start", "start", s));
    const logsBtn = el("button", { type: "button", class: "btn sys-btn ghost" }, "Logs");
    logsBtn.addEventListener("click", () => { logQuery = { ...logQuery, unit: s.name, priority: "info" }; show("logs"); });
    actions.append(logsBtn);
    const star = el("button", { type: "button", class: "sys-star" + (fav ? " on" : ""), "aria-pressed": String(fav),
      "aria-label": `${fav ? "Unpin" : "Pin"} ${s.name}`, title: fav ? "Unpin from the top" : "Pin to the top" }, fav ? "★" : "☆");
    star.addEventListener("click", () => toggleFavorite(s.name, !fav));
    return el("div", { class: "sys-row svc" + (s.active === "failed" ? " failed" : "") + (fav ? " fav" : "") },
      el("span", { class: "sys-name" }, star, el("span", { class: "sys-name-text" },
        el("b", { class: "mono" }, s.name.replace(/\.service$/, "")), el("span", { class: "muted" }, s.description))),
      XB.statusPill(kind, label), bootCell(s), actions);
  }
  function renderServices() {
    const list = $("sys-list");
    if (!list) return;
    document.querySelectorAll("[data-svc]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.svc === svcFilter)));
    if (!services) { list.replaceChildren(el("p", { class: "muted" }, "Loading…")); return; }
    const q = ($("sys-svc-search").value || "").trim().toLowerCase();
    const rows = services.filter(FILTERS[svcFilter])
      .filter(s => !q || s.name.toLowerCase().includes(q) || s.description.toLowerCase().includes(q));
    const sig = svcFilter + "|" + q + "|" + favorites.join(",") + "|" + JSON.stringify(rows);
    if (sig === shownSig) return;  // nothing changed: keep the DOM (and any hover/focus)
    shownSig = sig;
    // Favorites first, in the same list (no separate place), then everything else.
    const pinned = rows.filter(s => favorites.includes(s.name)), rest = rows.filter(s => !favorites.includes(s.name));
    const out = pinned.map(serviceRow);
    if (pinned.length && rest.length) out.push(el("div", { class: "sys-divider", role: "separator" }));
    list.replaceChildren(...out, ...rest.map(serviceRow));
    if (!rows.length) list.append(el("p", { class: "muted" }, "No services match."));
  }

  /* ---------- updates ---------- */
  function buildUpdates(body) {
    const check = el("button", { type: "button", class: "btn" }, "Check for updates");
    check.addEventListener("click", () => act({ action: "refresh" }, null, "Checking for updates runs apt update as root."));
    const install = el("button", { type: "button", class: "btn primary", id: "sys-install" }, "Install updates");
    install.addEventListener("click", () => {
      const n = updates ? updates.packages.length : 0;
      act({ action: "upgrade" }, { title: `Install ${n} update${n === 1 ? "" : "s"}`, ok: "Install",
        text: "Runs apt upgrade on the xeon. Services may restart as packages update. You can watch the output here." });
    });
    body.append(el("div", { class: "sys-toolbar" }, el("h2", {}, "Updates"),
      el("span", { class: "muted", id: "sys-upd-sum" }), el("span", { class: "spacer" }), check, install),
      el("div", { id: "sys-job" }), el("div", { class: "sys-list", id: "sys-list" }));
  }
  function renderJob() {
    const box = $("sys-job");
    if (!box) return;
    if (!job) { box.replaceChildren(); return; }
    const [doing, done] = JOB_NAMES[job.kind] || ["Running an update job", "Update job done"];
    const [kind, label] = job.state === "running" ? ["info", `${doing}…`]
      : job.state === "done" ? ["good", `${done} ${ago(job.finished)}`]
      : ["critical", `${doing} failed (exit ${job.exit_code})`];
    const lines = (job.log || []).slice(-40).join("\n");
    box.replaceChildren(el("div", { class: "sys-job" }, XB.statusPill(kind, label),
      job.reboot_required ? el("span", { class: "muted" }, " · a restart is needed to finish") : null,
      lines ? el("pre", { class: "sys-log" }, lines) : null));
    const pre = box.querySelector("pre");
    if (pre) pre.scrollTop = pre.scrollHeight;
  }
  function fullUpgrade() {
    act({ action: "full-upgrade" }, { title: "Install held-back updates too", ok: "Full upgrade",
      text: "Runs apt full-upgrade on the xeon. It may add new packages (often a new kernel) but never removes any: "
        + "apt stops instead. A restart is usually needed afterwards." });
  }
  function renderUpdates() {
    renderJob();
    const list = $("sys-list");
    if (!list) return;
    if (!updates) { list.replaceChildren(el("p", { class: "muted" }, "Loading…")); return; }
    const pk = updates.packages, sec = pk.filter(p => p.security).length, busy = !!(job && job.state === "running");
    setText($("sys-upd-sum"), pk.length
      ? `${pk.length} waiting${sec ? `, ${sec} security` : ""} · lists refreshed ${ago(updates.last_refresh)}`
      : `Up to date · lists refreshed ${ago(updates.last_refresh)}`);
    $("sys-install").disabled = !pk.length || busy;
    const sig = JSON.stringify(pk) + JSON.stringify(updates.kept_back) + busy;
    if (sig === shownSig) return;
    shownSig = sig;
    list.replaceChildren(...pk.map(p => el("div", { class: "sys-row pkg" },
      el("b", { class: "mono" }, p.name),
      el("span", { class: "mono muted sys-ver" }, `${p.from || "new"} → ${p.to}`),
      p.security ? XB.statusPill("warning", "Security") : el("span", { class: "muted" }, "Update"),
      el("span", { class: "muted sys-origin" }, p.origin))));
    if (!pk.length) list.append(el("p", { class: "muted" }, "Nothing to install."));
    if (updates.kept_back.length) {
      const btn = el("button", { type: "button", class: "btn" }, "Install held-back too");
      btn.disabled = busy;
      btn.addEventListener("click", fullUpgrade);
      list.append(el("div", { class: "sys-held" }, el("span", { class: "muted" },
        `Held back: ${updates.kept_back.join(", ")}. These need a full upgrade (new dependencies, often a new kernel).`), btn));
    }
  }

  /* ---------- logs ---------- */
  function seg(name, options, key) {
    const g = el("span", { class: "filters", role: "group", "aria-label": name });
    options.forEach(([value, label]) => {
      const b = el("button", { type: "button", "aria-pressed": String(logQuery[key] === value) }, label);
      b.addEventListener("click", () => {
        logQuery = { ...logQuery, [key]: value };
        g.querySelectorAll("button").forEach((x, i) => x.setAttribute("aria-pressed", String(options[i][0] === value)));
        loadLogs();
      });
      g.append(b);
    });
    return g;
  }
  function buildLogs(body) {
    const unit = el("input", { type: "search", class: "sys-search", id: "sys-log-unit", placeholder: "Service (optional)",
      autocomplete: "off", spellcheck: "false", "aria-label": "Only this service" });
    const grep = el("input", { type: "search", class: "sys-search", id: "sys-log-grep", placeholder: "Find text",
      autocomplete: "off", spellcheck: "false", "aria-label": "Find text" });
    unit.value = logQuery.unit;
    grep.value = logQuery.grep;
    const go = el("button", { type: "button", class: "btn" }, "Refresh");
    const follow = el("button", { type: "button", class: "btn sys-follow", id: "sys-follow", "aria-pressed": String(following),
      title: "Show new lines as they arrive, like journalctl -f" }, "Follow");
    const submit = () => { logQuery = { ...logQuery, unit: unit.value.trim(), grep: grep.value.trim() }; loadLogs(); };
    go.addEventListener("click", submit);
    follow.addEventListener("click", () => setFollow(!following));
    [unit, grep].forEach(i => i.addEventListener("keydown", e => { if (e.key === "Enter") submit(); }));
    body.append(el("div", { class: "sys-toolbar" }, el("h2", {}, "Logs"),
      seg("Level", [["err", "Errors"], ["warning", "Warnings"], ["info", "Everything"]], "priority"),
      seg("Time", [["1h", "1 h"], ["24h", "24 h"], ["boot", "This boot"], ["7d", "7 days"]], "since")),
      el("div", { class: "sys-toolbar" }, unit, grep, go, follow),
      el("div", { class: "sys-list logs", id: "sys-list" }, el("p", { class: "muted" }, "Loading…")));
  }
  function logParams(after) {
    const q = new URLSearchParams({ ...logQuery, limit: String(LOG_LIMIT) });
    if (!logQuery.unit) q.delete("unit");
    if (!logQuery.grep) q.delete("grep");
    if (after) q.set("after", after);
    return q;
  }
  async function loadLogs() {
    try {
      const r = await api("/api/logs?" + logParams());
      logs = r.entries;
      cursor = r.cursor || null;
    } catch (e) {
      logs = null;
      const list = $("sys-list");
      if (list) list.replaceChildren(el("p", { class: "muted" }, "Couldn't load logs: " + e.message));
      return;
    }
    renderLogs(0);
  }
  /** Follow: only what's newer than the last line shown, every few seconds. */
  async function followTick() {
    clearTimeout(followTimer);
    if (!following || view !== "logs" || !visible()) { setFollow(false); return; }
    try {
      if (!cursor) await loadLogs();
      else {
        const r = await api("/api/logs?" + logParams(cursor));
        if (r.entries.length) {
          logs = [...r.entries, ...(logs || [])].slice(0, LOG_LIMIT);
          cursor = r.cursor || cursor;
          renderLogs(r.entries.length);
        }
      }
    } catch (e) { /* a missed tick is fine; try again */ }
    if (following) followTimer = setTimeout(followTick, FOLLOW_MS);
  }
  function setFollow(on) {
    following = on;
    clearTimeout(followTimer);
    const b = $("sys-follow");
    if (b) b.setAttribute("aria-pressed", String(on));
    if (on) followTick();
  }
  function renderLogs(fresh) {
    const list = $("sys-list");
    if (!list || !logs) return;
    list.replaceChildren(...logs.map((e, i) => {
      const kind = e.p <= 3 ? "critical" : e.p === 4 ? "warning" : null;
      return el("div", { class: "sys-row log" + (kind ? " " + kind : "") + (i < fresh ? " fresh" : "") },
        el("span", { class: "mono muted" }, XB.when(e.t * 1000)),
        el("span", { class: "sys-prio" }, PRIO[e.p] || String(e.p)),
        el("span", { class: "mono sys-src" }, e.ident || e.unit.replace(/\.service$/, "")),
        el("span", { class: "sys-msg" }, e.msg.trim()));
    }));
    if (!logs.length) list.append(el("p", { class: "muted" }, following
      ? "Nothing yet. New lines show up here as they arrive." : "Nothing matches. Try a longer time or a lower level."));
  }

  /* ---------- cockpit ---------- */
  function buildCockpit(body) {
    const root = cockpitBase;
    body.append(el("div", { class: "sys-toolbar" }, el("h2", {}, "Cockpit")),
      el("p", { class: "muted sys-note" }, "Everything this tab doesn't do yet lives in Cockpit, the xeon's full admin panel. "
        + "Log in as rom. It can do anything sudo can, so it's on the tailnet only."),
      el("div", { class: "sys-links" }, ...COCKPIT_PAGES.map(([label, path, desc]) => root
        ? el("a", { class: "sys-link", href: root + path, target: "_blank", rel: "noopener noreferrer" },
          el("b", {}, label), el("span", { class: "muted" }, desc))
        : el("div", { class: "sys-link" }, el("b", {}, label), el("span", { class: "muted" }, desc)))));
  }

  /* ---------- views ---------- */
  function show(v) {
    if (!VIEWS.includes(v)) return;
    if (v !== "health" && !base) v = "health";  // the software sections need the admin API
    if (v !== "logs") setFollow(false);
    view = v;
    shownSig = "";
    if (XB.prefs && XB.prefs.sysView !== v) XB.setPrefs({ sysView: v });
    document.querySelectorAll(".sys-nav [data-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.view === v)));
    $("sys-health").hidden = v !== "health";
    $("sys-view").hidden = v === "health";
    const body = $("sys-view");
    body.replaceChildren();
    if (v === "health") { XB.rerender(); refresh(); return; }
    ({ services: buildServices, updates: buildUpdates, logs: buildLogs, cockpit: buildCockpit })[v](body);
    render();
    if (v === "logs") loadLogs();
    else refresh();
  }
  function render() {
    renderTiles();
    renderLock();
    if (view === "services") renderServices();
    if (view === "updates") renderUpdates();
  }

  /* ---------- clean OS restart / shutdown (also offered in the power menu) ---------- */
  function power(verb) {
    const reboot = verb === "reboot";
    return act({ action: verb }, {
      title: reboot ? "Restart the OS" : "Shut down the OS", ok: reboot ? "Restart" : "Shut down", danger: true, typeXeon: true,
      text: reboot
        ? "Debian stops every service properly, then the xeon boots again (a few minutes). Open terminals close."
        : "Debian stops every service properly and powers off. Start it again with Power on in this menu.",
    }, reboot ? "Restarting the OS needs your password." : "Shutting down needs your password.");
  }

  function derivedCockpit(url) {
    try { const u = new URL(url); return `${u.protocol}//${u.hostname}:9090`; } catch (e) { return null; }
  }

  XB.system = {
    /** The software sections (and the OS power items) need the xeon's admin API. */
    adminAvailable: (s) => !!(s && s.admin && s.admin.url),
    power,
    show,
    view: () => view || "health",
    /** For the power menu's BMC actions: a one-use pass for this action from the xeon (after
        the unlock), which the page hands to the Jetson so it never sees the token itself.
        null when the xeon can't be reached (the Jetson decides, see web.py), false if the
        password prompt was cancelled. */
    async grantFor(action, force) {
      if (!base) return null;
      try {
        await request("/api/unlocked", { signal: AbortSignal.timeout(PROBE_MS) });
      } catch (e) { return null; }
      const why = "Power actions on the xeon need your password.";
      if (force) setToken(null);
      if (!unlockedFor() && !(await unlock(why))) return false;
      let r = await post("/api/grant", { action });
      if (r.status === 401 && r.data.locked) {
        setToken(null);
        if (!(await unlock(why))) return false;
        r = await post("/api/grant", { action });
      }
      return r.data.ok ? r.data.grant : null;
    },
    /** Every poll, whatever tab is showing: where the admin API is (the power menu needs it). */
    sync(s) {
      snap = s;
      const next = s.admin && s.admin.url || null;
      cockpitBase = s.admin && (s.admin.cockpit || derivedCockpit(s.admin.url)) || null;
      if (next === base && synced) return;
      synced = true;
      base = next;
      overview = services = updates = null;
      setToken(null);
      document.querySelectorAll(".sys-nav [data-admin]").forEach(b => { b.hidden = !base; });
    },
    /** Every poll while the tab is visible. */
    update(s) {
      XB.system.sync(s);
      if (!base) setStatus(s.bmc && s.bmc.reachable ? "Hardware health from the BMC" : "Can't reach the BMC",
        s.bmc && s.bmc.reachable ? "live" : "bad");
      if (!view) { show((XB.prefs && XB.prefs.sysView) || "health"); return; }
      renderTiles();
      renderLock();
    },
    /** The tab was just shown. */
    shown(s) {
      if (s) XB.system.update(s);
      if (base) refresh();
    },
  };

  $("sys-lock").addEventListener("click", () => (unlockedFor() ? lockNow()
    : unlock().then(ok => { if (ok) XB.toast("Unlocked for 15 minutes"); })));
  document.querySelectorAll(".sys-nav [data-view]").forEach(b => b.addEventListener("click", () => show(b.dataset.view)));
  setInterval(() => { if (token) renderLock(); }, 15000);
})(window.XB);
