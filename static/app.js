/* Page logic: polling, rendering, detail panel, settings, machine controls. */
"use strict";
(function (XB) {
  const { $, el } = XB;
  const PREFS_KEY = "xeon-bmc-prefs";
  const DEFAULT_PREFS = Object.freeze({ theme: "system", units: "C", refresh: 1, eventFilter: "all", tab: "board", range: "10m" });
  const TABS = ["board", "performance", "health", "control"];
  const DAY = 86400;
  const RANGES = Object.freeze({ "10m": 600, "1h": 3600, "24h": DAY });
  const LONG_REFRESH_MS = 60000;  // the per-minute history only changes once a minute

  let prefs = loadPrefs();
  let last = null, demoTick = null, helperSeen = false, pollTimer = null;
  let demoT0 = Date.now() / 1000;
  let longHist = null, longFetchedAt = 0, longFetching = false;  // /api/history cache
  let pending = null;  // action waiting for confirmation

  /* ---------- preferences (immutable updates) ---------- */
  function loadPrefs() {
    try {
      const p = JSON.parse(localStorage.getItem(PREFS_KEY) || "{}");
      const merged = { ...DEFAULT_PREFS, ...p };
      const fixed = RANGES[merged.range] ? merged : { ...merged, range: "10m" };
      return TABS.includes(fixed.tab) ? fixed : { ...fixed, tab: "board" };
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
    schedule(0);
    if (last) render(last);
  }

  /* ---------- header ---------- */
  function renderHeader(s) {
    const sys = s.system || {}, bmc = s.bmc || {};
    $("subtitle").textContent = [sys.manufacturer, sys.model].filter(Boolean).join(" ") || "Supermicro BMC";
    const power = sys.power || "Unknown";
    $("power-dot").className = "dot " + (power === "On" ? "live" : power === "Off" ? "idle" : "");
    $("power-text").textContent = power === "On" ? "Running" : power === "Off" ? "Powered off" : "Power unknown";
    const hk = XB.healthKind(sys.health);
    $("chip-health").replaceChildren(XB.pillIcon(hk), el("span", {}, sys.health ? `Health ${sys.health}` : "Health unknown"));
    const live = !!bmc.reachable;
    $("bmc-dot").className = "dot " + (live ? "live" : "bad");
    const mode = s.mode === "browser-demo" ? "demo (browser)" : s.mode === "demo" ? "demo" : null;
    $("bmc-text").textContent = mode ? `BMC ${mode}` : `BMC ${live ? "live" : "offline"}${bmc.firmware ? " · fw " + bmc.firmware : ""}`;
    $("host-dot").className = "dot " + (s.host ? "live" : "bad");
    $("host-text").textContent = s.host ? `Host up ${XB.duration(s.host.uptime_s)}` : "Host agent offline";
    const banner = $("banner");
    banner.style.display = !live && bmc.error ? "block" : "none";
    banner.textContent = !live && bmc.error ? "Can't reach the BMC: " + bmc.error : "";
    $("main").classList.toggle("stale", !live);
    $("board-aside").textContent = `${power === "On" ? "running" : power.toLowerCase()} · updated ${new Date((s.ts || 0) * 1000).toLocaleTimeString([], { hour12: false })}`;
  }

  /* ---------- CPU temperature limits ---------- */
  // The CPU's own "high" mark (coretemp, 88 °C on the 6252) comes from host_info.json;
  // the BMC's warning threshold (93 °C) is later. Warn at whichever comes first.
  function cpuHigh(s, n) {
    const own = ((s.cpus || [])[n - 1] || {}).temp_high_c, bmc = (tempsBy(s)[`CPU${n} Temp`] || {}).warn;
    const marks = [own, bmc].filter(v => typeof v === "number");
    return marks.length ? Math.min(...marks) : null;
  }

  /* ---------- detail panel ---------- */
  const tempsBy = (s) => Object.fromEntries((s.temps || []).map(t => [t.name, t]));
  const fansBy = (s) => Object.fromEntries((s.fans || []).map(f => [f.name, f]));
  function socketOf(s, i) {
    const socks = s.host && s.host.cpu ? [...s.host.cpu.sockets].sort((a, b) => a.id - b.id) : [];
    return socks[i];
  }
  function nodeFor(s, i, kind) {
    const nodes = ((s.host || {}).memory || {}).nodes || [];
    return nodes.filter(n => n.kind === kind).sort((a, b) => a.id - b.id)[i];
  }
  function kv(rows) {
    const dl = el("dl", { class: "kv" });
    rows.filter(r => r && r[1] != null && r[1] !== "").forEach(([k, v]) => dl.append(el("dt", {}, k), el("dd", {}, String(v))));
    return dl;
  }
  function bigRead(value, small) {
    const d = el("div", { class: "big-read" }, value);
    if (small) d.appendChild(el("small", {}, small));
    return d;
  }
  function meter(pct, cls) {
    const m = el("div", { class: "meter" + (cls ? " " + cls : "") }), f = el("div");
    f.style.width = Math.max(0, Math.min(100, pct || 0)).toFixed(1) + "%";
    m.appendChild(f);
    return m;
  }
  function nodeLine(n) {
    return n ? `${XB.bytes(n.used_bytes)} / ${XB.bytes(n.total_bytes)} (node ${n.id})` : null;
  }

  function renderDetail(s) {
    const id = XB.board.selected, body = $("detail-body"), meta = id && XB.board.meta(id);
    $("detail-reset").classList.toggle("hidden", !id);
    const T = tempsBy(s), F = fansBy(s), h = s.history || {};
    const out = [];
    const head = (title, kind) => out.push(el("div", { class: "kind" }, kind), el("h3", {}, title));
    if (!meta) {
      const sys = s.system || {}, host = s.host;
      head(sys.hostname || "xeon", "System overview");
      out.push(bigRead(sys.power === "On" ? "Running" : sys.power === "Off" ? "Off" : "—",
        host ? `up ${XB.duration(host.uptime_s)}` : null));
      out.push(kv([["Board", [sys.manufacturer, sys.model].filter(Boolean).join(" ")], ["BIOS", sys.bios],
        ["BMC firmware", (s.bmc || {}).firmware], ["OS", host && host.os], ["Kernel", host && host.kernel],
        ["Load avg", host && host.load ? host.load.join(" · ") : null],
        ["CPUs", (s.cpus || []).length ? `${s.cpus.length}× ${s.cpus[0].model} · ${(s.cpus[0].threads || 0) * s.cpus.length} threads` : null],
        ["Memory", s.memory && s.memory.slots ? memSummary(s.memory.slots) : null],
        ["Data source", s.mode === "live" ? "IPMI over LAN, read-only account" : "simulated"]]));
      out.push(el("p", { class: "hint" }, "Click any component on the board for details. The ring on each CPU shows its load."));
    } else if (meta.kind === "cpu") {
      const n = id.slice(-1), i = +n - 1, t = T[`CPU${n} Temp`], sock = socketOf(s, i), cpu = (s.cpus || [])[i] || {};
      const fanName = XB.board.CONFIG.cpuFans[id], fan = F[fanName], vrm = T[`VRMCpu${n} Temp`];
      head(`CPU${n}`, `Processor · socket P${n}`);
      const high = cpuHigh(s, +n);
      out.push(bigRead(t ? XB.temp(t.c) : "—", [high && `high ${XB.temp(high)}`, t && t.warn && t.warn !== high && `BMC warn ${XB.temp(t.warn)}`,
        t && t.crit && `max ${XB.temp(t.crit)}`].filter(Boolean).join(" · ") || null));
      if (sock) out.push(el("div", { class: "sub-h" }, "Load", el("span", { class: "v" }, XB.pct(sock.pct))), meter(sock.pct));
      out.push(kv([["Model", cpu.model], ["Cores / threads", cpu.cores ? `${cpu.cores} / ${cpu.threads}` : null],
        ["Clock now", sock && sock.mhz_avg ? `${(sock.mhz_avg / 1000).toFixed(2)} GHz avg` : null],
        ["Max turbo", cpu.max_mhz ? `${(cpu.max_mhz / 1000).toFixed(1)} GHz` : null],
        ["Cooler", fan ? `${fanName} · ${Math.round(fan.rpm)} RPM` : `${fanName} · no reading`],
        ["VRM", vrm ? XB.temp(vrm.c) : null],
        ["DRAM (local)", nodeLine(nodeFor(s, i, "dram"))], ["Optane (local)", nodeLine(nodeFor(s, i, "pmem"))]]));
      out.push(XB.sparkline(h[`cpu${n}`] || [], `--series-${n}`, { floor: 25, ceil: 70 }));
      out.push(el("p", { class: "hint" }, "Spikes of a few degrees at idle are normal: the sensor reports the hottest core and turbo bursts are short."));
    } else if (meta.kind === "dimm") {
      const m = ((s.memory || {}).slots || []).find(x => `dimm-${x.cpu}-${x.slot}` === id) || {};
      const kind = { dram: "DDR4 RDIMM", pmem: "Optane PMem (DCPMM)", empty: "Empty slot", fault: "Missing or faulted" }[m.kind] || "Slot";
      const i = meta.refs.cpu === "P1" ? 0 : 1;
      head(meta.title, kind);
      out.push(bigRead(m.temp != null ? XB.temp(m.temp) : (m.gib ? `${m.gib} GB` : "—"), m.temp != null && m.gib ? `${m.gib} GB` : null));
      out.push(kv([["Channel", `${meta.refs.slot[0]} (${"ABC".includes(meta.refs.slot[0]) ? "iMC0" : "iMC1"})`],
        ["Capacity", m.gib ? `${m.gib} GB` : null], ["Speed", m.speed ? `${m.speed} MT/s` : null],
        ["Pool use", m.kind === "pmem" ? nodeLine(nodeFor(s, i, "pmem")) : m.kind === "dram" ? nodeLine(nodeFor(s, i, "dram")) : null]]));
      if (m.kind === "fault") out.push(el("p", { class: "hint" }, "Configured in host_info.json but its temperature sensor reads nothing while the host is on. Check the module and the BMC event log."));
      if (m.kind === "pmem") out.push(el("p", { class: "hint" }, "App Direct goal. Shows up as extra RAM on a CPU-less NUMA node once onlined with daxctl."));
    } else if (meta.kind === "fan") {
      const name = meta.refs.name, f = F[name];
      const evs = (s.events || []).filter(e => (e.message || "").includes(name)).length;
      head(name, name === "FAN1" || name === "FAN5" ? "Fan header · CPU cooler" : "Fan header");
      out.push(bigRead(f ? `${Math.round(f.rpm)}` : "—", f ? "RPM" : "no tachometer"));
      out.push(kv([["Health", f && f.health], ["Cools", Object.entries(XB.board.CONFIG.cpuFans).filter(([, v]) => v === name).map(([k]) => k.toUpperCase()).join(", ") || null],
        ["Recent events", evs ? `${evs} in the event log` : "none"]]));
      out.push(el("p", { class: "hint" }, f ? "Noctuas idle near 300 RPM. A brief 0 RPM reading makes the BMC run every fan at full speed for a few seconds."
        : "Nothing reports speed here. Case fans on a hub have no tachometer, but the board still drives them."));
    } else if (["vrm", "sensor", "pch"].includes(meta.kind)) {
      const sensor = meta.kind === "pch" ? "PCH Temp" : meta.refs.sensor, t = T[sensor];
      head(meta.title, meta.kind === "vrm" ? "Voltage regulator" : meta.kind === "pch" ? "Chipset" : "Board sensor");
      out.push(bigRead(t ? XB.temp(t.c) : "—", t && t.warn ? `warn ${XB.temp(t.warn)}` : null));
      out.push(kv([["Sensor", sensor], ["Warning", t && XB.temp(t.warn)], ["Critical", t && XB.temp(t.crit)], ["Health", t && t.health]]));
    } else if (meta.kind === "bmc") {
      const b = s.bmc || {}, c = s.controls || {};
      head("BMC", "ASPEED AST2500");
      out.push(bigRead(b.reachable ? "Online" : "Offline", b.firmware ? `fw ${b.firmware}` : null));
      out.push(kv([["Address", b.host], ["Link", "LAN1 (shared) → Jetson Ethernet"], ["Data", "IPMI over LAN, User privilege"],
        ["Machine controls", c.enabled ? "enabled (confirm each)" : "off"], ["Last error", b.error]]));
      out.push(el("p", { class: "hint" }, "The BMC also draws the VGA output, so its remote console (iKVM) shows BIOS, boot and the console desktop."));
    } else if (meta.kind === "nvme") {
      const disks = s.host ? s.host.disks || [] : [];
      head("NVMe drives", "U.2 / onboard NVMe");
      out.push(kv(disks.length ? disks.map(d => [d.name, `${d.model || "?"} · R ${XB.rate(d.read_bps)} · W ${XB.rate(d.write_bps)} · ${XB.pct(d.busy_pct)} busy`])
        : [["Drives", XB.board.CONFIG.nvme], ["Live I/O", "needs the host agent"]]));
    } else {
      const notes = { lan1: "Shared with the BMC. Cabled only to the Jetson (192.168.137.0/24). Never connect it to the apartment network.",
        lan2: "The OS network (apartment wall jack).", vga: "Generated by the BMC chip; blank until the BMC has booted.",
        usb: "Rear USB ports.", m2: "M.2 slot. Planned: Optane M10 16 GB as a ZFS SLOG.", pcie: "PCIe 3.0 slot." };
      head(meta.title, meta.kind.toUpperCase());
      out.push(kv([["Status", meta.summary]]));
      out.push(el("p", { class: "hint" }, notes[meta.kind] || notes[id] || ""));
    }
    body.replaceChildren(...out);
  }
  function memSummary(slots) {
    const sum = (k) => slots.filter(x => x.kind === k).reduce((a, b) => a + (b.gib || 0), 0);
    const pm = sum("pmem");
    return `${sum("dram")} GB DRAM${pm ? ` + ${pm} GB Optane` : ""}`;
  }

  /* ---------- charts ---------- */
  // 10 min comes with every /api/state poll (one point per BMC poll). Longer ranges
  // use /api/history, per-minute averages kept by the dashboard for a day.
  function chartData(s) {
    const win = RANGES[prefs.range], h = s.history || {};
    // Right after a restart the per-minute history barely reaches further back than the
    // 10 min one; only switch once it covers more.
    const KEYS = ["cpu1", "cpu2", "load1", "load2"], ht = h.t || [];
    const lt = (longHist && longHist.t) || [], bucket = (longHist && longHist.bucket_s) || 60;
    const useLong = win > 600 && lt.length && lt[0] < (ht[0] ?? Infinity) - bucket;
    // "Now" is the newest server sample, not this device's clock (it may be off).
    const now = ht.length ? ht[ht.length - 1] : (s.ts || Date.now() / 1000);
    let src = useLong ? longHist : h;
    if (useLong && ht.length && ht[ht.length - 1] > lt[lt.length - 1] + bucket) {  // end on the live reading
      const i = ht.length - 1;
      src = { t: [...lt, ht[i]], ...Object.fromEntries(KEYS.map(k => [k, [...(longHist[k] || []), (h[k] || [])[i] ?? null]])) };
    }
    const from = (src.t || []).findIndex(v => now - v <= win);
    const cut = (k) => from < 0 ? [] : (src[k] || []).slice(from);
    return { t: cut("t"), ...Object.fromEntries(KEYS.map(k => [k, cut(k)])) };
  }
  async function refreshLongHistory(force) {
    if (longFetching || demoTick || RANGES[prefs.range] <= 600) return;
    if (!force && Date.now() - longFetchedAt < LONG_REFRESH_MS) return;
    longFetching = true;
    try {
      const r = await fetch("api/history", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      longHist = await r.json();
      longFetchedAt = Date.now();
      if (last && prefs.tab === "performance") renderCharts(last);
    } catch (e) {
      longFetchedAt = Date.now();  // retry next minute, keep showing the 10 min data
    } finally { longFetching = false; }
  }
  function renderCharts(s) {
    refreshLongHistory(false);
    const d = chartData(s), high = cpuHigh(s, 1), long = RANGES[prefs.range] > 600;
    const waiting = long && !longHist && !demoTick ? "Loading history…" : null;
    XB.lineChart("temp-chart", "temp-tt", "temp-wrap",
      [{ name: "CPU1", color: "--series-1", values: d.cpu1 }, { name: "CPU2", color: "--series-2", values: d.cpu2 }],
      { t: d.t, floor: 20, ceil: 100, step: 20, endLabels: true, fmt: (v) => XB.temp(v),
        tickFmt: (v) => XB.temp(v, false), refLines: high ? [{ v: high, label: `CPU high ${XB.temp(high)}` }] : [],
        empty: waiting || (long ? "No history yet: it starts when the dashboard starts" : "Collecting data…") });
    XB.lineChart("load-chart", "load-tt", "load-wrap",
      [{ name: "CPU1", color: "--series-1", values: d.load1 }, { name: "CPU2", color: "--series-2", values: d.load2 }],
      { t: d.t, floor: 0, ceil: 100, step: 25, endLabels: true, area: true, fmt: XB.pct, tickFmt: (v) => v + "%",
        empty: waiting || (s.host ? "Collecting data…" : "Host agent offline") });
  }

  /* ---------- utilization + processes ---------- */
  function rowBar(label, value, pct, cls) {
    const r = el("div", { class: "row-bar" });
    r.append(el("span", { class: "lbl", title: label }, label), meter(pct, cls), el("span", { class: "v" }, value));
    return r;
  }
  function renderUtil(s) {
    const body = $("util-body"), host = s.host;
    $("util-aside").textContent = host ? `${XB.pct(host.cpu.total_pct)} total` : "";
    if (!host) {
      body.replaceChildren(el("div", { class: "offline" }, `Host agent unreachable${s.host_error ? ` (${s.host_error})` : ""}. ` +
        "Check that the xeon is on and online in Tailscale, and that the agent is installed there " +
        "(sudo ./deploy/install-xeon-agent.sh). Everything from the BMC keeps working meanwhile."));
      return;
    }
    const left = el("div"), right = el("div");
    [...host.cpu.sockets].sort((a, b) => a.id - b.id).forEach((sock, i) => {
      left.appendChild(el("div", { class: "sub-h" }, `CPU${i + 1} threads`, el("span", { class: "v" }, XB.pct(sock.pct))));
      const grid = el("div", { class: "threads", style: "margin-bottom:12px" });
      sock.cpus.forEach(c => {
        const p = host.cpu.per_cpu_pct[c] || 0, cell = el("i", { title: `CPU ${c}: ${XB.pct(p)}` });
        cell.style.background = `color-mix(in srgb, var(--series-${i + 1}) ${Math.round(Math.min(100, p))}%, var(--seq-track))`;
        grid.appendChild(cell);
      });
      left.appendChild(grid);
    });
    const mem = host.memory || {};
    left.appendChild(el("div", { class: "sub-h" }, "Memory", el("span", { class: "v" }, `${XB.bytes(mem.used_bytes)} / ${XB.bytes(mem.total_bytes)}`)));
    (mem.nodes || []).forEach(n => left.appendChild(rowBar(`${n.kind === "pmem" ? "Optane" : "DRAM"} · node ${n.id}`,
      `${XB.bytes(n.used_bytes)} / ${XB.bytes(n.total_bytes)}`, 100 * n.used_bytes / Math.max(1, n.total_bytes), n.kind === "pmem" ? "pmem" : "")));
    if (mem.swap_total_bytes) left.appendChild(rowBar("Swap", XB.bytes(mem.swap_used_bytes), 100 * mem.swap_used_bytes / mem.swap_total_bytes));
    right.appendChild(el("div", { class: "sub-h" }, "Disks"));
    (host.disks || []).forEach(d => right.appendChild(rowBar(`${d.name}${d.model ? " · " + d.model : ""}`,
      `R ${XB.rate(d.read_bps)} · W ${XB.rate(d.write_bps)}`, d.busy_pct)));
    right.appendChild(el("div", { class: "sub-h", style: "margin-top:12px" }, "Filesystems"));
    (host.filesystems || []).forEach(f => right.appendChild(rowBar(f.mount, `${XB.bytes(f.used_bytes)} / ${XB.bytes(f.total_bytes)}`,
      100 * f.used_bytes / Math.max(1, f.total_bytes))));
    right.appendChild(el("div", { class: "sub-h", style: "margin-top:12px" }, "Network"));
    (host.net || []).forEach(n => right.appendChild(el("div", { class: "row-bar" }, el("span", { class: "lbl" }, n.iface),
      el("span", { class: "muted" }, n.up ? "up" : "down"), el("span", { class: "v" }, `↓ ${XB.rate(n.rx_bps)} ↑ ${XB.rate(n.tx_bps)}`))));
    const wrap = el("div", { class: "util-grid" });
    wrap.append(left, right);
    body.replaceChildren(wrap);
  }
  function renderProcs(s) {
    const body = $("procs-body"), host = s.host;
    if (!host) { body.replaceChildren(el("div", { class: "offline" }, "Needs the host agent.")); return; }
    const t = el("table"), thead = el("thead"), hr = el("tr"), tb = el("tbody");
    [["Process", ""], ["User", ""], ["CPU", "num"], ["RAM", "num"]].forEach(([h, c]) => hr.appendChild(el("th", { class: c || null }, h)));
    thead.appendChild(hr);
    (host.procs || []).slice(0, 12).forEach(p => {
      const tr = el("tr");
      tr.append(el("td", { class: "name", title: `PID ${p.pid} · ${p.threads} threads` }, p.name), el("td", { class: "muted" }, p.user),
        el("td", { class: "num" }, XB.pct(p.cpu_pct)), el("td", { class: "num" }, XB.bytes(p.mem_bytes)));
      tb.appendChild(tr);
    });
    t.append(thead, tb);
    body.replaceChildren(t);
  }

  /* ---------- events + sensors ---------- */
  function renderEvents(s) {
    const keep = { all: () => true, warn: (k) => k === "warning" || k === "critical", crit: (k) => k === "critical" }[prefs.eventFilter] || (() => true);
    const ul = $("events"), items = (s.events || []).filter(e => keep(XB.sevKind(e.severity)));
    ul.replaceChildren(...items.slice(0, 12).map(e => {
      const resolved = "resolved_after_s" in e, li = el("li", { class: resolved ? "resolved" : null });
      const msg = el("span", { class: "msg" }, e.message);
      if (resolved) msg.append(el("span", { class: "cleared" }, ` · back to normal${e.resolved_after_s != null ? " after " + shortDuration(e.resolved_after_s) : ""}` +
        (e.related ? ` (${e.related + 1} alarms)` : "")));
      li.append(el("span", { class: "when" }, XB.when(e.time)), XB.statusPill(XB.sevKind(e.severity), e.severity || "Info"), msg);
      return li;
    }));
    if (!items.length) ul.appendChild(el("li", { class: "muted" }, "No matching events"));
  }
  const shortDuration = (sec) => sec < 60 ? `${sec} s` : XB.duration(sec);
  // Still a problem: a warning or critical alarm the BMC hasn't cleared.
  const isOpenAlarm = (e) => !("resolved_after_s" in e) && !e.cleared && ["warning", "critical"].includes(XB.sevKind(e.severity));
  function renderSensors(s) {
    const rows = (s.temps || []).filter(t => !/^cpu\s*[12]/i.test(t.name || "")).map(t => {
      const tr = el("tr");
      tr.append(el("td", {}, t.name.replace(/ Temp$/, "")), el("td", { class: "num" }, XB.temp(t.c)), el("td", { class: "num muted" }, XB.temp(t.warn)));
      return tr;
    });
    (s.fans || []).forEach(f => {
      const tr = el("tr");
      tr.append(el("td", {}, f.name), el("td", { class: "num" }, `${Math.round(f.rpm)} rpm`), el("td", { class: "num muted" }, f.health || ""));
      rows.push(tr);
    });
    $("sensors").replaceChildren(...rows);
    if (!rows.length) $("sensors").appendChild(el("tr")).appendChild(el("td", { class: "muted", colspan: 3 }, "No sensor readings"));
  }

  /* ---------- settings: controls + links ---------- */
  function renderControls(s) {
    const c = s.controls || {}, power = (s.system || {}).power, box = $("controls");
    const buttons = Object.entries(c.actions || {}).map(([action, label]) => {
      const destructive = (c.destructive || []).includes(action);
      const b = el("button", { type: "button", class: "ctl" + (destructive ? " danger" : "") }, label);
      b.disabled = !c.enabled || (action === "power_on" && power === "On") || (destructive && power === "Off");
      b.addEventListener("click", () => askConfirm(action, label, destructive));
      return b;
    });
    box.replaceChildren(...buttons);
    $("controls-note").textContent = c.enabled
      ? (c.demo ? "Demo mode: nothing is sent to a real machine." : "Every action asks for confirmation and runs with the BMC account at Operator level. " +
        "Fan mode needs Administrator, so it isn't here: change it on the BMC web page (Configuration, Fan Mode).")
      : "Off. Start the dashboard with --enable-controls and give the BMC account Operator privilege to use these.";
  }
  function renderLinks() {
    const host = location.hostname, onTailnet = host.endsWith(".ts.net");
    const suffix = onTailnet ? host.split(".").slice(1).join(".") : "<tailnet>.ts.net";
    const items = [
      ["T3 Code on the xeon", `https://xeon.${suffix}/`],
      ["T3 Code on the Jetson", `https://rom-jetson.${suffix}/`],
      ["Cockpit (Linux admin on the xeon)", `https://xeon.${suffix}:9090/`],
      ["BMC web + remote console (needs the Jetson subnet route)", "https://192.168.137.50/"],
    ];
    const lis = items.map(([label, url]) => {
      const li = el("li");
      li.appendChild(onTailnet || url.startsWith("https://192") ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, label)
        : el("span", { class: "muted" }, `${label} (${url})`));
      return li;
    });
    const rd = el("li", {}, "Remote desktop: Windows Remote Desktop app → ");
    rd.appendChild(el("code", {}, "xeon"));
    $("links").replaceChildren(...lis, rd);
  }
  function askConfirm(action, label, destructive) {
    pending = { action, label };
    $("confirm-title").textContent = label;
    $("confirm-text").textContent = destructive
      ? "This interrupts whatever is running on the xeon. Unsaved work may be lost."
      : "Send this command to the BMC?";
    $("confirm-type-wrap").classList.toggle("hidden", !destructive);
    $("confirm-input").value = "";
    $("confirm-ok").disabled = destructive;
    $("confirm-ok").className = "btn " + (destructive ? "danger" : "primary");
    $("confirm").showModal();
  }
  async function runPending() {
    const p = pending;
    pending = null;
    $("confirm").close();
    if (!p) return;
    if (last && last.controls && last.controls.demo) { toast(`Demo: would run "${p.label}"`); return; }
    try {
      const r = await fetch("api/control", { method: "POST", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Xeon-BMC": "1" }, body: JSON.stringify({ action: p.action }) });
      const data = await r.json().catch(() => ({}));
      toast(data.message || `HTTP ${r.status}`, !(r.ok && data.ok));
    } catch (e) { toast("Request failed: " + e.message, true); }
  }
  function toast(msg, err) {
    const t = $("toast");
    t.textContent = msg;
    t.className = "toast" + (err ? " err" : "");
    t.style.display = "block";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { t.style.display = "none"; }, 6000);
  }

  /* ---------- vitals strip (board tab) ---------- */
  function vital(label, value, sub, onClick, dot) {
    const b = el("button", { type: "button", class: "vital" });
    const l = el("div", { class: "lbl" });
    if (dot) { const i = el("i"); i.style.background = dot; l.appendChild(i); }
    l.appendChild(document.createTextNode(label));
    b.append(l, el("div", { class: "v" }, value), el("div", { class: "s" }, sub || "\u00a0"));
    b.addEventListener("click", onClick);
    return b;
  }
  function renderVitals(s) {
    const T = tempsBy(s), F = fansBy(s), host = s.host, mem = host && host.memory;
    const pickPart = (id) => () => {
      if (id == null) { if (XB.board.selected) XB.board.select(XB.board.selected); return; }  // back to overview
      if (XB.board.selected !== id) XB.board.select(id);
    };
    const tiles = [1, 2].map(n => {
      const t = T[`CPU${n} Temp`], sock = socketOf(s, n - 1), high = cpuHigh(s, n), h = t ? XB.heat(t.c, high) : null;
      return vital(`CPU${n}`, t ? XB.temp(t.c) : "—", sock ? `${XB.pct(sock.pct)} load` : (high ? `high ${XB.temp(high)}` : "no reading"),
        pickPart(`cpu${n}`), h == null ? null : `var(--heat-${h})`);
    });
    tiles.push(vital("CPU load", host ? XB.pct(host.cpu.total_pct) : "—",
      host && host.load ? `load avg ${host.load[0]}` : "host agent offline", () => setTab("performance")));
    tiles.push(vital("Memory", mem ? XB.bytes(mem.used_bytes) : "—",
      mem ? `of ${XB.bytes(mem.total_bytes)}` : (s.memory && s.memory.slots ? memSummary(s.memory.slots) : ""), () => setTab("performance")));
    const fanVals = Object.values(XB.board.CONFIG.cpuFans).map(n => F[n] ? Math.round(F[n].rpm) : "—");
    tiles.push(vital("CPU fans", fanVals.join(" / "), "RPM · " + Object.values(XB.board.CONFIG.cpuFans).join(" / "), pickPart("fan-FAN1")));
    tiles.push(vital("Uptime", host ? XB.duration(host.uptime_s) : "—", host ? host.os : "host agent offline", pickPart(null)));
    $("vitals").replaceChildren(...tiles);
  }
  function renderHealthBadge(s) {
    const now = Date.now() / 1000;
    const open = (s.events || []).filter(e => { const t = Date.parse(e.time) / 1000; return !isNaN(t) && now - t < DAY && isOpenAlarm(e); });
    const n = open.length, b = $("health-badge");
    b.classList.toggle("hidden", !n);
    b.classList.toggle("crit", open.some(e => XB.sevKind(e.severity) === "critical"));
    b.textContent = n ? String(n) : "";
    b.title = n ? `${n} uncleared warning/critical alarm${n > 1 ? "s" : ""} in the last 24 h` : "";
  }
  function setTab(tab, fromHash) {
    if (!TABS.includes(tab)) return;
    if (!fromHash) history.replaceState(null, "", "#" + tab);
    if (tab !== prefs.tab) setPrefs({ tab });
  }
  function applyHash() {
    const h = decodeURIComponent(location.hash.slice(1));
    if (TABS.includes(h)) { setTab(h, true); return; }
    if (h && XB.board.meta(h)) {  // e.g. #cpu2, #dimm-P1-A2
      setTab("board", true);
      if (XB.board.selected !== h) XB.board.select(h);
    }
  }

  /* ---------- render + polling ---------- */
  function render(s) {
    last = s;
    const focusKey = document.activeElement && document.activeElement.getAttribute
      ? document.activeElement.getAttribute("data-fkey") : null;
    if (s.mode === "demo" && !s.host) s = { ...s, host: XB.demoHost(Date.now() / 1000, 0.45, demoT0), host_error: null };
    // Each panel renders on its own: one bad field can't blank the page.
    // Only the visible tab renders (charts need a laid-out width anyway).
    const byTab = {
      board: [() => renderVitals(s), () => XB.board.update(s), () => renderDetail(s)],
      performance: [() => renderCharts(s), () => renderUtil(s), () => renderProcs(s)],
      health: [() => renderEvents(s), () => renderSensors(s)],
      control: [() => renderControls(s), () => renderLinks()],
    };
    const panels = [() => renderHeader(s), () => renderHealthBadge(s), ...byTab[prefs.tab]];
    panels.filter(Boolean).forEach(fn => { try { fn(); } catch (e) { console.error("render:", e); } });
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
      $("main").classList.add("stale");
    }
    schedule();
  }
  function schedule(delay) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, delay != null ? delay : prefs.refresh * 1000);
  }

  /* ---------- wiring ---------- */
  function init() {
    XB.board.init($("board"), () => { if (last) renderDetail(last.mode === "demo" && !last.host ? { ...last, host: XB.demoHost(Date.now() / 1000, 0.45, demoT0) } : last); });
    $("detail-reset").addEventListener("click", () => XB.board.select(XB.board.selected));
    $("settings-btn").addEventListener("click", () => $("settings").showModal());
    const tabBtns = TABS.map(t => $("tab-btn-" + t));
    tabBtns.forEach((b, i) => {
      b.addEventListener("click", () => setTab(b.dataset.tab));
      b.addEventListener("keydown", (e) => {  // arrow keys move between tabs
        const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (!d) return;
        const next = tabBtns[(i + d + tabBtns.length) % tabBtns.length];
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
    document.querySelectorAll("[data-range]").forEach(b => b.addEventListener("click", () => { setPrefs({ range: b.dataset.range }); refreshLongHistory(true); }));
    $("confirm-input").addEventListener("input", (e) => { $("confirm-ok").disabled = e.target.value.trim().toLowerCase() !== "xeon"; });
    $("confirm-cancel").addEventListener("click", () => { pending = null; $("confirm").close(); });
    $("confirm-ok").addEventListener("click", runPending);
    matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (prefs.theme === "system") applyPrefs(); });
    window.addEventListener("resize", () => { if (last) render(last); });
    setInterval(() => { $("clock").textContent = new Date().toLocaleTimeString([], { hour12: false }); }, 250);
    const query = new URLSearchParams(location.search);
    if (query.has("demo")) demoTick = XB.makeBrowserDemo();
    if (RANGES[query.get("range")]) prefs = { ...prefs, range: query.get("range") };  // e.g. ?range=24h#performance
    applyHash();
    applyPrefs();
  }
  init();
})(window.XB);
