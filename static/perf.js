/* Performance (task-manager style: resource list + one big view) and Processes tabs. */
"use strict";
window.XB = window.XB || {};
(function (XB) {
  const { $, el } = XB;
  const DAY = 86400;
  const RANGES = Object.freeze({ "10m": 600, "1h": 3600, "24h": DAY });
  const LONG_REFRESH_MS = 60000;  // the per-minute history only changes once a minute
  const MAX_PROC_ROWS = 150;
  const NET_NAMES = { eno2np1: "Ethernet · LAN2", eno1np0: "Ethernet · LAN1", tailscale0: "Tailscale" };
  const NET_SPARK_MIN = 1024 * 1024;  // tile sparklines: idle chatter stays flat instead of filling the box
  const NET_HIDE = /^(lo|docker\d*|veth|br-|virbr)/;

  let longHist = null, longFetchedAt = 0, longFetching = false;  // /api/history cache
  let shownSel = null;  // the resource the list last scrolled to

  /* ---------- history for the selected range ---------- */
  // 10 min comes with every /api/state poll (one point per BMC poll). Longer ranges use
  // /api/history: per-minute averages the dashboard keeps for a day.
  function rangeData(s) {
    const win = RANGES[XB.prefs.range] || 600, h = s.history || {}, ht = h.t || [];
    const lt = (longHist && longHist.t) || [], bucket = (longHist && longHist.bucket_s) || 60;
    // Right after a restart the per-minute history barely reaches further back than the
    // 10 min one; only switch once it covers more.
    const useLong = win > 600 && lt.length && lt[0] < (ht[0] ?? Infinity) - bucket;
    let src = useLong ? longHist : h;
    if (useLong && ht.length && ht[ht.length - 1] > lt[lt.length - 1] + bucket) {  // end on the live reading
      const i = ht.length - 1, keys = Object.keys(longHist).filter(k => Array.isArray(longHist[k]) && k !== "t");
      src = { t: [...lt, ht[i]], ...Object.fromEntries(keys.map(k => [k, [...longHist[k], (h[k] || [])[i] ?? null]])) };
    }
    // "Now" is the newest server sample, not this device's clock (it may be off).
    const now = ht.length ? ht[ht.length - 1] : (s.ts || Date.now() / 1000);
    const from = (src.t || []).findIndex(v => now - v <= win);
    const t = from < 0 ? [] : src.t.slice(from);
    return { t, get: (k) => t.map((_, i) => (src[k] || [])[from + i] ?? null) };
  }
  async function refreshLongHistory(force) {
    if (longFetching || XB.isDemo() || (RANGES[XB.prefs.range] || 600) <= 600) return;
    if (!force && Date.now() - longFetchedAt < LONG_REFRESH_MS) return;
    longFetching = true;
    try {
      const r = await fetch("api/history", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      longHist = await r.json();
      longFetchedAt = Date.now();
      XB.rerender();
    } catch (e) {
      longFetchedAt = Date.now();  // retry next minute, keep showing the 10 min data
    } finally { longFetching = false; }
  }

  /* ---------- resources ---------- */
  const niceCeil = (v) => {
    if (!(v > 0)) return 1;
    const p = 10 ** Math.floor(Math.log10(v)), m = v / p;
    return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p;
  };
  // Byte axes: about four steps of 1, 2 or 5 x 10^n in the biggest binary unit that fits,
  // so ticks read 50 / 100 / 150 KiB instead of 48.8 / 97.7 KiB.
  const byteScale = (peak) => {
    const top = Math.max(1024, peak), unit = 1024 ** Math.floor(Math.log(top) / Math.log(1024));
    const step = niceCeil(top / unit / 4) * unit;
    return { ceil: Math.ceil(top / step) * step, step };
  };
  const byteTick = (v) => XB.bytes(v).replace(".0 ", " ");
  const diskLabel = (d) => {
    const slot = XB.board.slotForDisk(d);
    return slot ? `${slot.name}` : (d.model || d.name);
  };
  function resources(s) {
    const host = s.host;
    if (!host) return [{ id: "cpu", name: "CPU", kind: "cpu" }];
    const list = [{ id: "cpu", name: "CPU", kind: "cpu" }, { id: "mem", name: "Memory", kind: "mem" }];
    (host.disks || []).forEach(d => list.push({ id: "disk." + d.name, name: "Disk", kind: "disk", dev: d }));
    (host.net || []).filter(n => !NET_HIDE.test(n.iface)).forEach(n => list.push({ id: "net." + n.iface, name: NET_NAMES[n.iface] || n.iface, kind: "net", dev: n }));
    return list;
  }
  function summary(r, s) {
    const host = s.host, h = s.history || {};
    const last = (k) => { const a = h[k] || []; return a.length ? a : []; };
    if (r.kind === "cpu") {
      const socks = host ? [...host.cpu.sockets].sort((a, b) => a.id - b.id) : [];
      const ghz = socks.length ? socks.reduce((a, x) => a + (x.mhz_avg || 0), 0) / socks.length / 1000 : null;
      return { value: host ? `${XB.pct(host.cpu.total_pct)}${ghz ? ` · ${ghz.toFixed(2)} GHz` : ""}` : "host agent offline",
        spark: last("cpu").length ? last("cpu") : last("load1"), color: "--series-1", ceil: 100 };
    }
    if (r.kind === "mem") {
      const m = host.memory;
      return { value: `${XB.bytes(m.used_bytes)} · ${XB.pct(100 * m.used_bytes / Math.max(1, m.total_bytes))}`,
        spark: last("mem_used"), color: "--series-2", ceil: m.total_bytes };
    }
    if (r.kind === "disk") {
      return { sub: diskLabel(r.dev), value: `${XB.pct(r.dev.busy_pct)} busy`, spark: last(`disk.${r.dev.name}.busy`), color: "--good", ceil: 100 };
    }
    const rx = last(`net.${r.dev.iface}.rx`), tx = last(`net.${r.dev.iface}.tx`);
    return { sub: r.dev.iface + (r.dev.iface === "eno1np0" ? " · BMC side" : ""), value: [`↓ ${XB.rate(r.dev.rx_bps)}`, `↑ ${XB.rate(r.dev.tx_bps)}`],
      spark: rx.map((v, i) => v == null && tx[i] == null ? null : (v || 0) + (tx[i] || 0)), color: "--warning", ceil: NET_SPARK_MIN };
  }

  function renderList(s, items, sel) {
    const box = $("perf-list");
    box.replaceChildren(...items.map(r => {
      const sm = summary(r, s), active = r.id === sel;
      const b = el("button", { type: "button", class: "perf-item" + (active ? " active" : ""), role: "option",
        "aria-selected": String(active), "data-fkey": "perf-" + r.id });
      const text = el("div", { class: "pi-text" }, el("div", { class: "pi-name" }, r.name),
        sm.sub ? el("div", { class: "pi-sub" }, sm.sub) : null,
        ...[].concat(sm.value).map(v => el("div", { class: "pi-val" }, v)));
      const spark = XB.sparkline(sm.spark || [], sm.color, { floor: 0, ceil: sm.ceil });
      spark.setAttribute("class", "spark pi-spark");
      b.append(spark, text);
      b.addEventListener("click", () => XB.setPrefs({ perfItem: r.id }));
      return b;
    }));
    // Phones show the list as a sideways strip: bring a newly selected (or restored) tile into view.
    if (sel !== shownSel) {
      shownSel = sel;
      const tile = box.querySelector(".perf-item.active");
      if (tile && box.scrollWidth > box.clientWidth) box.scrollLeft = Math.max(0, tile.offsetLeft - box.offsetLeft - 12);
    }
  }

  /* ---------- main view per resource ---------- */
  function stat(label, value, sub) {
    return el("div", { class: "stat" }, el("div", { class: "stat-l" }, label), el("div", { class: "stat-v" }, value ?? "—"),
      sub ? el("div", { class: "stat-s" }, sub) : null);
  }
  function chartBox(id, title, legend) {
    const wrap = el("div", { class: "chart-wrap", id: id + "-wrap" });
    wrap.append(XB.sv("svg", { class: "chart", id: id + "-chart", height: 210, role: "img", "aria-label": title }),
      el("div", { class: "tooltip", id: id + "-tt" }));
    const head = el("div", { class: "chart-head" }, el("span", {}, title));
    if (legend) head.appendChild(el("span", { class: "legend inline" }, ...legend.map(([name, color]) => {
      const k = el("i", { class: "key-line" }); k.style.borderColor = `var(${color})`;
      return el("span", {}, k, name, el("b", { class: "lv" }));  // latest value; shown on phones, where the end labels are off
    })));
    return el("div", { class: "chart-box" }, head, wrap);
  }
  function draw(id, d, series, opts) {
    const lines = series.map(([name, color, key]) => ({ name, color, values: d.get(key) }));
    XB.lineChart(id + "-chart", id + "-tt", id + "-wrap", lines, { t: d.t, endLabels: true, ...opts });
    // No room for values at the line ends (phones): show the latest ones in the legend instead.
    const values = $(id + "-wrap").parentElement.querySelectorAll(".lv");
    const inLegend = $(id + "-chart").dataset.endLabels === "off";
    lines.forEach((l, i) => {
      if (!values[i]) return;
      const v = [...l.values].reverse().find(x => x != null);
      values[i].hidden = !inLegend;
      values[i].textContent = v == null ? "" : opts.fmt(v);
    });
  }

  function viewCpu(s, d, body) {
    const host = s.host, T = XB.tempsBy(s), high = XB.cpuHigh(s, 1);
    const socks = host ? [...host.cpu.sockets].sort((a, b) => a.id - b.id) : [];
    const two = el("div", { class: "chart-pair" }, chartBox("pc-load", "Load per CPU", [["CPU1", "--series-1"], ["CPU2", "--series-2"]]),
      chartBox("pc-temp", "Temperature", [["CPU1", "--series-1"], ["CPU2", "--series-2"]]));
    const stats = el("div", { class: "stats" },
      stat("Utilization", host ? XB.pct(host.cpu.total_pct) : null),
      ...socks.map((x, i) => stat(`CPU${i + 1}`, `${XB.pct(x.pct)}`, [x.mhz_avg ? `${(x.mhz_avg / 1000).toFixed(2)} GHz` : null,
        T[`CPU${i + 1} Temp`] ? XB.temp(T[`CPU${i + 1} Temp`].c) : null].filter(Boolean).join(" · "))),
      stat("Processes", host && host.proc_totals ? host.proc_totals.processes.toLocaleString() : null,
        host && host.proc_totals ? `${host.proc_totals.threads.toLocaleString()} threads` : null),
      stat("Up time", host ? XB.duration(host.uptime_s) : null),
      stat("Load average", XB.hasLoad(host) ? host.load[0].toFixed(1) : null,
        XB.hasLoad(host) ? `5 min ${host.load[1].toFixed(1)} · 15 min ${host.load[2].toFixed(1)}` : null));
    const heat = el("div");
    if (host) socks.forEach((x, i) => {
      heat.appendChild(el("div", { class: "sub-h" }, `CPU${i + 1} · ${x.threads || x.cpus.length} threads`));
      const grid = el("div", { class: "threads" });
      x.cpus.forEach(c => {
        const p = host.cpu.per_cpu_pct[c] || 0, cell = el("i", { title: `CPU ${c}: ${XB.pct(p)}` });
        cell.style.background = `color-mix(in srgb, var(--series-${i + 1}) ${Math.round(Math.min(100, p))}%, var(--seq-track))`;
        grid.appendChild(cell);
      });
      heat.appendChild(grid);
    });
    body.replaceChildren(two, stats, heat);
    draw("pc-load", d, [["CPU1", "--series-1", "load1"], ["CPU2", "--series-2", "load2"]],
      { floor: 0, ceil: 100, step: 25, area: true, fmt: XB.pct, tickFmt: (v) => v + "%", empty: host ? "Collecting data…" : "Host agent offline" });
    draw("pc-temp", d, [["CPU1", "--series-1", "cpu1"], ["CPU2", "--series-2", "cpu2"]],
      { floor: 20, ceil: 100, step: 20, fmt: (v) => XB.temp(v), tickFmt: (v) => XB.temp(v, false),
        refLines: high ? [{ v: high, label: `CPU high ${XB.temp(high)}` }] : [] });
    return { title: "CPU", sub: socks.length ? `2 × ${(s.cpus[0] || {}).model || host.cpu.model || ""}` : "" };
  }

  function viewMem(s, d, body) {
    const m = s.host.memory, nodes = m.nodes || [];
    const box = chartBox("pm", "Memory in use", [["In use", "--series-2"]]);
    const stats = el("div", { class: "stats" },
      stat("In use", XB.bytes(m.used_bytes), XB.pct(100 * m.used_bytes / Math.max(1, m.total_bytes))),
      stat("Available", XB.bytes(m.available_bytes)), stat("Cached", XB.bytes(m.cached_bytes)),
      stat("Swap used", XB.bytes(m.swap_used_bytes), `of ${XB.bytes(m.swap_total_bytes)}`), stat("Total", XB.bytes(m.total_bytes)));
    const pools = el("div", { class: "pools" }, el("div", { class: "sub-h" }, "Per NUMA node"),
      ...nodes.map(n => XB.rowBar(`${n.kind === "pmem" ? "Optane" : "DRAM"} · node ${n.id}${n.cpus && n.cpus.length ? "" : " (no CPUs)"}`,
        `${XB.bytes(n.used_bytes)} / ${XB.bytes(n.total_bytes)}`, 100 * n.used_bytes / Math.max(1, n.total_bytes), n.kind === "pmem" ? "pmem" : "")));
    if (!nodes.some(n => n.kind === "pmem")) pools.appendChild(el("p", { class: "hint" }, "The 512 GB of Optane PMem isn't online as memory yet (homelab Phase 1)."));
    body.replaceChildren(box, stats, pools);
    draw("pm", d, [["In use", "--series-2", "mem_used"]], { floor: 0, ...byteScale(m.total_bytes),
      area: true, fmt: XB.bytes, tickFmt: byteTick });
    return { title: "Memory", sub: `${XB.bytes(m.total_bytes)} usable` };
  }

  function viewDisk(s, d, body, dev) {
    const slot = XB.board.slotForDisk(dev), fs = (s.host.filesystems || []).filter(f => (f.device || "").startsWith("/dev/" + dev.name));
    const peak = Math.max(1, ...d.get(`disk.${dev.name}.r`).concat(d.get(`disk.${dev.name}.w`)).filter(v => v != null));
    const pair = el("div", { class: "chart-pair" }, chartBox("pd-busy", "Active time", [["Busy", "--good"]]), chartBox("pd-rate", "Transfer rate", [["Read", "--series-1"], ["Write", "--series-2"]]));
    const stats = el("div", { class: "stats" },
      stat("Active time", XB.pct(dev.busy_pct)), stat("Read", XB.rate(dev.read_bps)), stat("Write", XB.rate(dev.write_bps)),
      ...fs.map(f => stat(`Mounted at ${f.mount}`, `${XB.bytes(f.used_bytes)} used`, `of ${XB.bytes(f.total_bytes)}`)),
      stat("Where", slot ? `SLOT${slot.slot}` : "—", slot ? `PCIe ${slot.width} · wired to ${slot.cpu}` : null));
    body.replaceChildren(pair, stats, fs.length ? el("span") : el("p", { class: "hint" }, "No mounted filesystem on this drive."));
    draw("pd-busy", d, [["Busy", "--good", `disk.${dev.name}.busy`]], { floor: 0, ceil: 100, step: 25, area: true, fmt: XB.pct, tickFmt: (v) => v + "%" });
    draw("pd-rate", d, [["Read", "--series-1", `disk.${dev.name}.r`], ["Write", "--series-2", `disk.${dev.name}.w`]],
      { floor: 0, ...byteScale(peak), fmt: XB.rate, tickFmt: byteTick });
    return { title: `Disk · ${dev.name}`, sub: [slot && slot.name, dev.model].filter(Boolean).join(" · ") };
  }

  function viewNet(s, d, body, dev) {
    const k = `net.${dev.iface}`;
    const peak = Math.max(1, ...d.get(k + ".rx").concat(d.get(k + ".tx")).filter(v => v != null));
    const box = chartBox("pn", "Throughput", [["Receive", "--series-1"], ["Send", "--series-2"]]);
    const stats = el("div", { class: "stats" }, stat("Receive", XB.rate(dev.rx_bps)), stat("Send", XB.rate(dev.tx_bps)),
      stat("Link", dev.up ? "up" : "down"), stat("Interface", dev.iface));
    body.replaceChildren(box, stats);
    draw("pn", d, [["Receive", "--series-1", k + ".rx"], ["Send", "--series-2", k + ".tx"]],
      { floor: 0, ...byteScale(peak), area: true, fmt: XB.rate, tickFmt: byteTick });
    return { title: NET_NAMES[dev.iface] || dev.iface, sub: dev.iface };
  }

  XB.renderPerformance = function (s) {
    refreshLongHistory(false);
    const items = resources(s);
    const sel = items.some(r => r.id === XB.prefs.perfItem) ? XB.prefs.perfItem : "cpu";  // e.g. a disk went away
    renderList(s, items, sel);
    const r = items.find(x => x.id === sel), d = rangeData(s), body = $("perf-body");
    const head = r.kind === "cpu" ? viewCpu(s, d, body) : r.kind === "mem" ? viewMem(s, d, body)
      : r.kind === "disk" ? viewDisk(s, d, body, r.dev) : viewNet(s, d, body, r.dev);
    $("perf-title").textContent = head.title;
    $("perf-sub").textContent = head.sub || "";
  };
  XB.perfRangeChanged = () => refreshLongHistory(true);
  XB.RANGES = RANGES;

  /* ---------- processes ---------- */
  const PROC_COLS = [
    { key: "name", label: "Name", cls: "name" },
    { key: "count", label: "#", cls: "num", group: true },
    { key: "pid", label: "PID", cls: "num", group: false },
    { key: "user", label: "User", cls: "wide-only" },
    { key: "cpu_pct", label: "CPU", cls: "num" },
    { key: "mem_bytes", label: "Memory", cls: "num" },
    { key: "threads", label: "Threads", cls: "num wide-only" },
  ];
  function procRows(host, grouped) {
    if (grouped && host.proc_groups) return host.proc_groups.map(g => ({ ...g, user: (g.users || []).join(", ") }));
    return host.procs || [];
  }
  XB.renderProcesses = function (s) {
    const host = s.host, body = $("procs-body"), grouped = $("proc-group").checked;
    if (!host) { body.replaceChildren(el("div", { class: "offline" }, "Needs the host agent on the xeon.")); $("proc-totals").textContent = ""; return; }
    const ncpu = Math.max(1, (host.cpu.per_cpu_pct || []).length);
    const t = host.proc_totals;
    $("proc-totals").textContent = t ? `${t.processes.toLocaleString()} processes · ${t.threads.toLocaleString()} threads · CPU % is of all ${ncpu} threads` : "";
    const q = $("proc-search").value.trim().toLowerCase();
    const sort = XB.prefs.procSort || { key: "cpu_pct", dir: -1 };
    let rows = procRows(host, grouped).filter(p => !q || `${p.name} ${p.user}`.toLowerCase().includes(q));
    rows = [...rows].sort((a, b) => {
      const x = a[sort.key], y = b[sort.key];
      return (typeof x === "string" ? String(x).localeCompare(String(y)) : (x || 0) - (y || 0)) * sort.dir;
    });
    const cols = PROC_COLS.filter(c => c.group === undefined || c.group === (grouped && !!host.proc_groups));
    const hr = el("tr");
    cols.forEach(c => {
      const th = el("th", { class: c.cls || null, "aria-sort": sort.key === c.key ? (sort.dir > 0 ? "ascending" : "descending") : null });
      const b = el("button", { type: "button", class: "th-btn", "data-fkey": "sort-" + c.key },
        c.label + (sort.key === c.key ? (sort.dir > 0 ? " ▲" : " ▼") : ""));
      b.addEventListener("click", () => XB.setPrefs({ procSort: { key: c.key, dir: sort.key === c.key ? -sort.dir : (c.key === "name" || c.key === "user" ? 1 : -1) } }));
      th.appendChild(b); hr.appendChild(th);
    });
    const tb = el("tbody");
    rows.slice(0, MAX_PROC_ROWS).forEach(p => {
      const tr = el("tr");
      const share = (p.cpu_pct || 0) / ncpu;
      cols.forEach(c => {
        let v = p[c.key];
        if (c.key === "cpu_pct") v = XB.pct(share);
        if (c.key === "mem_bytes") v = XB.bytes(p.mem_bytes);
        const title = c.key === "cpu_pct" ? `${XB.pct(p.cpu_pct)} of one thread` : c.key === "name" ? p.name : null;
        const td = el("td", { class: c.cls || null, title }, v ?? "");
        if (c.key === "cpu_pct" && share > 0.5) td.style.background = `color-mix(in srgb, var(--warning) ${Math.min(60, Math.round(share * 0.6))}%, transparent)`;
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    const table = el("table", { class: "procs" }, el("thead", {}, hr), tb);
    const out = [table];
    if (!rows.length) out.push(el("p", { class: "hint" }, q ? "No process matches the filter." : "No processes reported."));
    if (rows.length > MAX_PROC_ROWS) out.push(el("p", { class: "hint" }, `Showing ${MAX_PROC_ROWS} of ${rows.length}. Use the filter to narrow it down.`));
    if (grouped && !host.proc_groups) out.unshift(el("p", { class: "hint" }, "The agent on the xeon is an older version, so only the busiest processes are listed. Update it: sudo ./deploy/install-xeon-agent.sh"));
    body.replaceChildren(...out);
  };
})(window.XB);
