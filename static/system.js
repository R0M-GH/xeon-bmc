/* System tab: services, updates, logs and a clean OS restart/shutdown on the xeon, through
   its admin API (agent/xeon_admin.py), plus a Cockpit section for everything else.
   The browser calls the xeon directly (CORS); the Jetson only says where it is.
   Everything from the xeon goes into the page as text (XB.el), never as HTML. */
"use strict";
(function (XB) {
  const { $, el, setText } = XB;
  const VIEWS = ["services", "updates", "logs", "cockpit"];
  const POLL_MS = 5000, JOB_POLL_MS = 2000, LOG_LIMIT = 300;
  // Cockpit pages worth jumping to (path under the Cockpit address).
  const COCKPIT_PAGES = [
    ["Overview", "/system", "Health, usage, hardware and the system's own settings"],
    ["Logs", "/system/logs", "The full journal with every filter"],
    ["Services", "/system/services", "Enable or disable at boot, timers, sockets, targets"],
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

  let base = null, cockpitBase = null, view = "services";
  let overview = null, services = null, updates = null, job = null, logs = null;
  let svcFilter = "all", logQuery = { priority: "warning", since: "24h", unit: "", grep: "" };
  let timer = null, loading = false, again = false, shownSig = "";

  /* ---------- talking to the xeon ---------- */
  async function api(path, opts = {}) {
    const r = await fetch(base + path, {
      ...opts, mode: "cors", credentials: "omit", cache: "no-store",
      headers: { "X-Xeon-Admin": "1", ...(opts.headers || {}) },
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok && !(opts.method === "POST" && "ok" in data)) throw new Error(data.message || `HTTP ${r.status}`);
    return data;
  }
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
      if (view === "services") services = (await api("/api/services")).services;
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

  async function act(body, confirm) {
    if (confirm && !(await XB.confirm(confirm))) return;
    try {
      const r = await api("/api/action", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body) });
      XB.toast(r.message || (r.ok ? "Done" : "Failed"), !r.ok);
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
  function renderTiles() {
    const o = overview;
    if (!o) { $("sys-tiles").replaceChildren(); return; }
    const failed = o.failed.length, up = o.updates;
    $("sys-tiles").replaceChildren(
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
  function renderServices() {
    const list = $("sys-list");
    if (!list) return;
    document.querySelectorAll("[data-svc]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.svc === svcFilter)));
    if (!services) { list.replaceChildren(el("p", { class: "muted" }, "Loading…")); return; }
    const q = ($("sys-svc-search").value || "").trim().toLowerCase();
    const rows = services.filter(FILTERS[svcFilter])
      .filter(s => !q || s.name.toLowerCase().includes(q) || s.description.toLowerCase().includes(q));
    const sig = svcFilter + "|" + q + "|" + JSON.stringify(rows);
    if (sig === shownSig) return;  // nothing changed: keep the DOM (and any hover/focus)
    shownSig = sig;
    list.replaceChildren(...rows.map(s => {
      const [kind, label] = stateOf(s), can = (v) => s.actions.includes(v);
      const running = s.active === "active" || s.active === "activating";
      const actions = el("span", { class: "sys-actions" });
      if (running && can("restart")) actions.append(svcButton("Restart", "restart", s));
      if (running && can("stop")) actions.append(svcButton("Stop", "stop", s, true));
      if (!running && can("start")) actions.append(svcButton("Start", "start", s));
      const logsBtn = el("button", { type: "button", class: "btn sys-btn ghost" }, "Logs");
      logsBtn.addEventListener("click", () => { logQuery = { ...logQuery, unit: s.name, priority: "info" }; show("logs"); });
      actions.append(logsBtn);
      return el("div", { class: "sys-row svc" + (s.active === "failed" ? " failed" : "") },
        el("span", { class: "sys-name" }, el("b", { class: "mono" }, s.name.replace(/\.service$/, "")),
          el("span", { class: "muted" }, s.description)),
        XB.statusPill(kind, label),
        el("span", { class: "sys-boot muted" }, BOOT[s.enabled] || s.enabled),
        actions);
    }));
    if (!rows.length) list.append(el("p", { class: "muted" }, "No services match."));
  }

  /* ---------- updates ---------- */
  function buildUpdates(body) {
    const check = el("button", { type: "button", class: "btn" }, "Check for updates");
    check.addEventListener("click", () => act({ action: "refresh" }));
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
    const what = job.kind === "refresh" ? "Checking for updates" : "Installing updates";
    const [kind, label] = job.state === "running" ? ["info", `${what}…`]
      : job.state === "done" ? ["good", `${job.kind === "refresh" ? "Checked for updates" : "Updates installed"} ${ago(job.finished)}`]
      : ["critical", `${what} failed (exit ${job.exit_code})`];
    const lines = (job.log || []).slice(-40).join("\n");
    box.replaceChildren(el("div", { class: "sys-job" }, XB.statusPill(kind, label),
      job.reboot_required ? el("span", { class: "muted" }, " · a restart is needed to finish") : null,
      lines ? el("pre", { class: "sys-log" }, lines) : null));
    const pre = box.querySelector("pre");
    if (pre) pre.scrollTop = pre.scrollHeight;
  }
  function renderUpdates() {
    renderJob();
    const list = $("sys-list");
    if (!list) return;
    if (!updates) { list.replaceChildren(el("p", { class: "muted" }, "Loading…")); return; }
    const pk = updates.packages, sec = pk.filter(p => p.security).length;
    setText($("sys-upd-sum"), pk.length
      ? `${pk.length} waiting${sec ? `, ${sec} security` : ""} · lists refreshed ${ago(updates.last_refresh)}`
      : `Up to date · lists refreshed ${ago(updates.last_refresh)}`);
    $("sys-install").disabled = !pk.length || (job && job.state === "running");
    const sig = JSON.stringify(pk) + JSON.stringify(updates.kept_back);
    if (sig === shownSig) return;
    shownSig = sig;
    list.replaceChildren(...pk.map(p => el("div", { class: "sys-row pkg" },
      el("b", { class: "mono" }, p.name),
      el("span", { class: "mono muted sys-ver" }, `${p.from || "new"} → ${p.to}`),
      p.security ? XB.statusPill("warning", "Security") : el("span", { class: "muted" }, "Update"),
      el("span", { class: "muted sys-origin" }, p.origin))));
    if (!pk.length) list.append(el("p", { class: "muted" }, "Nothing to install."));
    if (updates.kept_back.length) list.append(el("p", { class: "muted" },
      `Held back (need a full upgrade, do it in the Terminal): ${updates.kept_back.join(", ")}`));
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
    const submit = () => { logQuery = { ...logQuery, unit: unit.value.trim(), grep: grep.value.trim() }; loadLogs(); };
    go.addEventListener("click", submit);
    [unit, grep].forEach(i => i.addEventListener("keydown", e => { if (e.key === "Enter") submit(); }));
    body.append(el("div", { class: "sys-toolbar" }, el("h2", {}, "Logs"),
      seg("Level", [["err", "Errors"], ["warning", "Warnings"], ["info", "Everything"]], "priority"),
      seg("Time", [["1h", "1 h"], ["24h", "24 h"], ["boot", "This boot"], ["7d", "7 days"]], "since")),
      el("div", { class: "sys-toolbar" }, unit, grep, go),
      el("div", { class: "sys-list logs", id: "sys-list" }, el("p", { class: "muted" }, "Loading…")));
  }
  async function loadLogs() {
    const q = new URLSearchParams({ ...logQuery, limit: String(LOG_LIMIT) });
    if (!logQuery.unit) q.delete("unit");
    if (!logQuery.grep) q.delete("grep");
    try {
      logs = (await api("/api/logs?" + q)).entries;
    } catch (e) {
      logs = null;
      const list = $("sys-list");
      if (list) list.replaceChildren(el("p", { class: "muted" }, "Couldn't load logs: " + e.message));
      return;
    }
    renderLogs();
  }
  function renderLogs() {
    const list = $("sys-list");
    if (!list || !logs) return;
    list.replaceChildren(...logs.map(e => {
      const kind = e.p <= 3 ? "critical" : e.p === 4 ? "warning" : null;
      return el("div", { class: "sys-row log" + (kind ? " " + kind : "") },
        el("span", { class: "mono muted" }, XB.when(e.t * 1000)),
        el("span", { class: "sys-prio" }, PRIO[e.p] || String(e.p)),
        el("span", { class: "mono sys-src" }, e.ident || e.unit.replace(/\.service$/, "")),
        el("span", { class: "sys-msg" }, e.msg.trim()));
    }));
    if (!logs.length) list.append(el("p", { class: "muted" }, "Nothing matches. Try a longer time or a lower level."));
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
    view = v;
    shownSig = "";
    document.querySelectorAll(".sys-nav [data-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.view === v)));
    const body = $("sys-view");
    body.replaceChildren();
    ({ services: buildServices, updates: buildUpdates, logs: buildLogs, cockpit: buildCockpit })[v](body);
    render();
    if (v === "logs") loadLogs();
    else refresh();
  }
  function render() {
    renderTiles();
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
    });
  }

  function derivedCockpit(url) {
    try { const u = new URL(url); return `${u.protocol}//${u.hostname}:9090`; } catch (e) { return null; }
  }

  XB.system = {
    available: (s) => !!(s && s.admin && s.admin.url),
    power,
    /** Every poll while the tab is visible. */
    update(s) {
      const next = s.admin && s.admin.url || null;
      cockpitBase = s.admin && (s.admin.cockpit || derivedCockpit(s.admin.url)) || null;
      if (next !== base) { base = next; overview = services = updates = null; }
      if (!$("sys-view").firstChild) show(view);
    },
    /** The tab was just shown. */
    shown(s) {
      if (s) XB.system.update(s);
      if (base) refresh();
    },
  };

  document.querySelectorAll(".sys-nav [data-view]").forEach(b => b.addEventListener("click", () => show(b.dataset.view)));
})(window.XB);
