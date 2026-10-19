/* Board tab: the slim "at a glance" line and the details panel for the selected part.
   Each part leads with one plain sentence, then a chart, then a few facts; specs fold away. */
"use strict";
window.XB = window.XB || {};
(function (XB) {
  const { $, el } = XB;
  const NEAR_LIMIT_C = 5;      // "close to its limit"
  const CPU_GAP_C = 8;         // a socket this much hotter than the other at similar load
  const SIMILAR_LOAD_PCT = 15;
  const FULL_PCT = 90;

  const socketOf = (s, i) => (s.host && s.host.cpu ? [...s.host.cpu.sockets].sort((a, b) => a.id - b.id) : [])[i];
  const nodeFor = (s, i, kind) => (((s.host || {}).memory || {}).nodes || []).filter(n => n.kind === kind).sort((a, b) => a.id - b.id)[i];
  const nodeLine = (n) => n ? `${XB.bytes(n.used_bytes)} of ${XB.bytes(n.total_bytes)} used` : null;
  const fansBy = (s) => Object.fromEntries((s.fans || []).map(f => [f.name, f]));

  function head(out, kind, title, sentence) {
    out.push(el("div", { class: "kind" }, kind), el("h3", {}, title));
    if (sentence) out.push(el("p", { class: "headline" }, sentence));
  }
  function facts(rows) {
    const dl = el("dl", { class: "kv" });
    rows.filter(r => r && r[1] != null && r[1] !== "").forEach(([k, v]) => dl.append(el("dt", {}, k), el("dd", {}, String(v))));
    return dl;
  }
  let specsOpen = false;  // the panel is rebuilt every poll; keep Specs as the user left it
  function specs(rows) {
    const d = el("details", { class: "specs" }, el("summary", { "data-fkey": "specs" }, "Specs"));
    d.open = specsOpen;
    d.addEventListener("toggle", () => { specsOpen = d.open; });
    d.appendChild(facts(rows));
    return d;
  }
  const hint = (text) => el("p", { class: "hint" }, text);
  function limitPhrase(c, limit) {
    if (c == null || !limit) return "";
    const gap = limit - c;
    return gap > 0 ? `, ${XB.tempDelta(gap)} below its ${XB.temp(limit)} limit` : `, at or above its ${XB.temp(limit)} limit`;
  }

  /* ---------- needs attention ---------- */
  function attention(s) {
    const out = [], T = XB.tempsBy(s), on = (s.system || {}).power === "On";
    const add = (level, text, target) => out.push({ level, text, target });
    if (!(s.bmc || {}).reachable && s.mode === "live") add("critical", "Can't reach the BMC. Check the Jetson's Ethernet link.");
    (s.events || []).filter(XB.isOpenAlarm).forEach(e => add(XB.sevKind(e.severity), `${e.message}`, "#health"));
    const cpu = [1, 2].map(n => ({ n, t: T[`CPU${n} Temp`], high: XB.cpuHigh(s, n), sock: socketOf(s, n - 1) }));
    cpu.forEach(({ n, t, high }) => {
      if (!t || !high) return;
      if (t.c >= high) add("critical", `CPU${n} is at ${XB.temp(t.c)}, at or above its ${XB.temp(high)} limit.`, `cpu${n}`);
      else if (t.c >= high - NEAR_LIMIT_C) add("warning", `CPU${n} is at ${XB.temp(t.c)}, close to its ${XB.temp(high)} limit.`, `cpu${n}`);
    });
    const [a, b] = cpu;
    if (a.t && b.t && Math.abs(a.t.c - b.t.c) >= CPU_GAP_C
        && (!a.sock || !b.sock || Math.abs(a.sock.pct - b.sock.pct) < SIMILAR_LOAD_PCT)) {
      const [hot, cool] = a.t.c > b.t.c ? [a, b] : [b, a];
      add("info", `CPU${hot.n} runs ${XB.tempDelta(hot.t.c - cool.t.c)} hotter than CPU${cool.n} at similar load. Check its cooler and paste.`, `cpu${hot.n}`);
    }
    if (on) (s.fans || []).filter(f => f.rpm === 0).forEach(f => add("critical", `${f.name} reads 0 RPM.`, `fan-${f.name}`));
    ((s.memory || {}).slots || []).filter(m => m.kind === "fault").forEach(m =>
      add("critical", `${m.cpu}-DIMM${m.slot} is missing or faulted.`, `dimm-${m.cpu}-${m.slot}`));
    if (on && s.mode === "live" && !s.host) add("warning", "The host agent on the xeon isn't answering, so there's no load, memory or disk data.");
    const host = s.host;
    if (host) {
      const m = host.memory;
      if (m && m.used_bytes / Math.max(1, m.total_bytes) * 100 > FULL_PCT) add("warning", `Memory is ${XB.pct(100 * m.used_bytes / m.total_bytes)} full.`, "#performance");
      (host.filesystems || []).filter(f => f.used_bytes / Math.max(1, f.total_bytes) * 100 > FULL_PCT)
        .forEach(f => add("warning", `${f.mount} is ${XB.pct(100 * f.used_bytes / f.total_bytes)} full.`, "#performance"));
    }
    const rank = { critical: 0, warning: 1, info: 2 };
    return out.sort((x, y) => (rank[x.level] ?? 3) - (rank[y.level] ?? 3));
  }

  function overview(s, out) {
    const sys = s.system || {}, host = s.host;
    const state = sys.power === "On" ? (host ? `Running for ${XB.duration(host.uptime_s)}.` : "Running.") : sys.power === "Off" ? "Powered off." : "Power state unknown.";
    head(out, "Overview", sys.hostname || "xeon", state);
    const items = attention(s);
    out.push(el("div", { class: "sub-h" }, "Needs attention"));
    if (!items.length) out.push(el("div", { class: "attn ok" }, XB.pillIcon("good"), el("span", {}, "Nothing right now.")));
    items.forEach((it, i) => {
      const b = el("button", { type: "button", class: `attn ${it.level}`, "data-fkey": `attn-${i}` },
        XB.pillIcon(it.level === "info" ? "info" : it.level), el("span", {}, it.text));
      const ok = it.target && (it.target.startsWith("#") || XB.board.meta(it.target));
      if (ok) b.addEventListener("click", () => it.target.startsWith("#") ? XB.setTab(it.target.slice(1)) : XB.board.select(it.target));
      else b.disabled = true;
      out.push(b);
    });
    out.push(facts([["Board", [sys.manufacturer, sys.model].filter(Boolean).join(" ")], ["OS", host && host.os],
      ["Load avg", XB.hasLoad(host) ? host.load.join(" · ") : null], ["Memory", host ? `${XB.bytes(host.memory.used_bytes)} of ${XB.bytes(host.memory.total_bytes)} used` : null]]));
    out.push(specs([["BIOS", sys.bios], ["BMC firmware", (s.bmc || {}).firmware], ["Kernel", host && host.kernel],
      ["Data source", s.mode === "live" ? "IPMI over LAN, read-only account" : "simulated"]]));
    out.push(hint("Click any part on the board for details."));
  }

  /* ---------- per part ---------- */
  function cpuPart(s, out, id) {
    const n = +id.slice(-1), i = n - 1, T = XB.tempsBy(s), t = T[`CPU${n} Temp`], sock = socketOf(s, i);
    const other = T[`CPU${3 - n} Temp`], cpu = (s.cpus || [])[i] || {}, high = XB.cpuHigh(s, n);
    const fanName = XB.board.CONFIG.cpuFans[id], fan = fansBy(s)[fanName], vrm = T[`VRMCpu${n} Temp`];
    let sentence = t ? `${XB.temp(t.c)}${sock ? ` at ${XB.pct(sock.pct)} load` : ""}${limitPhrase(t.c, high)}.` : "No temperature reading.";
    if (t && other && Math.abs(t.c - other.c) >= 3)
      sentence += ` ${XB.tempDelta(Math.abs(t.c - other.c))} ${t.c > other.c ? "hotter" : "cooler"} than CPU${3 - n}.`;
    head(out, `Processor · socket P${n}`, `CPU${n}`, sentence);
    out.push(XB.sparkline((s.history || {})[`cpu${n}`] || [], `--series-${n}`, { floor: 25, ceil: high || 90 }));
    out.push(el("div", { class: "spark-cap muted" }, "Temperature, last 10 min"));
    out.push(facts([["Clock now", sock && sock.mhz_avg ? `${(sock.mhz_avg / 1000).toFixed(2)} GHz average` : null],
      ["Cooler fan", fan ? `${fanName} at ${Math.round(fan.rpm)} RPM` : `${fanName}, no reading`],
      ["Power stage (VRM)", vrm ? XB.temp(vrm.c) : null], ["Local memory", nodeLine(nodeFor(s, i, "dram"))]]));
    out.push(specs([["Model", cpu.model], ["Cores / threads", cpu.cores ? `${cpu.cores} / ${cpu.threads}` : null],
      ["Max turbo", cpu.max_mhz ? `${(cpu.max_mhz / 1000).toFixed(1)} GHz` : null],
      ["Limits", [high && `high ${XB.temp(high)}`, t && t.warn && `BMC warn ${XB.temp(t.warn)}`, t && t.crit && `max ${XB.temp(t.crit)}`].filter(Boolean).join(" · ")]]));
  }

  function dimmPart(s, out, id, meta) {
    const m = ((s.memory || {}).slots || []).find(x => `dimm-${x.cpu}-${x.slot}` === id) || {};
    const i = meta.refs.cpu === "P1" ? 0 : 1, pmemNode = nodeFor(s, i, "pmem");
    const sentence = {
      dram: `${m.gib || "?"} GB DDR4${m.temp != null ? `, ${XB.temp(m.temp)}` : ""}.`,
      pmem: `${m.gib || "?"} GB Optane PMem${m.temp != null ? `, ${XB.temp(m.temp)}` : ""}. ${pmemNode ? "Online as extra memory." : "Not online as memory yet (homelab Phase 1)."}`,
      empty: "Empty slot.",
      fault: "Configured but not detected. Its sensor reads nothing while the machine is on.",
    }[m.kind] || "Unknown slot.";
    head(out, "Memory slot", meta.title, sentence);
    out.push(facts([["Channel", `${meta.refs.slot[0]} on ${"ABC".includes(meta.refs.slot[0]) ? "controller 0" : "controller 1"} of CPU${i + 1}`],
      ["Speed", m.speed ? `${m.speed} MT/s` : null],
      ["Pool", m.kind === "pmem" ? nodeLine(pmemNode) : m.kind === "dram" ? nodeLine(nodeFor(s, i, "dram")) : null]]));
    if (m.kind === "fault") out.push(hint("Reseat the module, then check the Health tab for memory events."));
  }

  function fanPart(s, out, meta) {
    const name = meta.refs.name, f = fansBy(s)[name];
    const cools = Object.entries(XB.board.CONFIG.cpuFans).filter(([, v]) => v === name).map(([k]) => k.toUpperCase());
    const evs = (s.events || []).filter(e => (e.message || "").includes(name)).length;
    head(out, cools.length ? "Fan header · CPU cooler" : "Fan header", name,
      f ? `${Math.round(f.rpm)} RPM${f.health && f.health !== "OK" ? `, ${f.health.toLowerCase()}` : ", healthy"}.` : "Nothing reports a speed here.");
    out.push(facts([["Cools", cools.join(", ") || null], ["Event log", evs ? `${evs} recent ${evs > 1 ? "entries" : "entry"}` : "nothing recent"]]));
    out.push(hint(f ? "A brief 0 RPM reading (common right after power-on) makes the BMC run every fan at full speed for a few seconds."
      : "Case fans on a hub have no tachometer, but the board still drives them."));
  }

  function tempPart(s, out, meta) {
    const sensor = meta.kind === "pch" ? "PCH Temp" : meta.refs.sensor, t = XB.tempsBy(s)[sensor];
    const what = meta.kind === "vrm" ? "Voltage regulator" : meta.kind === "pch" ? "Chipset" : "Board sensor";
    head(out, what, meta.title, t ? `${XB.temp(t.c)}${limitPhrase(t.c, t.warn)}.` : "No reading.");
    out.push(specs([["Sensor", sensor], ["Warning", t && XB.temp(t.warn)], ["Critical", t && XB.temp(t.crit)]]));
  }

  function slotPart(s, out, meta) {
    const card = meta.refs.card, n = meta.refs.n;
    if (!card) { head(out, "PCIe slot", `SLOT${n}`, "Empty."); return; }
    if (card.kind !== "nvme") {
      head(out, `PCIe SLOT${n}`, card.name, `${card.role}.`);
      out.push(facts([["Wired to", card.cpu], ["Width", card.width]]));
      return;
    }
    const disk = XB.board.diskForSlot(s.host, card);
    const fs = disk ? ((s.host || {}).filesystems || []).filter(f => (f.device || "").startsWith("/dev/" + disk.name)) : [];
    head(out, `NVMe drive · SLOT${n}`, card.name, disk
      ? `Reading ${XB.rate(disk.read_bps)}, writing ${XB.rate(disk.write_bps)}, ${XB.pct(disk.busy_pct)} busy.`
      : s.host ? "The OS doesn't see this drive right now." : "Live numbers need the host agent.");
    if (disk) {
      const h = s.history || {}, r = h[`disk.${disk.name}.r`] || [], w = h[`disk.${disk.name}.w`] || [];
      out.push(XB.sparkline(r.map((v, i) => v == null && w[i] == null ? null : (v || 0) + (w[i] || 0)), "--good", { floor: 0 }));
      out.push(el("div", { class: "spark-cap muted" }, "Read + write, last 10 min"));
    }
    out.push(facts([["Role", card.role], ...fs.map(f => [`Mounted at ${f.mount}`, `${XB.bytes(f.used_bytes)} of ${XB.bytes(f.total_bytes)} used`])]));
    out.push(specs([["Device", disk && disk.name], ["Model", disk ? disk.model : card.model], ["Slot", `SLOT${n} · PCIe ${card.width}`], ["Wired to", card.cpu]]));
  }

  function bmcPart(s, out) {
    const b = s.bmc || {}, c = s.controls || {};
    head(out, "ASPEED AST2500", "BMC", b.reachable ? `Online${b.firmware ? `, firmware ${b.firmware}` : ""}.` : `Not answering${b.error ? `: ${b.error}` : "."}`);
    out.push(facts([["Address", b.host], ["Cable", "LAN1 (shared) to the Jetson's Ethernet"],
      ["Dashboard account", "read-only polls; Operator only for power actions"], ["Power menu", c.enabled ? "on (each action confirmed)" : "off"]]));
    const a = el("a", { href: "https://192.168.137.50/", target: "_blank", rel: "noopener noreferrer", class: "detail-link", "data-fkey": "bmc-link" }, "Open the BMC web page");
    out.push(a, hint("The BMC also draws the VGA output, so its remote console shows BIOS, boot and the desktop."));
  }

  function portPart(s, out, id, meta) {
    const notes = {
      lan1: "Shared with the BMC and cabled only to the Jetson (192.168.137.0/24). Never connect it to the apartment network.",
      lan2: "The OS network, to the apartment wall jack.", vga: "Drawn by the BMC chip; blank until the BMC has booted.",
      usb: "Rear USB ports.", m2: "Empty. Planned: Optane M10 16 GB as the ZFS log device for the HDD pool.",
    };
    head(out, meta.kind === "m2" ? "M.2 slot" : "Port", meta.title, meta.summary && meta.summary !== "—" ? `${meta.summary}.` : null);
    out.push(hint(notes[id] || notes[meta.kind] || ""));
  }

  XB.renderDetail = function (s) {
    const id = XB.board.selected, meta = id && XB.board.meta(id), out = [];
    $("detail-reset").classList.toggle("hidden", !id);
    if (!meta) overview(s, out);
    else if (meta.kind === "cpu") cpuPart(s, out, id);
    else if (meta.kind === "dimm") dimmPart(s, out, id, meta);
    else if (meta.kind === "fan") fanPart(s, out, meta);
    else if (["vrm", "sensor", "pch"].includes(meta.kind)) tempPart(s, out, meta);
    else if (meta.kind === "pcie") slotPart(s, out, meta);
    else if (meta.kind === "bmc") bmcPart(s, out);
    else portPart(s, out, id, meta);
    $("detail-body").replaceChildren(...out);
  };

  /* ---------- at a glance (one slim line above the board) ---------- */
  function glanceItem(label, value, onClick, dot, key) {
    const b = el("button", { type: "button", class: "g-item", "data-fkey": key || "g-" + label });
    if (dot) { const i = el("i", { class: "g-dot" }); i.style.background = dot; b.appendChild(i); }
    b.append(el("span", { class: "g-l" }, label), el("span", { class: "g-v" }, value));
    b.addEventListener("click", onClick);
    return b;
  }
  XB.renderGlance = function (s) {
    const T = XB.tempsBy(s), F = fansBy(s), host = s.host, pick = (id) => () => { if (XB.board.selected !== id) XB.board.select(id); };
    const items = [1, 2].map(n => {
      const t = T[`CPU${n} Temp`], sock = socketOf(s, n - 1), h = t ? XB.heat(t.c, XB.cpuHigh(s, n)) : null;
      return glanceItem(`CPU${n}`, [t ? XB.temp(t.c) : "—", sock ? XB.pct(sock.pct) : null].filter(Boolean).join(" · "),
        pick(`cpu${n}`), h == null ? null : `var(--heat-${h})`);
    });
    const mem = host && host.memory;
    const memItem = glanceItem("Memory", mem ? `${XB.bytes(mem.used_bytes)} / ${XB.bytes(mem.total_bytes)}` : "—", () => XB.setTab("performance"));
    memItem.classList.add("g-wide");  // full row on phones
    items.push(memItem);
    const fans = Object.values(XB.board.CONFIG.cpuFans).map(n => F[n] ? Math.round(F[n].rpm) : "—");
    items.push(glanceItem("Fans", `${fans.join(" · ")} rpm`, pick("fan-FAN1")));
    if (host) items.push(glanceItem("Load", XB.hasLoad(host) ? host.load[0].toFixed(1) : "—", () => XB.setTab("processes"), null, "g-load"));
    $("glance").replaceChildren(...items);
  };
})(window.XB);
