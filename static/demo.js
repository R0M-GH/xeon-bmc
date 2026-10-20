/* Browser-only simulation: used when no helper answers (static copy of the
   page) or the URL has ?demo. Also synthesizes host-agent data for --demo. */
"use strict";
window.XB = window.XB || {};
(function (XB) {
  const GiB = 1024 ** 3;
  const jitter = (a) => (Math.random() * 2 - 1) * a;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  function stage(c) {
    const v = parseInt(c, 16);
    if (v === 0) return "Off or handed off to the OS";
    if (v <= 0x0F) return "Early CPU init (SEC)";
    if (v <= 0x2F) return "CPU / chipset init (PEI)";
    if (v <= 0x4F) return "Post-memory init (PEI)";
    if (v <= 0x5F) return "PEI error (often memory)";
    if (v <= 0x8F) return "Loading drivers (DXE)";
    if (v <= 0xAF) return "Finding boot devices (BDS)";
    if (v <= 0xBF) return "Memory training";
    if (v <= 0xDF) return "Late boot / option ROMs";
    if (v <= 0xEF) return "Resume from sleep (S3)";
    return "BIOS recovery";
  }  // keep in sync with post_stage() in bmc_common.py

  const PROCS = [["stress-ng-cpu", "rom"], ["python3", "rom"], ["gnome-shell", "rom"], ["Xorg", "root"],
    ["tailscaled", "root"], ["claude", "rom"], ["t3", "rom"], ["systemd-journal", "root"], ["sshd", "root"],
    ["kworker/12:1", "root"], ["node", "rom"], ["xeon_agent.py", "xeon-agent"]];

  // Fake xeon_agent.py snapshot with the same shape as /api/host.
  XB.demoHost = function (now, load, t0) {
    const per = [];
    for (let i = 0; i < 96; i++) {
      const sock = (i % 48) < 24 ? 0 : 1;
      per.push(+clamp(load * 100 * (sock ? 0.85 : 1) + jitter(18) + (i % 7 === 0 ? 25 : 0), 0, 100).toFixed(1));
    }
    const cpusOf = (s) => [...Array(96).keys()].filter(i => ((i % 48) < 24 ? 0 : 1) === s);
    const avg = (s) => +(cpusOf(s).reduce((a, i) => a + per[i], 0) / 48).toFixed(1);
    const dramUsed = (14 + 10 * load) * GiB;
    return {
      ts: now, hostname: "xeon", os: "Debian GNU/Linux 13 (trixie)", kernel: "6.12.48+deb13-amd64",
      uptime_s: Math.round(now - t0 + 9000), load: [+(load * 40).toFixed(2), +(load * 35).toFixed(2), +(load * 30).toFixed(2)],
      cpu: { total_pct: +((avg(0) + avg(1)) / 2).toFixed(1), per_cpu_pct: per, model: "Intel(R) Xeon(R) Gold 6252 CPU @ 2.10GHz",
        sockets: [0, 1].map(s => ({ id: s, pct: avg(s), cpus: cpusOf(s), cores: 24, threads: 48,
          mhz_avg: Math.round(1200 + 2300 * load + jitter(80)) })) },
      memory: { total_bytes: 568 * GiB, used_bytes: dramUsed + 40 * GiB * load, available_bytes: 500 * GiB,
        cached_bytes: 6 * GiB, swap_total_bytes: 18 * GiB, swap_used_bytes: 0,
        nodes: [
          { id: 0, kind: "dram", cpus: cpusOf(0), total_bytes: 31.3 * GiB, used_bytes: dramUsed * 0.55 },
          { id: 1, kind: "dram", cpus: cpusOf(1), total_bytes: 31.5 * GiB, used_bytes: dramUsed * 0.45 },
          { id: 2, kind: "pmem", cpus: [], total_bytes: 248 * GiB, used_bytes: 22 * GiB * load },
          { id: 3, kind: "pmem", cpus: [], total_bytes: 248 * GiB, used_bytes: 18 * GiB * load },
        ] },
      disks: [
        { name: "nvme0n1", model: "INTEL MDTPE21K375GA", read_bps: 0, write_bps: 0, busy_pct: 0 },
        { name: "nvme1n1", model: "INTEL SSDPE2KE032T8", read_bps: 2e6 * load + Math.random() * 3e5,
          write_bps: 8e6 * load + Math.random() * 5e5, busy_pct: +(12 * load).toFixed(1) },
        { name: "nvme2n1", model: "INTEL MEMPEK1J016GA", read_bps: 0, write_bps: 0, busy_pct: 0 },
      ],
      filesystems: [{ mount: "/", device: "/dev/nvme1n1p2", fstype: "ext4", total_bytes: 2.9e12, used_bytes: 0.21e12 }],
      net: [{ iface: "eno2np1", rx_bps: 4e4 + Math.random() * 2e5, tx_bps: 2e4 + Math.random() * 6e4, up: true, addrs: [] },
            { iface: "tailscale0", rx_bps: 5e3 + Math.random() * 3e4, tx_bps: 4e4 + Math.random() * 9e4, up: true, addrs: [] }],
      procs: PROCS.map(([name, user], i) => ({ pid: 1200 + i * 37, name, user,
        cpu_pct: +(i === 0 ? 2400 * load : Math.max(0, 30 / (i + 1) + jitter(3))).toFixed(1),
        mem_bytes: (i === 0 ? 8 * GiB * load : (900 - i * 60) * 1024 ** 2), threads: i === 0 ? 48 : 1 + (i % 9) }))
        .sort((a, b) => b.cpu_pct - a.cpu_pct),
      proc_groups: PROCS.map(([name, user], i) => ({ name, users: [user], count: i === 0 ? 48 : 1 + (i % 4),
        cpu_pct: +(i === 0 ? 4600 * load : Math.max(0, 30 / (i + 1) + jitter(3))).toFixed(1),
        mem_bytes: (i === 0 ? 16 * GiB * load : (900 - i * 60) * 1024 ** 2), threads: i === 0 ? 48 : 1 + (i % 9) }))
        .sort((a, b) => b.cpu_pct - a.cpu_pct),
      proc_totals: { processes: 512, threads: 1893 },
      gpus: [],
    };
  };

  XB.makeBrowserDemo = function () {
    const SLOTS = ["A1", "A2", "B1", "C1", "D1", "D2", "E1", "F1"];
    const boot = [["0x19", 1], ["0x2B", 1], ["0xB0", 2], ["0xB7", 2], ["0xBF", 1], ["0x32", 1], ["0x4F", 1],
      ["0x60", 1], ["0x79", 1], ["0x92", 1], ["0xA0", 1], ["0xAD", 1], ["0x00", 0]];
    const ts = () => new Date().toISOString().slice(0, 19) + "Z";
    const events = [
      { time: "2026-10-16T09:20:04Z", severity: "OK", message: "Chassis intrusion cleared" },
      { time: "2026-10-16T09:18:51Z", severity: "Critical", message: "Fan FAN1: Lower Critical going low, Reading 0 < Threshold 100 RPM",
        sensor: "Fan FAN1", event: "Lower Critical going low", cleared: false, resolved_after_s: 7, related: 1 },
      { time: "2026-10-16T09:18:40Z", severity: "Info", message: "BMC firmware 01.74.19 started" },
    ];
    const hist = { t: [] };  // same shape as the server's: one array per series
    const t0 = Date.now() / 1000;
    let idx = -1, phase = t0, c1 = 31, c2 = 31;
    return function tick() {
      const now = Date.now() / 1000, el = now - phase;
      if (idx === -1 && el > 2) { idx = 0; phase = now; events.unshift({ time: ts(), severity: "OK", message: "Power on via front panel button" }); }
      else if (idx >= 0 && idx < boot.length - 1 && el > boot[idx][1]) {
        idx++; phase = now;
        if (boot[idx][0] === "0x00") events.unshift({ time: ts(), severity: "Info", message: "OS boot: Debian GNU/Linux 13 (trixie)" });
      }
      const on = idx >= 0, osUp = idx === boot.length - 1;
      const load = osUp ? 0.5 + 0.5 * Math.sin((now - t0) / 25) : (on ? 0.35 : 0);
      c1 += ((31 + (on ? 9 + 30 * load : 0)) - c1) * 0.18 + jitter(0.4);
      c2 += ((31 + (on ? 11 + 30 * load : 0)) - c2) * 0.18 + jitter(0.4);
      const fan = (b) => on ? Math.round(b + 900 * load + jitter(25)) : 0;
      const host = osUp ? XB.demoHost(now, load, t0) : null;
      const sample = { cpu1: +c1.toFixed(1), cpu2: +c2.toFixed(1), load1: host ? host.cpu.sockets[0].pct : null,
        load2: host ? host.cpu.sockets[1].pct : null };
      if (host) {
        Object.assign(sample, { cpu: host.cpu.total_pct, mem_used: host.memory.used_bytes });
        host.disks.forEach(d => Object.assign(sample, { [`disk.${d.name}.r`]: d.read_bps, [`disk.${d.name}.w`]: d.write_bps, [`disk.${d.name}.busy`]: d.busy_pct }));
        host.net.forEach(n => Object.assign(sample, { [`net.${n.iface}.rx`]: n.rx_bps, [`net.${n.iface}.tx`]: n.tx_bps }));
      }
      Object.keys(sample).forEach(k => { if (!hist[k]) hist[k] = hist.t.map(() => null); });
      hist.t.push(now);
      Object.keys(hist).forEach(k => { if (k !== "t") hist[k].push(sample[k] ?? null); });
      while (hist.t.length && now - hist.t[0] > 600) Object.values(hist).forEach(a => a.shift());
      const code = on ? boot[idx][0] : null;
      const slots = [];
      ["P1", "P2"].forEach(cpu => SLOTS.forEach(sl => {
        const dt = on ? +(34 + 8 * load + (sl.endsWith("2") ? 9 : 0) + jitter(0.5)).toFixed(0) : undefined;
        if (sl === "A1" || sl === "D1") slots.push({ cpu, slot: sl, kind: "dram", gib: 16, speed: 2666, temp: dt });
        else if (sl === "A2" || sl === "D2") slots.push({ cpu, slot: sl, kind: "pmem", gib: 128, speed: 2666, temp: dt });
        else slots.push({ cpu, slot: sl, kind: "empty" });
      }));
      const T = (name, c, warn, crit) => ({ name, c: Math.round(c), warn, crit, health: "OK" });
      return {
        mode: "browser-demo", ts: now,
        bmc: { host: "demo", firmware: "1.74", reachable: true, error: null },
        system: { manufacturer: "Supermicro", model: "X11DAi-N", bios: "4.7", power: on ? "On" : "Off", health: "OK",
          hostname: "xeon", boot_progress: osUp ? "OSRunning" : null },
        post: { code, stage: on ? stage(code) : "Powered off", available: true },
        cpus: [1, 2].map(i => ({ socket: "CPU" + i, model: "Intel Xeon Gold 6252", cores: 24, threads: 48, max_mhz: 3700, temp_high_c: 88 })),
        memory: { total_gib: 64, slots },
        temps: on ? [T("CPU1 Temp", c1, 93, 98), T("CPU2 Temp", c2, 93, 98), T("PCH Temp", 41 + 8 * load, 85, 90),
          T("System Temp", 28 + 6 * load, 80, 85), T("Peripheral Temp", 33 + 5 * load, 80, 85),
          T("VRMCpu1 Temp", 35 + 14 * load, 95, 100), T("VRMCpu2 Temp", 37 + 14 * load, 95, 100),
          T("VRMP1ABC Temp", 34 + 6 * load, 95, 100), T("VRMP1DEF Temp", 32 + 6 * load, 95, 100),
          T("VRMP2ABC Temp", 35 + 6 * load, 95, 100), T("VRMP2DEF Temp", 33 + 6 * load, 95, 100)] : [],
        fans: on ? [{ name: "FAN1", rpm: fan(300), health: "OK" }, { name: "FAN5", rpm: fan(300), health: "OK" }] : [],
        power: { watts: null, available: false },
        events: events.slice(0, 12),
        history: Object.fromEntries(Object.entries(hist).map(([k, v]) => [k, [...v]])),
        host,
        host_error: osUp ? null : "demo: host booting",
        controls: { enabled: true, demo: true,
          actions: { power_on: "Power on", soft_off: "Shut down", reset: "Hard reset",
            power_cycle: "Power cycle", power_off: "Force power off", identify: "Identify LED" },
          destructive: ["soft_off", "reset", "power_cycle", "power_off"] },
      };
    };
  };
})(window.XB);
