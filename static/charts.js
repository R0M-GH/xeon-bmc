/* Shared helpers: DOM builders, formatting, status pills, line charts. */
"use strict";
window.XB = window.XB || {};
(function (XB) {
  const NS = "http://www.w3.org/2000/svg";
  // BMC and host strings always go in via textContent, never innerHTML.
  XB.el = function (tag, attrs = {}, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) if (v != null) n.setAttribute(k, v);
    for (const k of kids) if (k != null) n.append(k instanceof Node ? k : document.createTextNode(String(k)));
    return n;
  };
  XB.sv = function (tag, attrs = {}, text) {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v != null) n.setAttribute(k, v);
    if (text != null) n.textContent = text;
    return n;
  };
  XB.$ = (id) => document.getElementById(id);
  // Only touch the DOM when the text really changed: rewriting identical text on every poll
  // makes some browsers re-shape it, and the header visibly twitches.
  XB.setText = function (node, text) { if (node.textContent !== text) node.textContent = text; };
  XB.css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  /* ---------- formatting ---------- */
  XB.prefs = { units: "C" };  // app.js replaces this with the saved settings
  XB.temp = function (c, withUnit = true) {
    if (c == null) return "—";
    const v = XB.prefs.units === "F" ? c * 9 / 5 + 32 : c;
    return Math.round(v) + (withUnit ? (XB.prefs.units === "F" ? "°F" : "°C") : "°");
  };
  XB.bytes = function (b) {
    if (b == null) return "—";
    const u = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
    return (b >= 100 || i === 0 ? Math.round(b) : b.toFixed(1)) + " " + u[i];
  };
  XB.rate = (bps) => bps == null ? "—" : XB.bytes(bps) + "/s";
  XB.pct = (p) => p == null ? "—" : (p >= 10 ? Math.round(p) : p.toFixed(1)) + "%";
  XB.duration = function (s) {
    if (s == null) return "—";
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  };
  XB.when = function (t) {
    // SEL times arrive as UTC ("...Z"); Redfish ones carry an offset. Show local time.
    if (!t) return "—";
    const d = new Date(t);
    if (isNaN(d)) return String(t).replace("T", " ").slice(0, 19);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  };
  // A temperature difference in the chosen unit ("9 °C" / "16 °F").
  XB.tempDelta = (d) => XB.prefs.units === "F" ? `${Math.round(d * 9 / 5)}°F` : `${Math.round(d)}°C`;
  XB.shortDuration = (sec) => sec < 60 ? `${sec} s` : XB.duration(sec);

  /* ---------- shared readings ---------- */
  XB.hasLoad = (host) => !!(host && Array.isArray(host.load) && host.load.length >= 3);  // the agent sends [] if it can't read it
  XB.tempsBy = (s) => Object.fromEntries((s.temps || []).map(t => [t.name, t]));
  // The CPU's own "high" mark (coretemp, 88 °C on the 6252) comes from host_info.json;
  // the BMC's warning threshold (93 °C) is later. Warn at whichever comes first.
  XB.cpuHigh = function (s, n) {
    const own = ((s.cpus || [])[n - 1] || {}).temp_high_c, bmc = (XB.tempsBy(s)[`CPU${n} Temp`] || {}).warn;
    const marks = [own, bmc].filter(v => typeof v === "number");
    return marks.length ? Math.min(...marks) : null;
  };
  // Still a problem: a warning or critical alarm the BMC hasn't cleared.
  XB.isOpenAlarm = (e) => !("resolved_after_s" in e) && !e.cleared && ["warning", "critical"].includes(XB.sevKind(e.severity));

  /* ---------- small bars ---------- */
  XB.meter = function (pct, cls) {
    const m = XB.el("div", { class: "meter" + (cls ? " " + cls : "") }), f = XB.el("div");
    f.style.width = Math.max(0, Math.min(100, pct || 0)).toFixed(1) + "%";
    m.appendChild(f);
    return m;
  };
  XB.rowBar = function (label, value, pct, cls) {
    const r = XB.el("div", { class: "row-bar" });
    r.append(XB.el("span", { class: "lbl", title: label }, label), XB.meter(pct, cls), XB.el("span", { class: "v" }, value));
    return r;
  };

  // Heat level 0-4 from a temperature and its warning threshold.
  XB.heat = function (c, warn) {
    if (c == null) return null;
    const f = c / (warn || 85);
    return f < 0.45 ? 0 : f < 0.6 ? 1 : f < 0.75 ? 2 : f < 0.9 ? 3 : 4;
  };

  /* ---------- status pill: icon + label, never color alone ---------- */
  const ICONS = {
    good: "M5 10.5l3 3 7-7", warning: "M10 6v5M10 14v.5",
    critical: "M6.5 6.5l7 7M13.5 6.5l-7 7", neutral: "M6 10h8", info: "M10 9v5M10 6v.5",
  };
  const PILL_COLORS = { good: "--good", warning: "--warning", critical: "--critical", neutral: "--text-muted", info: "--series-1" };
  XB.statusPill = function (kind, label) {
    const wrap = XB.el("span", { class: "status" });
    const svg = XB.sv("svg", { viewBox: "0 0 20 20", "aria-hidden": "true" });
    svg.appendChild(XB.sv("circle", { cx: 10, cy: 10, r: 9, fill: XB.css(PILL_COLORS[kind]) }));
    svg.appendChild(XB.sv("path", { d: ICONS[kind], stroke: kind === "warning" ? "#0b0b0b" : "#fff",
      "stroke-width": 2.2, fill: "none", "stroke-linecap": "round", "stroke-linejoin": "round" }));
    wrap.append(svg, XB.el("span", {}, label));
    return wrap;
  };
  XB.pillIcon = function (kind) {
    const svg = XB.sv("svg", { viewBox: "0 0 20 20", "aria-hidden": "true" });
    svg.appendChild(XB.sv("circle", { cx: 10, cy: 10, r: 9, fill: XB.css(PILL_COLORS[kind]) }));
    svg.appendChild(XB.sv("path", { d: ICONS[kind], stroke: kind === "warning" ? "#0b0b0b" : "#fff",
      "stroke-width": 2.2, fill: "none", "stroke-linecap": "round", "stroke-linejoin": "round" }));
    return svg;
  };
  XB.healthKind = function (h) {
    if (!h) return "neutral";
    const s = String(h).toLowerCase();
    return s === "ok" ? "good" : s.startsWith("warn") ? "warning" : "critical";
  };
  XB.sevKind = function (s) {
    const v = String(s || "").toLowerCase();
    if (v === "ok" || v.includes("info")) return "good";
    if (v.includes("warn")) return "warning";
    if (v.includes("crit") || v.includes("err")) return "critical";
    return "neutral";
  };

  /* ---------- line chart with crosshair tooltip ---------- */
  const hover = {};  // svgId -> last pointer x, so the readout survives re-renders
  const ROOM_FOR_END_LABELS = 480;  // narrower charts (phones) show the latest values in the legend
  // On touch the readout stays after the finger lifts; a tap anywhere else clears it.
  document.addEventListener("pointerdown", (e) => {
    if (e.target.closest && e.target.closest(".chart-wrap")) return;
    Object.keys(hover).forEach(k => delete hover[k]);
    document.querySelectorAll(".chart-wrap .tooltip").forEach(t => { t.style.display = "none"; });
    document.querySelectorAll(".chart .crosshair").forEach(c => c.setAttribute("visibility", "hidden"));
  }, true);
  XB.lineChart = function (svgId, ttId, wrapId, series, opts) {
    const svg = XB.$(svgId), tt = XB.$(ttId), wrap = XB.$(wrapId);
    const { el, sv, css } = XB;
    svg.replaceChildren();
    const W = svg.clientWidth || 600, H = +svg.getAttribute("height");
    const t = opts.t || [];
    opts = { ...opts, endLabels: opts.endLabels && W >= ROOM_FOR_END_LABELS };
    svg.dataset.endLabels = opts.endLabels ? "on" : "off";  // perf.js shows legend values when "off"
    // Room on the right for "Name value" end labels, sized to the longest one.
    const lastOf = (vals) => [...vals].reverse().find(v => v != null);
    const labelLen = opts.endLabels ? Math.max(0, ...series.map(s => {
      const v = lastOf(s.values); return v == null ? 0 : `${s.name} ${opts.fmt(v)}`.length; })) : 0;
    const pad = { l: 40, r: opts.endLabels ? Math.max(74, labelLen * 7.4 + 18) : 8, t: 10, b: 22 };
    const valid = series.flatMap(s => s.values.filter(v => v != null));
    if (t.length < 2 || !valid.length) {
      svg.appendChild(sv("text", { x: pad.l, y: H / 2, class: "tick" }, opts.empty || "Collecting data…"));
      return;
    }
    // Fixed scale (floor/ceil) so small jitter doesn't look dramatic.
    let lo = Math.min(opts.floor, ...valid), hi = Math.max(opts.ceil, ...valid);
    const step = opts.step || 20;
    lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
    const tickText = (v) => opts.tickFmt ? opts.tickFmt(v) : String(v);
    let longest = 0;
    for (let v = lo; v <= hi; v += step) longest = Math.max(longest, tickText(v).length);
    pad.l = Math.max(pad.l, Math.round(longest * 6.8 + 12));  // room for "200 KiB"
    const t0 = t[0], t1 = t[t.length - 1];
    const x = (v) => pad.l + (W - pad.l - pad.r) * ((v - t0) / Math.max(1, t1 - t0));
    const y = (v) => pad.t + (H - pad.t - pad.b) * (1 - (v - lo) / (hi - lo));
    for (let v = lo; v <= hi; v += step) {
      svg.appendChild(sv("line", { x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v),
        stroke: v === lo ? css("--axis") : css("--grid"), "stroke-width": 1 }));
      svg.appendChild(sv("text", { x: pad.l - 6, y: y(v) + 4, "text-anchor": "end", class: "tick" },
        tickText(v)));
    }
    const span = t1 - t0;
    svg.appendChild(sv("text", { x: pad.l, y: H - 4, class: "tick" },
      span >= 5400 ? `-${Math.round(span / 3600)} h` : span >= 60 ? `-${Math.round(span / 60)} min` : `-${Math.round(span)} s`));
    svg.appendChild(sv("text", { x: W - pad.r, y: H - 4, "text-anchor": "end", class: "tick" }, "now"));
    (opts.refLines || []).forEach(r => {
      if (r.v == null || r.v < lo || r.v > hi) return;
      svg.appendChild(sv("line", { x1: pad.l, x2: W - pad.r, y1: y(r.v), y2: y(r.v),
        stroke: css("--critical"), "stroke-width": 1, "stroke-dasharray": "4 4", opacity: 0.7 }));
      svg.appendChild(sv("text", { x: pad.l + 4, y: y(r.v) - 4, class: "ref-label" }, r.label));
    });
    const ends = [];
    series.forEach(s => {
      let d = "", pen = false;
      s.values.forEach((v, i) => {
        if (v == null) { pen = false; return; }
        d += (pen ? "L" : "M") + x(t[i]).toFixed(1) + "," + y(v).toFixed(1);
        pen = true;
      });
      if (opts.area) {
        const first = s.values.findIndex(v => v != null);
        if (first >= 0) svg.appendChild(sv("path", { d: d + `L${x(t1).toFixed(1)},${y(lo)}L${x(t[first]).toFixed(1)},${y(lo)}Z`,
          fill: css(s.color), "fill-opacity": 0.10, stroke: "none" }));
      }
      svg.appendChild(sv("path", { d, fill: "none", stroke: css(s.color), "stroke-width": 2,
        "stroke-linejoin": "round", "stroke-linecap": "round" }));
      const li = s.values.map((v, i) => v != null ? i : -1).filter(i => i >= 0).pop();
      if (li != null) {
        svg.appendChild(sv("circle", { cx: x(t[li]), cy: y(s.values[li]), r: 4,
          fill: css(s.color), stroke: css("--surface-1"), "stroke-width": 2 }));
        ends.push({ s, y: y(s.values[li]), v: s.values[li] });
      }
    });
    if (opts.endLabels) {
      ends.sort((a, b) => a.y - b.y);
      for (let i = 1; i < ends.length; i++)  // keep labels from colliding
        if (ends[i].y - (ends[i - 1].ly ?? ends[i - 1].y) < 16) ends[i].ly = (ends[i - 1].ly ?? ends[i - 1].y) + 16;
      ends.forEach(e => {
        const ex = W - pad.r, ly = e.ly ?? e.y;
        if (e.ly != null) svg.appendChild(sv("line", { x1: ex + 4, y1: e.y, x2: ex + 10, y2: ly, stroke: css("--axis") }));
        svg.appendChild(sv("text", { x: ex + 12, y: ly + 4, class: "end-label" }, `${e.s.name} ${opts.fmt(e.v)}`));
      });
    }
    const cross = sv("line", { class: "crosshair", y1: pad.t, y2: H - pad.b, stroke: css("--axis"), "stroke-width": 1, visibility: "hidden" });
    svg.appendChild(cross);
    const hit = sv("rect", { x: pad.l, y: 0, width: Math.max(0, W - pad.l - pad.r), height: H, fill: "transparent",
      tabindex: 0, "data-fkey": "chart-" + svgId });
    svg.appendChild(hit);
    const show = (px) => {
      let best = 0, bd = Infinity;
      t.forEach((tv, i) => { const dd = Math.abs(x(tv) - px); if (dd < bd) { bd = dd; best = i; } });
      cross.setAttribute("x1", x(t[best])); cross.setAttribute("x2", x(t[best]));
      cross.setAttribute("visibility", "visible");
      tt.replaceChildren(el("div", { class: "tt-title" }, new Date(t[best] * 1000).toLocaleTimeString([], { hour12: false })));
      series.forEach(s => {
        const row = el("div", { class: "tt-row" });
        const key = el("i", { class: "key-line" }); key.style.borderColor = css(s.color);
        const v = s.values[best];
        row.append(key, el("span", { class: "tt-val" }, v == null ? "—" : opts.fmt(v)), el("span", { class: "tt-name" }, s.name));
        tt.appendChild(row);
      });
      tt.style.display = "block";
      tt.style.left = Math.min(x(t[best]) + 12, wrap.clientWidth - tt.offsetWidth - 4) + "px";
      tt.style.top = "4px";
    };
    const hide = () => { tt.style.display = "none"; cross.setAttribute("visibility", "hidden"); };
    const track = (e) => { hover[svgId] = e.offsetX; show(e.offsetX); };
    hit.addEventListener("pointerdown", track);  // a tap on a phone
    hit.addEventListener("pointermove", track);  // mouse hover, or a finger sliding sideways
    hit.addEventListener("pointerleave", (e) => { if (e.pointerType === "touch") return; delete hover[svgId]; hide(); });
    hit.addEventListener("focus", () => show(x(t1)));
    hit.addEventListener("blur", hide);
    if (hover[svgId] != null) show(hover[svgId]);
  };

  /* ---------- sparkline (detail panel) ---------- */
  XB.sparkline = function (values, color, opts = {}) {
    const W = 300, H = 56;
    const svg = XB.sv("svg", { class: "spark", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", "aria-hidden": "true" });
    const v = values.filter(x => x != null);
    if (v.length < 2) return svg;
    const lo = Math.min(opts.floor ?? Math.min(...v), ...v), hi = Math.max(opts.ceil ?? Math.max(...v), ...v);
    const n = values.length;
    let d = "", pen = false;
    values.forEach((val, i) => {
      if (val == null) { pen = false; return; }
      const px = (i / (n - 1)) * W, py = H - 4 - (H - 8) * ((val - lo) / Math.max(1e-9, hi - lo));
      d += (pen ? "L" : "M") + px.toFixed(1) + "," + py.toFixed(1); pen = true;
    });
    svg.appendChild(XB.sv("path", { d: d + `L${W},${H}L0,${H}Z`, fill: XB.css(color), "fill-opacity": 0.12 }));
    svg.appendChild(XB.sv("path", { d, fill: "none", stroke: XB.css(color), "stroke-width": 2, "vector-effect": "non-scaling-stroke" }));
    return svg;
  };
})(window.XB);
