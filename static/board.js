/* Interactive top-down view of the X11DAi-N. Built once, then update(state)
   only changes attributes and text, so animations don't restart every poll.
   Layout is approximate (component positions, not exact board coordinates). */
"use strict";
window.XB = window.XB || {};
(function (XB) {
  // Site facts not available from the BMC.
  const CONFIG = {
    cpuFans: { cpu1: "FAN1", cpu2: "FAN5" },        // Noctua coolers per socket
    // PCIe cards. Supermicro numbers slots bottom-up, so SLOT6 is the top one. The CPU
    // each slot hangs off comes from lspci (bus 85 = CPU2, bus 3a = CPU1). Drives are
    // matched to the agent's disks by model, since nvme0/nvme1 can swap between boots.
    slots: {
      6: { name: "P4610 3.2 TB", kind: "nvme", model: "SSDPE2KE032T8", width: "x8", cpu: "CPU2",
        role: "Boot drive: /, /boot/efi and swap" },
      4: { name: "P4800X 375 GB", kind: "nvme", model: "MDTPE21K375GA", width: "x8", cpu: "CPU2",
        role: "Optane SSD. Planned: /srv/fast for databases and VM disks" },
      2: { name: "GT 1030", kind: "gpu", cpu: "CPU1", role: "Not driving a display; the console uses the BMC's VGA" },
    },
    // Onboard M.2 (PCIe 3.0 x4 slot; the M10 only uses x2). Its bus 5e sits on CPU1.
    m2: { name: "Optane M10 16 GB", kind: "nvme", model: "MEMPEK1J016GA", width: "x2", cpu: "CPU1",
      role: "Not set up yet. Planned: ZFS log device for the HDD pool (2027)" },
  };
  const SLOT_COUNT = 6;
  const LEFT_BANK = ["C1", "B1", "A2", "A1"];     // outer -> inner
  const RIGHT_BANK = ["D1", "D2", "E1", "F1"];    // inner -> outer
  // [cx, cy, r, label side]. CPU coolers sit above their sockets; the other
  // headers run down the right edge below the NVMe connectors.
  const FAN_POS = { FAN1: [275, 38, 16, "below"], FAN5: [675, 38, 16, "below"], FAN2: [962, 318, 10, "left"],
    FAN3: [962, 346, 10, "left"], FAN4: [962, 374, 10, "left"], FAN6: [962, 402, 10, "left"], FANA: [962, 430, 10, "left"] };
  // Phones get a portrait board instead of a wide one to pan: CPU2 drawn under CPU1, the
  // slots and chips below both, bigger text (sizes in style.css under svg.board.tall).
  const PHONE = matchMedia("(max-width: 700px)");
  const TALL = Object.freeze({
    W: 580, H: 1150,
    cpu2Shift: "translate(-400 390)",
    fans: { FAN1: [275, 38, 16, "below"], FAN5: [275, 428, 16, "below"], FAN2: [536, 318, 12, "left"],
      FAN3: [536, 348, 12, "left"], FAN4: [536, 378, 12, "left"], FAN6: [536, 408, 12, "left"], FANA: [536, 438, 12, "left"] },
  });

  const parts = {};   // id -> { g, title, kind, refs }
  let svg, tip, tall = false, selected = null, onSelect = () => {};

  function part(id, kind, title, cls, attrs = {}) {
    const g = XB.sv("g", Object.assign({ class: `part ${cls}`, tabindex: 0, role: "button",
      "aria-label": title, "data-id": id }, attrs));
    parts[id] = { g, kind, title, refs: {} };
    return g;
  }

  function build(container, isTall) {
    const { sv } = XB;
    tall = isTall;
    const W = tall ? TALL.W : 1000, H = tall ? TALL.H : 660;
    svg = sv("svg", { class: "board" + (tall ? " tall" : ""), viewBox: `0 0 ${W} ${H}`, role: "group",
      "aria-label": "Motherboard: click a component for details" });
    svg.appendChild(sv("rect", { class: "pcb", x: 10, y: 10, width: W - 20, height: H - 20, rx: 18 }));
    (tall ? [[546, 34], [40, 780], [546, H - 34]] : [[34, 34], [966, 640 - 14], [34, 626], [480, 394]]).forEach(([x, y]) =>
      svg.appendChild(sv("circle", { class: "hole", cx: x, cy: y, r: 7 })));
    (tall ? ["M60 60 H90 V790 H500", "M350 245 H470", "M60 108 H80 V990"]
      : ["M60 60 H90 V420 H690", "M60 108 H80 V610 H640", "M350 245 H500", "M182 400 H780 V430", "M640 470 H690"])
      .forEach(d => svg.appendChild(sv("path", { class: "trace", d })));
    svg.appendChild(sv("text", { class: "silk big", x: tall ? 24 : 80, y: H - 24 }, "SUPERMICRO X11DAi-N"));
    svg.appendChild(tall
      ? sv("text", { class: "silk", x: W - 24, y: H - 24, "text-anchor": "end" }, "tap a part for details")
      : sv("text", { class: "silk", x: 330, y: 636 }, "layout approximate · click a part"));

    buildIO(); buildSockets(); buildFans(); buildLower();
    container.appendChild(svg);
    tip = XB.el("div", { class: "tooltip", role: "status" });
    container.appendChild(tip);

    svg.addEventListener("click", (e) => { const g = e.target.closest(".part"); if (g) select(g.dataset.id); });
    svg.addEventListener("keydown", (e) => {
      const g = e.target.closest(".part");
      if (g && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); select(g.dataset.id); }
    });
    svg.addEventListener("pointermove", (e) => {
      const g = e.target.closest(".part");
      if (!g) { tip.style.display = "none"; return; }
      const p = parts[g.dataset.id];
      tip.replaceChildren(XB.el("div", { class: "tt-title" }, p.title),
        XB.el("div", { class: "tt-val" }, p.summary || "—"));
      tip.style.display = "block";
      const r = container.getBoundingClientRect();
      tip.style.left = Math.min(e.clientX - r.left + 14, r.width - tip.offsetWidth - 6) + "px";
      tip.style.top = (e.clientY - r.top + 14) + "px";
    });
    svg.addEventListener("pointerleave", () => { tip.style.display = "none"; });
  }

  function buildIO() {
    const { sv } = XB;
    [["lan1", "LAN1 · BMC shared port", 40, "LAN1"], ["lan2", "LAN2 · OS network", 88, "LAN2"],
     ["vga", "Onboard VGA (from the BMC chip)", 140, "VGA"], ["usb", "Rear USB", 184, "USB"]].forEach(([id, title, y, lbl]) => {
      const g = part(id, "port", title, "port");
      g.appendChild(sv("rect", { class: "body", x: 16, y, width: 46, height: id === "usb" ? 46 : 38, rx: 4 }));
      g.appendChild(sv("text", { class: "silk", x: 39, y: y + 23, "text-anchor": "middle" }, lbl));
      const led = sv("circle", { cx: 56, cy: y + 7, r: 3.5, fill: "var(--text-muted)" });
      g.appendChild(led); parts[id].refs.led = led;
      svg.appendChild(g);
    });
  }

  function buildSockets() {
    const { sv } = XB;
    [["cpu1", "P1", 100], ["cpu2", "P2", 500]].forEach(([id, cpu, gx]) => {
      const n = id.slice(-1);
      const layer = tall && id === "cpu2" ? svg.appendChild(sv("g", { transform: TALL.cpu2Shift })) : svg;
      // memory VRMs above the DIMM banks, CPU VRM between them
      vrm(layer, `vrm-${cpu.toLowerCase()}abc`, `VRM${cpu}ABC Temp`, `Memory VRM ${cpu} A/B/C`, gx, 74, 82, 30);
      vrm(layer, `vrm-${cpu.toLowerCase()}def`, `VRM${cpu}DEF Temp`, `Memory VRM ${cpu} D/E/F`, gx + 268, 74, 82, 30);
      vrm(layer, `vrm-cpu${n}`, `VRMCpu${n} Temp`, `CPU${n} VRM`, gx + 115, 118, 120, 32);
      [[LEFT_BANK, gx], [RIGHT_BANK, gx + 268]].forEach(([bank, bx]) => bank.forEach((slot, i) => {
        const did = `dimm-${cpu}-${slot}`;
        const g = part(did, "dimm", `${cpu}-DIMM${slot}`, "dimm");
        const x = bx + i * 22;
        const body = sv("rect", { class: "body empty", x, y: 162, width: 16, height: 210, rx: 3 });
        const cap = sv("rect", { class: "cap", x: x + 2, y: 165, width: 12, height: 10, rx: 2, fill: "transparent" });
        g.append(body, cap, sv("text", { class: "silk", x: x + 8, y: 388, "text-anchor": "middle" }, slot));
        Object.assign(parts[did].refs, { body, cap, cpu, slot });
        layer.appendChild(g);
      }));
      const g = part(id, "cpu", `CPU${n} · socket ${cpu}`, "socket");
      const cx = gx + 175, cy = 262;
      const halo = sv("rect", { class: "heatfill", x: gx + 94, y: 176, width: 162, height: 172, rx: 12, fill: "transparent", opacity: 0.55 });
      const body = sv("rect", { class: "body", x: gx + 100, y: 182, width: 150, height: 160, rx: 8 });
      const ihs = sv("rect", { class: "ihs", x: gx + 114, y: 196, width: 122, height: 132, rx: 4 });
      const C = 2 * Math.PI * 50;
      const track = sv("circle", { class: "ring-track", cx, cy, r: 50 });
      const ring = sv("circle", { class: "ring", cx, cy, r: 50, stroke: `var(--series-${n})`,
        "stroke-dasharray": C.toFixed(1), "stroke-dashoffset": C.toFixed(1), transform: `rotate(-90 ${cx} ${cy})` });
      const temp = sv("text", { class: "val inv cpu-temp", x: cx, y: cy + (tall ? 6 : 2), "text-anchor": "middle" }, "—");
      const util = sv("text", { class: "val small inv", x: cx, y: cy + (tall ? 28 : 22), "text-anchor": "middle" }, "");
      g.append(halo, body, ihs, track, ring, temp, util,
        sv("text", { class: "silk big", x: gx + 175, y: 362, "text-anchor": "middle" }, `CPU${n}`));
      Object.assign(parts[id].refs, { halo, ring, temp, util, C });
      layer.appendChild(g);
    });
  }

  function vrm(layer, id, sensor, title, x, y, w, h) {
    const { sv } = XB;
    const g = part(id, "vrm", title, "vrm");
    const heat = sv("rect", { class: "heatfill", x: x - 3, y: y - 3, width: w + 6, height: h + 6, rx: 6, fill: "transparent", opacity: 0.5 });
    const body = sv("rect", { class: "body", x, y, width: w, height: h, rx: 4 });
    const val = sv("text", { class: "val small", x: x + w / 2, y: y + h / 2 + 4, "text-anchor": "middle" }, "VRM");
    g.append(heat, body, val);
    Object.assign(parts[id].refs, { heat, val, sensor });
    layer.appendChild(g);
  }

  function buildFans() {
    const { sv } = XB;
    Object.entries(tall ? TALL.fans : FAN_POS).forEach(([name, [cx, cy, r, side]]) => {
      const id = "fan-" + name;
      const g = part(id, "fan", name, "fan");
      const frame = sv("circle", { class: "frame body", cx, cy, r });
      const blades = sv("g", { class: "blades" });
      for (let i = 0; i < 4; i++)
        blades.appendChild(sv("ellipse", { cx, cy: cy - r * 0.48, rx: r * 0.22, ry: r * 0.42,
          transform: `rotate(${i * 90} ${cx} ${cy})` }));
      blades.appendChild(sv("circle", { cx, cy, r: r * 0.2 }));
      const label = side === "left"
        ? sv("text", { class: "silk", x: cx - r - 6, y: cy + 4, "text-anchor": "end" }, name)
        : sv("text", { class: "silk", x: cx, y: cy + r + 12, "text-anchor": "middle" }, name);
      g.append(frame, blades, label);
      Object.assign(parts[id].refs, { blades, label, name, spin: null });
      svg.appendChild(g);
    });
  }

  function buildLower() {
    const { sv } = XB;
    // Phones: every slot full width (room for the bigger text), chips in a row underneath.
    const sx = tall ? 24 : 100, sy = tall ? 800 : 424, pitch = tall ? 32 : 30, sh = tall ? 22 : 18;
    for (let i = 0; i < SLOT_COUNT; i++) {  // drawn top to bottom: SLOT6 ... SLOT1
      const n = SLOT_COUNT - i, card = CONFIG.slots[n], id = `slot-${n}`, y = sy + i * pitch;
      const w = tall ? 532 : card && card.width === "x8" ? 330 : 540;
      const g = part(id, "pcie", card ? `SLOT${n} · ${card.name}` : `PCIe SLOT${n}`, "slot" + (card ? ` occupied ${card.kind}` : ""));
      const val = sv("text", { class: "silk", x: sx + w - 8, y: y + sh - 5, "text-anchor": "end" }, "");
      g.append(sv("rect", { class: "body", x: sx, y, width: w, height: sh, rx: 3 }),
        sv("text", { class: "silk" + (card ? " strong" : ""), x: sx + 8, y: y + sh - 5 }, card ? `SLOT${n} · ${card.name}` : `SLOT${n}`), val);
      Object.assign(parts[id].refs, { n, card, val, where: `SLOT${n}` });
      svg.appendChild(g);
    }
    if (tall) {
      chip("bmc", "BMC · ASPEED AST2500", 24, 1004, 130, 76, "AST2500");
      chip("pch", "PCH · Intel C621", 170, 1004, 130, 90, "C621");
    } else {
      chip("bmc", "BMC · ASPEED AST2500", 690, 428, 90, 64, "AST2500");
      chip("pch", "PCH · Intel C621", 800, 428, 110, 84, "C621");
    }
    const [mx, my, mw, mh] = tall ? [316, 1004, 240, 24] : [690, 548, 250, 18];
    const m2 = part("m2", "m2", `M.2 · ${CONFIG.m2.name}`, "slot occupied nvme");
    const m2v = sv("text", { class: "silk", x: mx + mw - 8, y: my + mh - 5, "text-anchor": "end" }, "");
    m2.append(sv("rect", { class: "body", x: mx, y: my, width: mw, height: mh, rx: 3 }),
      sv("text", { class: "silk strong", x: mx + 8, y: my + mh - 5 }, "M.2 · M10"), m2v);
    Object.assign(parts.m2.refs, { card: CONFIG.m2, val: m2v, where: "M.2", compact: tall });  // phone: too narrow for R and W
    svg.appendChild(m2);
    sensorDot("sys", "System Temp", "System temperature sensor", ...(tall ? [40, 420] : [470, 404]));
    sensorDot("periph", "Peripheral Temp", "Peripheral temperature sensor", ...(tall ? [330, 1060] : [660, 610]));
  }

  function chip(id, title, x, y, w, h, lbl) {
    const { sv } = XB;
    const g = part(id, id, title, "chipbox");
    const heat = sv("rect", { class: "heatfill", x: x - 4, y: y - 4, width: w + 8, height: h + 8, rx: 8, fill: "transparent", opacity: 0.5 });
    const val = sv("text", { class: "val small inv", x: x + w / 2, y: y + h / 2 + 16, "text-anchor": "middle" }, "");
    g.append(heat, sv("rect", { class: "body", x, y, width: w, height: h, rx: 5 }),
      sv("text", { class: "val small inv", x: x + w / 2, y: y + h / 2 - 2, "text-anchor": "middle" }, lbl), val);
    Object.assign(parts[id].refs, { heat, val });
    svg.appendChild(g);
  }

  function sensorDot(id, sensor, title, cx, cy) {
    const { sv } = XB;
    const g = part(id, "sensor", title, "sensor");
    const dot = sv("circle", { class: "body heatfill", cx, cy, r: 8, fill: "var(--surface-3)" });
    const val = sv("text", { class: "val small", x: cx + 14, y: cy + 4 }, "");
    g.append(dot, val);
    Object.assign(parts[id].refs, { dot, val, sensor });
    svg.appendChild(g);
  }

  /* ---------- live update ---------- */
  function heatColor(c, warn) {
    const h = XB.heat(c, warn);
    return h == null ? "transparent" : `var(--heat-${h})`;
  }

  // Polls repeat mostly the same values; writing them again only makes the browser redo work.
  const setAttr = (n, k, v) => { if (n.getAttribute(k) !== v) n.setAttribute(k, v); };
  function update(s) {
    if (!svg) return;
    const temps = Object.fromEntries((s.temps || []).map(t => [t.name, t]));
    const fans = Object.fromEntries((s.fans || []).map(f => [f.name, f]));
    const slots = Object.fromEntries(((s.memory || {}).slots || []).map(m => [`dimm-${m.cpu}-${m.slot}`, m]));
    const host = s.host, on = (s.system || {}).power === "On";
    const sockets = host && host.cpu ? [...host.cpu.sockets].sort((a, b) => a.id - b.id) : [];

    ["cpu1", "cpu2"].forEach((id, i) => {
      const p = parts[id], t = temps[`CPU${i + 1} Temp`], sock = sockets[i];
      XB.setText(p.refs.temp, t ? XB.temp(t.c, false) : (on ? "—" : "off"));
      setAttr(p.refs.halo, "fill", t ? heatColor(t.c, t.warn) : "transparent");
      const pct = sock ? sock.pct : 0;
      setAttr(p.refs.ring, "stroke-dashoffset", (p.refs.C * (1 - pct / 100)).toFixed(1));
      XB.setText(p.refs.util, sock ? `${XB.pct(pct)} load` : "");
      const fan = fans[CONFIG.cpuFans[id]];
      p.summary = [t ? XB.temp(t.c) : "no reading", sock ? `${XB.pct(pct)} load` : null,
        fan ? `${CONFIG.cpuFans[id]} ${Math.round(fan.rpm)} RPM` : null].filter(Boolean).join(" · ");
    });
    Object.entries(slots).forEach(([id, m]) => {
      const p = parts[id];
      if (!p) return;
      setAttr(p.refs.body, "class", "body " + m.kind);
      setAttr(p.refs.cap, "fill", m.temp != null ? heatColor(m.temp, 80) : "transparent");
      const name = { dram: "DRAM", pmem: "Optane PMem", empty: "Empty", fault: "Fault / missing" }[m.kind];
      p.summary = [m.gib ? `${m.gib} GB ${name}` : name, m.temp != null ? XB.temp(m.temp) : null].filter(Boolean).join(" · ");
    });
    Object.values(parts).filter(p => p.kind === "vrm" || p.kind === "sensor").forEach(p => {
      const t = temps[p.refs.sensor];
      const color = t ? heatColor(t.c, t.warn) : "transparent";
      if (p.refs.heat) setAttr(p.refs.heat, "fill", color);
      if (p.refs.dot) setAttr(p.refs.dot, "fill", t ? color : "var(--surface-3)");
      XB.setText(p.refs.val, t ? XB.temp(t.c, false) : (p.kind === "vrm" ? "VRM" : ""));
      p.summary = t ? `${XB.temp(t.c)} (warn ${XB.temp(t.warn)})` : "no reading";
    });
    Object.keys(FAN_POS).forEach(name => {
      const p = parts["fan-" + name], f = fans[name];
      p.g.classList.toggle("dim", !f);
      p.g.classList.toggle("spinning", !!(f && f.rpm > 0));
      if (f && f.rpm > 0) {
        const spin = Math.max(0.2, Math.min(4, 480 / f.rpm));  // stylized speed
        if (p.refs.spin == null || Math.abs(spin - p.refs.spin) / p.refs.spin > 0.15) {
          p.g.style.setProperty("--spin", spin.toFixed(2) + "s");
          p.refs.spin = spin;
        }
      }
      p.summary = f ? `${Math.round(f.rpm)} RPM · ${f.health || "?"}` : "No tachometer reading";
    });
    const pch = temps["PCH Temp"];
    XB.setText(parts.pch.refs.val, pch ? XB.temp(pch.c) : "");
    setAttr(parts.pch.refs.heat, "fill", pch ? heatColor(pch.c, pch.warn) : "transparent");
    parts.pch.summary = pch ? XB.temp(pch.c) : "no reading";
    const bmc = s.bmc || {};
    XB.setText(parts.bmc.refs.val, bmc.firmware ? `fw ${bmc.firmware}` : "");
    parts.bmc.summary = bmc.reachable ? `Reachable · fw ${bmc.firmware || "?"}` : "Unreachable";
    setAttr(parts.lan1.refs.led, "fill", bmc.reachable ? "var(--good)" : "var(--critical)");
    parts.lan1.summary = bmc.reachable ? "Link up to the Jetson" : "No BMC response";
    const lan2 = host && (host.net || []).find(n => /^eno2|^enp|^eth/.test(n.iface));
    setAttr(parts.lan2.refs.led, "fill", host ? "var(--good)" : "var(--text-muted)");
    parts.lan2.summary = lan2 ? `↓ ${XB.rate(lan2.rx_bps)} ↑ ${XB.rate(lan2.tx_bps)}` : (host ? "Up" : "Host agent offline");
    parts.vga.summary = "Mirrored by the BMC remote console";
    parts.usb.summary = "—";
    for (const p of [parts.m2, ...Array.from({ length: SLOT_COUNT }, (_, i) => parts[`slot-${i + 1}`])]) {
      const card = p.refs.card, disk = card && card.kind === "nvme" ? diskForSlot(host, card) : null;
      const rw = !disk ? "" : p.refs.compact ? XB.rate(disk.read_bps + disk.write_bps)
        : `R ${XB.rate(disk.read_bps)} · W ${XB.rate(disk.write_bps)}`;
      XB.setText(p.refs.val, rw);
      p.summary = !card ? "Empty" : disk ? `${disk.name} · R ${XB.rate(disk.read_bps)} · W ${XB.rate(disk.write_bps)} · ${XB.pct(disk.busy_pct)} busy`
        : card.kind === "nvme" ? (host ? "Not seen by the OS" : "Host agent offline") : card.name;
    }
  }

  function diskForSlot(host, card) {
    return host ? (host.disks || []).find(d => (d.model || "").includes(card.model)) || null : null;
  }
  function slotForDisk(disk) {  // -> { where: "SLOT6" | "M.2", ...card } or null
    const fits = (c) => c.model && (disk.model || "").includes(c.model);
    if (fits(CONFIG.m2)) return { where: "M.2", ...CONFIG.m2 };
    const hit = Object.entries(CONFIG.slots).find(([, c]) => fits(c));
    return hit ? { where: `SLOT${hit[0]}`, ...hit[1] } : null;
  }

  function select(id) {
    if (id != null && !parts[id]) return;  // e.g. a fan header the diagram doesn't draw
    if (selected && parts[selected]) parts[selected].g.classList.remove("selected");
    selected = selected === id ? null : id;
    if (selected) parts[selected].g.classList.add("selected");
    onSelect(selected);
  }

  XB.board = {
    CONFIG,
    diskForSlot,
    slotForDisk,
    init(container, cb) {
      onSelect = cb;
      build(container, PHONE.matches);
      PHONE.addEventListener("change", () => {  // crossed the phone breakpoint (rotation, resize)
        container.replaceChildren();
        Object.keys(parts).forEach(k => delete parts[k]);
        build(container, PHONE.matches);
        if (selected && parts[selected]) parts[selected].g.classList.add("selected");
        if (XB.rerender) XB.rerender();
      });
    },
    update,
    select,
    meta: (id) => parts[id] && { title: parts[id].title, kind: parts[id].kind, refs: parts[id].refs, summary: parts[id].summary },
    get selected() { return selected; },
  };
})(window.XB);
