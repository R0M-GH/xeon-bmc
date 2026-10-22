/* Page core: preferences, header (power menu, status pills), the BMC health panel (in the
   System tab), settings, the confirm and password dialogs, polling. */
"use strict";
(function (XB) {
  const { $, el, setText } = XB;
  const PREFS_KEY = "xeon-bmc-prefs";
  const DEFAULT_PREFS = Object.freeze({ theme: "system", units: "C", refresh: 1, eventFilter: "all", tab: "board",
    range: "10m", perfItem: "cpu", procGroup: true, procSort: { key: "cpu_pct", dir: -1 } });
  const TABS = ["board", "performance", "processes", "system", "terminal"];
  // Old names that now live inside another tab: #health is System, Health.
  const TAB_ALIASES = { health: ["system", "health"] };
  const DAY = 86400;

  let prefs = loadPrefs();
  let last = null, demoTick = null, helperSeen = false, pollTimer = null;
  let demoT0 = Date.now() / 1000;
  let pending = null;  // action waiting for confirmation
  // Panels are rebuilt on every poll. A rebuild between mousedown and mouseup would eat
  // the click, so while a pointer is pressed the render waits until it's released.
  let pointerDown = false, renderWaiting = false;

  /* ---------- preferences (immutable updates) ---------- */
  function loadPrefs() {
    try {
      const merged = { ...DEFAULT_PREFS, ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") };
      const tab = TAB_ALIASES[merged.tab] ? TAB_ALIASES[merged.tab][0] : merged.tab;
      return { ...merged, tab: TABS.includes(tab) ? tab : "board",
        range: XB.RANGES[merged.range] ? merged.range : "10m" };
    } catch (e) { return { ...DEFAULT_PREFS }; }
  }
  function setPrefs(patch) {
    prefs = { ...prefs, ...patch };
    try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch (e) { /* private mode */ }
    applyPrefs();
  }
  function applyPrefs() {
    XB.prefs = prefs;
    const dark = prefs.theme === "dark" || (prefs.theme === "system" && !matchMedia("(prefers-color-scheme: light)").matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    // Phone status bar / browser chrome follows the page color.
    document.querySelector('meta[name="theme-color"]').content = dark ? "#0b0c0c" : "#f4f3ef";
    TABS.forEach(t => {
      const active = t === prefs.tab;
      $("tab-" + t).hidden = !active;
      const b = $("tab-btn-" + t);
      b.setAttribute("aria-selected", String(active));
      b.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll(".seg[data-pref] button").forEach(b =>
      b.setAttribute("aria-pressed", String(String(prefs[b.parentElement.dataset.pref]) === b.dataset.value)));
    document.querySelectorAll("[data-filter]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.filter === prefs.eventFilter)));
    document.querySelectorAll("[data-range]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.range === prefs.range)));
    $("proc-group").checked = prefs.procGroup;
    schedule(0);
    if (last) render(last);
    if (prefs.tab === "terminal") XB.term.shown(last);
    if (prefs.tab === "system") XB.system.shown(last);
  }

  /* ---------- header ---------- */
  // Same idea as XB.setText: skip writes that change nothing (see the note there).
  const setClass = (node, cls) => { if (node.className !== cls) node.className = cls; };
  function renderHeader(s) {
    const sys = s.system || {}, bmc = s.bmc || {};
    setText($("subtitle"), [sys.manufacturer, sys.model].filter(Boolean).join(" ") || "Supermicro BMC");
    const power = sys.power;
    const state = power === "On" ? "on" : power === "Off" ? "off" : "unknown";
    if ($("power-btn").dataset.state !== state) $("power-btn").dataset.state = state;
    setText($("power-text"), power === "On" ? "Running" : power === "Off" ? "Off" : "Power ?");
    const open = (s.events || []).filter(e => { const t = Date.parse(e.time) / 1000; return !isNaN(t) && Date.now() / 1000 - t < DAY && XB.isOpenAlarm(e); });
    const kind = open.length ? (open.some(e => XB.sevKind(e.severity) === "critical") ? "critical" : "warning") : XB.healthKind(sys.health);
    const healthLabel = open.length ? `${open.length} open alarm${open.length > 1 ? "s" : ""}` : sys.health ? `Health ${sys.health}` : "Health unknown";
    const chip = $("chip-health");
    if (chip.dataset.shown !== kind + "|" + healthLabel) {
      chip.dataset.shown = kind + "|" + healthLabel;
      chip.replaceChildren(XB.pillIcon(kind), el("span", {}, healthLabel));
    }
    const live = !!bmc.reachable;
    setClass($("bmc-dot"), "dot " + (live ? "live" : "bad"));
    const mode = s.mode === "browser-demo" ? "demo (browser)" : s.mode === "demo" ? "demo" : null;
    setText($("bmc-text"), mode ? `BMC ${mode}` : `BMC ${live ? "live" : "offline"}`);
    setText($("bmc-fw"), !mode && bmc.firmware ? ` · fw ${bmc.firmware}` : "");  // hidden on phones to save room
    setClass($("host-dot"), "dot " + (s.host ? "live" : "bad"));
    setText($("host-text"), s.host ? `Host up ${XB.duration(s.host.uptime_s)}` : "Host agent offline");
    const banner = $("banner");
    const display = !live && bmc.error ? "block" : "none";
    if (banner.style.display !== display) banner.style.display = display;
    setText(banner, !live && bmc.error ? "Can't reach the BMC: " + bmc.error : "");
    $("main").classList.toggle("stale", !live);
    setText($("board-aside"), `updated ${new Date((s.ts || 0) * 1000).toLocaleTimeString([], { hour12: false })}`);
  }

  /* ---------- power menu ---------- */
  const ACTION_HINTS = {
    power_on: "Start the machine", soft_off: "Like a short press of the power button: the OS shuts down cleanly", reset: "Instant restart, no shutdown",
    power_cycle: "Off, then on again", power_off: "Cuts power immediately, like holding the button", identify: "Blinks the ID light for 30 s",
  };
  function renderPowerMenu(s) {
    const c = s.controls || {}, power = (s.system || {}).power;
    $("power-menu-head").textContent = power === "On" ? "The xeon is running" : power === "Off" ? "The xeon is off" : "Power state unknown";
    const items = Object.entries(c.actions || {}).map(([action, label]) => {
      const destructive = (c.destructive || []).includes(action);
      const b = el("button", { type: "button", role: "menuitem", class: "menu-item" + (destructive ? " danger" : ""), "data-fkey": "pm-" + action },
        el("span", { class: "mi-label" }, label), ACTION_HINTS[action] ? el("span", { class: "mi-hint" }, ACTION_HINTS[action]) : null);
      b.disabled = !c.enabled || (action === "power_on" && power === "On") || (destructive && power === "Off");
      b.addEventListener("click", () => { closePowerMenu(); askConfirm(action, label, destructive); });
      return b;
    });
    if (XB.system.adminAvailable(s)) {  // clean restart/shutdown through the xeon's own OS
      items.unshift(el("div", { class: "menu-head" }, "Hardware (BMC)"));
      items.push(el("div", { class: "menu-head" }, "Operating system"));
      [["reboot", "Restart OS", "Clean restart: services stop properly, then it boots again"],
        ["poweroff", "Shut down OS", "Clean shutdown, then power off"]].forEach(([verb, label, hint]) => {
        const b = el("button", { type: "button", role: "menuitem", class: "menu-item danger", "data-fkey": "pm-os-" + verb },
          el("span", { class: "mi-label" }, label), el("span", { class: "mi-hint" }, hint));
        b.disabled = power !== "On";
        b.addEventListener("click", () => { closePowerMenu(); XB.system.power(verb); });
        items.push(b);
      });
    }
    $("power-items").replaceChildren(...items);
    $("controls-note").textContent = c.enabled
      ? (c.demo ? "Demo mode: nothing is sent to a real machine." : "Each action asks first. Fan mode needs the BMC's Administrator account: use the BMC web page.")
      : "Controls are off. Start the dashboard with --enable-controls and give the BMC account Operator privilege.";
    if (c.enabled && !c.demo && XB.system.adminAvailable(s)) {
      $("controls-note").textContent += " Shut down, reset, power cycle and power off need your password. "
        + "When the xeon's OS has stopped answering, Hard reset and Power cycle work without it.";
    }
  }
  function openPowerMenu() {
    $("power-menu").hidden = false;
    $("power-btn").setAttribute("aria-expanded", "true");
    if (last) renderPowerMenu(last);
    const first = $("power-items").querySelector("button:not(:disabled)");
    if (first) first.focus();
  }
  function closePowerMenu(refocus) {
    if ($("power-menu").hidden) return;
    $("power-menu").hidden = true;
    $("power-btn").setAttribute("aria-expanded", "false");
    if (refocus) $("power-btn").focus();
  }

  /* ---------- BMC health (System tab, Health section) ---------- */
  function renderEvents(s) {
    const keep = { all: () => true, warn: (k) => k === "warning" || k === "critical", crit: (k) => k === "critical" }[prefs.eventFilter] || (() => true);
    const ul = $("events"), items = (s.events || []).filter(e => keep(XB.sevKind(e.severity)));
    ul.replaceChildren(...items.slice(0, 12).map(e => {
      const resolved = "resolved_after_s" in e, li = el("li", { class: resolved ? "resolved" : null });
      const msg = el("span", { class: "msg" }, e.message);
      if (resolved) msg.append(el("span", { class: "cleared" }, ` · back to normal${e.resolved_after_s != null ? " after " + XB.shortDuration(e.resolved_after_s) : ""}` +
        (e.related ? ` (${e.related + 1} alarms)` : "")));
      li.append(el("span", { class: "when" }, XB.when(e.time)), XB.statusPill(XB.sevKind(e.severity), e.severity || "Info"), msg);
      return li;
    }));
    if (!items.length) ul.appendChild(el("li", { class: "muted" }, "No matching events"));
  }
  function renderSensors(s) {
    const rows = (s.temps || []).filter(t => !/^cpu\s*[12]/i.test(t.name || "")).map(t =>
      el("tr", {}, el("td", {}, t.name.replace(/ Temp$/, "")), el("td", { class: "num" }, XB.temp(t.c)), el("td", { class: "num muted" }, XB.temp(t.warn))));
    (s.fans || []).forEach(f => rows.push(el("tr", {}, el("td", {}, f.name), el("td", { class: "num" }, `${Math.round(f.rpm)} rpm`),
      el("td", { class: "num muted" }, f.health || ""))));
    $("sensors").replaceChildren(...rows);
    if (!rows.length) $("sensors").appendChild(el("tr")).appendChild(el("td", { class: "muted", colspan: 3 }, "No sensor readings"));
  }

  /* ---------- settings: links ---------- */
  function renderLinks() {
    const host = location.hostname, onTailnet = host.endsWith(".ts.net");
    const suffix = onTailnet ? host.split(".").slice(1).join(".") : "<tailnet>.ts.net";
    const items = [
      ["BMC web page: remote console, fan mode", "https://192.168.137.50/", true],
      ["Cockpit: Linux admin on the xeon (services, updates, storage)", `https://xeon.${suffix}:9090/`, onTailnet],
    ];
    const lis = items.map(([label, url, linkable]) => el("li", {}, linkable
      ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, label) : el("span", { class: "muted" }, `${label} (${url})`)));
    lis.push(el("li", {}, "Remote desktop: Windows Remote Desktop app → ", el("code", {}, "xeon")));
    $("links").replaceChildren(...lis);
  }

  /* ---------- confirm + run a control ---------- */
  function openConfirm({ title, text, ok = "Run", danger = false, typeXeon = false }) {
    $("confirm-title").textContent = title;
    $("confirm-text").textContent = text;
    $("confirm-type-wrap").classList.toggle("hidden", !typeXeon);
    $("confirm-input").value = "";
    $("confirm-ok").textContent = ok;
    $("confirm-ok").disabled = typeXeon;
    $("confirm-ok").className = "btn " + (danger ? "danger" : "primary");
    $("confirm").showModal();
  }
  function askConfirm(action, label, destructive) {
    pending = { action, label };
    openConfirm({ title: label, danger: destructive, typeXeon: destructive, text: destructive
      ? "This interrupts whatever is running on the xeon. Unsaved work may be lost."
      : "Send this command to the BMC?" });
  }
  /** For other tabs (System): resolves true if confirmed, false if cancelled. */
  XB.confirm = (opts) => new Promise((resolve) => {
    if (pending && pending.resolve) pending.resolve(false);
    pending = { resolve };
    openConfirm(opts);
  });
  function cancelPending() {
    const p = pending;
    pending = null;
    if (p && p.resolve) p.resolve(false);
  }
  async function runPending() {
    const p = pending;
    pending = null;
    $("confirm").close();
    if (!p) return;
    if (p.resolve) { p.resolve(true); return; }
    if (last && last.controls && last.controls.demo && !XB.system.adminAvailable(last)) {
      toast(`Demo: would run "${p.label}"`);
      return;
    }
    const destructive = ((last && last.controls && last.controls.destructive) || []).includes(p.action);
    try {
      // Destructive ones need a one-use pass from the xeon, after your password (the server checks).
      let grant = destructive ? await XB.system.grantFor(p.action) : null;
      if (grant === false) return;  // the password prompt was cancelled
      let data = await sendControl(p.action, grant);
      if (data.locked) {  // the unlock ran out in between: ask once more
        grant = await XB.system.grantFor(p.action, true);
        if (grant === false) return;
        data = await sendControl(p.action, grant);
      }
      toast(data.message, !data.ok);
    } catch (e) { toast("Request failed: " + e.message, true); }
  }
  async function sendControl(action, grant) {
    const headers = { "Content-Type": "application/json", "X-Xeon-BMC": "1" };
    if (grant) headers["X-Xeon-Grant"] = grant;
    const r = await fetch("api/control", { method: "POST", cache: "no-store", headers, body: JSON.stringify({ action }) });
    const data = await r.json().catch(() => ({}));
    return { ok: r.ok && data.ok, locked: r.status === 401 && data.locked, message: data.message || `HTTP ${r.status}` };
  }

  /* ---------- password dialog (shared by System, Terminal and the power menu) ---------- */
  let unlocking = null;  // { verify, resolve } while the dialog is open
  /** Ask for rom's password. verify(password) -> Promise<{ok, message}> does the real check
      (the xeon); the dialog stays open on a wrong one. Resolves true once verified, false if
      cancelled. The password is never stored: the field is cleared as soon as it's sent. */
  XB.askPassword = ({ title = "Enter your password", text = "", user = "", verify }) => new Promise((resolve) => {
    if (unlocking) unlocking.resolve(false);
    unlocking = { verify, resolve };
    $("unlock-title").textContent = title;
    $("unlock-text").textContent = text;
    $("unlock-user").value = user || "xeon";  // lets password managers file it under one name
    $("unlock-pw").value = "";
    $("unlock-err").textContent = "";
    $("unlock-ok").disabled = false;
    if (!$("unlock").open) $("unlock").showModal();
    $("unlock-pw").focus();
  });
  async function submitPassword(e) {
    e.preventDefault();  // never a real form submission (the CSP forbids those anyway)
    const u = unlocking, pw = $("unlock-pw").value;
    if (!u || !pw) return;
    $("unlock-pw").value = "";
    $("unlock-ok").disabled = true;
    $("unlock-err").textContent = "Checking…";
    let r;
    try { r = await u.verify(pw); } catch (err) { r = { ok: false, message: err.message }; }
    if (unlocking !== u) return;  // cancelled meanwhile
    $("unlock-ok").disabled = false;
    if (r && r.ok) {
      unlocking = null;
      $("unlock").close();
      u.resolve(true);
      return;
    }
    $("unlock-err").textContent = (r && r.message) || "Wrong password.";
    $("unlock-pw").focus();
  }
  function cancelUnlock() {
    const u = unlocking;
    unlocking = null;
    if (u) u.resolve(false);
  }
  function toast(msg, err) {
    const t = $("toast");
    t.textContent = msg;
    t.className = "toast" + (err ? " err" : "");
    t.style.display = "block";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { t.style.display = "none"; }, 6000);
  }

  /* ---------- tabs ---------- */
  // The Terminal tab exists only when the dashboard knows the xeon's terminal (--term-url).
  // System is always there (BMC health); its software sections need --admin-url.
  function syncServiceTabs(s) {
    const avail = XB.term.available(s);
    if ($("tab-btn-terminal").hidden === avail) $("tab-btn-terminal").hidden = !avail;
    if (!avail && prefs.tab === "terminal") setTab("board");
  }
  function setTab(tab, fromHash) {
    const alias = TAB_ALIASES[tab];
    if (alias) [tab] = alias;
    if (!TABS.includes(tab)) return;
    if (!fromHash) history.replaceState(null, "", "#" + tab);
    if (tab !== prefs.tab) setPrefs({ tab });
    if (alias) XB.system.show(alias[1]);
  }
  function applyHash() {
    const h = decodeURIComponent(location.hash.slice(1));
    if (TABS.includes(h) || TAB_ALIASES[h]) { setTab(h, true); return; }
    if (h && XB.board.meta(h)) {  // e.g. #cpu2, #slot-6
      setTab("board", true);
      if (XB.board.selected !== h) XB.board.select(h);
    }
  }

  /* ---------- render + polling ---------- */
  function withDemoHost(s) {
    return s.mode === "demo" && !s.host ? { ...s, host: XB.demoHost(Date.now() / 1000, 0.45, demoT0) } : s;
  }
  function render(raw) {
    last = raw;
    if (pointerDown) { renderWaiting = true; return; }
    const s = withDemoHost(raw);
    const focusKey = document.activeElement && document.activeElement.getAttribute
      ? document.activeElement.getAttribute("data-fkey") : null;
    // Each panel renders on its own: one bad field can't blank the page.
    // Only the visible tab renders (charts need a laid-out width anyway).
    const byTab = {
      board: [() => XB.board.update(s), () => XB.renderDetail(s)],
      performance: [() => XB.renderPerformance(s)],
      processes: [() => XB.renderProcesses(s)],
      terminal: [() => XB.term.update(s)],
      system: [() => XB.system.update(s), ...(XB.system.view() === "health" ? [() => renderEvents(s), () => renderSensors(s)] : [])],
    };
    const panels = [() => renderHeader(s), () => syncServiceTabs(s), () => XB.system.sync(s),
      () => { if (!$("power-menu").hidden) renderPowerMenu(s); },
      ...byTab[prefs.tab]];
    panels.forEach(fn => { try { fn(); } catch (e) { console.error("render:", e); } });
    if (focusKey) {
      const n = document.querySelector(`[data-fkey="${CSS.escape(focusKey)}"]`);
      if (n && n !== document.activeElement) n.focus({ preventScroll: true });
    }
  }
  async function poll() {
    if (demoTick) { render(demoTick()); return schedule(); }
    try {
      const r = await fetch("api/state", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      helperSeen = true;
      render(data);
    } catch (e) {
      if (!helperSeen) { demoTick = XB.makeBrowserDemo(); render(demoTick()); return schedule(); }
      $("bmc-dot").className = "dot bad";
      $("bmc-text").textContent = "Dashboard helper stopped";
      $("bmc-fw").textContent = "";
      $("main").classList.add("stale");
    }
    schedule();
  }
  function schedule(delay) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, delay != null ? delay : prefs.refresh * 1000);
  }

  /* ---------- wiring ---------- */
  XB.setPrefs = setPrefs;
  XB.toast = toast;
  XB.setTab = setTab;
  XB.isDemo = () => !!demoTick;
  XB.rerender = () => { if (last) render(last); };

  function init() {
    XB.board.init($("board"), () => { if (last) XB.renderDetail(withDemoHost(last)); });
    $("detail-reset").addEventListener("click", () => XB.board.select(XB.board.selected));
    // On a phone the details sit under the board: bring them into view after a tap.
    $("board").addEventListener("click", (e) => {
      if (e.target.closest(".part") && matchMedia("(max-width: 700px)").matches) {
        document.querySelector(".detail").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
    $("settings-btn").addEventListener("click", () => { renderLinks(); $("settings").showModal(); });
    $("power-btn").addEventListener("click", () => ($("power-menu").hidden ? openPowerMenu() : closePowerMenu()));
    document.addEventListener("click", (e) => { if (!e.target.closest(".power-wrap")) closePowerMenu(); });
    document.addEventListener("pointerdown", () => { pointerDown = true; }, true);
    const release = () => {
      pointerDown = false;
      if (renderWaiting) { renderWaiting = false; setTimeout(() => { if (last) render(last); }, 0); }  // after the click lands
    };
    document.addEventListener("pointerup", release, true);
    document.addEventListener("pointercancel", release, true);
    window.addEventListener("blur", release);  // released outside the window: don't stay frozen
    $("power-menu").parentElement.addEventListener("focusout", (e) => {
      if (!e.relatedTarget || !e.target.closest(".power-wrap") || e.relatedTarget.closest(".power-wrap")) return;
      closePowerMenu();  // focus moved somewhere else on the page (e.g. Tab)
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("power-menu").hidden) { e.preventDefault(); closePowerMenu(true); return; }
      if (!$("power-menu").hidden && $("power-menu").contains(document.activeElement) && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        const items = [...$("power-items").querySelectorAll("button:not(:disabled)")];
        const i = items.indexOf(document.activeElement), d = e.key === "ArrowDown" ? 1 : -1;
        if (items.length) { e.preventDefault(); items[(i + d + items.length) % items.length].focus(); }
      }
    });
    $("chip-health").addEventListener("click", () => setTab("health"));  // System, Health
    $("chip-host").addEventListener("click", () => setTab("performance"));
    const tabBtns = TABS.map(t => $("tab-btn-" + t));
    tabBtns.forEach((b) => {
      b.addEventListener("click", () => setTab(b.dataset.tab));
      b.addEventListener("keydown", (e) => {  // arrow keys move between (visible) tabs
        const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (!d) return;
        const shown = tabBtns.filter(t => !t.hidden), at = shown.indexOf(b);
        const next = shown[(at + d + shown.length) % shown.length];
        next.focus();
        setTab(next.dataset.tab);
      });
    });
    window.addEventListener("hashchange", applyHash);
    document.querySelectorAll("dialog [data-close]").forEach(b => b.addEventListener("click", () => b.closest("dialog").close()));
    document.querySelectorAll(".seg[data-pref] button").forEach(b => b.addEventListener("click", () => {
      const key = b.parentElement.dataset.pref;
      setPrefs({ [key]: key === "refresh" ? +b.dataset.value : b.dataset.value });
    }));
    document.querySelectorAll("[data-filter]").forEach(b => b.addEventListener("click", () => setPrefs({ eventFilter: b.dataset.filter })));
    document.querySelectorAll("[data-range]").forEach(b => b.addEventListener("click", () => { setPrefs({ range: b.dataset.range }); XB.perfRangeChanged(); }));
    $("proc-search").addEventListener("input", () => { if (last) XB.renderProcesses(withDemoHost(last)); });
    $("proc-group").addEventListener("change", (e) => setPrefs({ procGroup: e.target.checked }));
    $("confirm-input").addEventListener("input", (e) => { $("confirm-ok").disabled = e.target.value.trim().toLowerCase() !== "xeon"; });
    $("confirm-cancel").addEventListener("click", () => { cancelPending(); $("confirm").close(); });
    $("confirm").addEventListener("close", cancelPending);  // Escape, or closed any other way
    $("confirm-ok").addEventListener("click", runPending);
    $("unlock-form").addEventListener("submit", submitPassword);
    $("unlock-cancel").addEventListener("click", () => { cancelUnlock(); $("unlock").close(); });
    $("unlock").addEventListener("close", () => { $("unlock-pw").value = ""; cancelUnlock(); });
    matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (prefs.theme === "system") applyPrefs(); });
    window.addEventListener("resize", () => { if (last) render(last); });
    setInterval(() => setText($("clock"), new Date().toLocaleTimeString([], { hour12: false })), 250);
    const query = new URLSearchParams(location.search);
    if (query.has("demo")) demoTick = XB.makeBrowserDemo();
    if (XB.RANGES[query.get("range")]) prefs = { ...prefs, range: query.get("range") };  // e.g. ?range=24h#performance
    applyHash();
    applyPrefs();
  }
  init();
})(window.XB);
