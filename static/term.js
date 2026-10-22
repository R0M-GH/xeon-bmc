/* Terminal tab: a shell on the xeon (agent/xeon_term.py) over a WebSocket, drawn by xterm.js.
   xterm.js loads the first time the tab opens. The shell lives as long as the connection:
   switching tabs keeps it, reloading the page or Disconnect ends it (use tmux to keep work).
   Opening a shell needs rom's password, like sudo; the answer includes a token that opens
   more shells for 15 minutes after its last use. It lives only in this page's memory. */
"use strict";
(function (XB) {
  const { $, el, setText } = XB;
  // Extra keys for phones, whose keyboards lack them. Arrows depend on the cursor mode.
  const KEYS = [["Esc", "\x1b"], ["Tab", "\t"], ["Ctrl+C", "\x03"], ["Ctrl+D", "\x04"],
    ["↑", "A"], ["↓", "B"], ["←", "D"], ["→", "C"]];
  const enc = new TextEncoder();
  let url = null, term = null, fit = null, ws = null, loading = null, opened = false, themeKey = "";
  let token = null, tokenUntil = 0;

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.onload = resolve;
      s.onerror = () => reject(new Error("Couldn't load " + src));
      document.head.appendChild(s);
    });
  }
  function loadXterm() {
    if (!loading) {
      document.head.appendChild(el("link", { rel: "stylesheet", href: "static/xterm.css" }));
      loading = loadScript("static/xterm.js").then(() => loadScript("static/xterm-addon-fit.js"));
      loading.catch(() => { loading = null; });  // let a later click retry
    }
    return loading;
  }

  function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function theme() {
    return { background: cssVar("--surface-1"), foreground: cssVar("--text-primary"),
      cursor: cssVar("--series-1"), cursorAccent: cssVar("--surface-1"),
      selectionBackground: cssVar("--seq-track") };
  }

  function setStatus(text, kind) {
    setText($("term-text"), text);
    const cls = "dot" + (kind ? " " + kind : "");
    if ($("term-dot").className !== cls) $("term-dot").className = cls;
    const live = !!ws && ws.readyState <= 1;
    setText($("term-connect"), live ? "Disconnect" : "Connect");
  }

  function send(data) { if (ws && ws.readyState === 1) ws.send(data); }
  function sendSize() { if (term) send(JSON.stringify({ resize: [term.cols, term.rows] })); }
  function refit() {
    if (!fit || !$("term-screen").offsetWidth) return;  // hidden tab: nothing to measure
    try { fit.fit(); } catch (e) { /* not laid out yet */ }
  }

  function ensureTerm() {
    if (term) return;
    term = new window.Terminal({
      cursorBlink: true, scrollback: 5000, fontFamily: cssVar("--mono"),
      fontSize: matchMedia("(max-width: 700px)").matches ? 12 : 13, theme: theme(),
    });
    themeKey = document.documentElement.dataset.theme;
    fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open($("term-screen"));
    term.onData(d => {
      if (ws && ws.readyState === 1) ws.send(enc.encode(d));
      else if (d === "\r") connect();  // Enter on a closed session starts a new one
    });
    term.onBinary(d => send(Uint8Array.from(d, c => c.charCodeAt(0) & 255)));
    term.onResize(sendSize);
    new ResizeObserver(refit).observe($("term-screen"));
    refit();
  }

  const LOCKED = "Locked. Press Connect and enter your password";
  function connect() {
    if (!url || (ws && ws.readyState <= 1)) return;
    if (token && Date.now() < tokenUntil) {
      open({ token }).then(r => { if (!r.ok && r.reason === "expired") askPassword(); });
      return;
    }
    askPassword();
  }
  function askPassword() {
    setStatus(LOCKED, "idle");
    XB.askPassword({ title: "Open a terminal",
      text: "A shell on the xeon as rom. It stays unlocked for 15 minutes after you last use it, like sudo.",
      verify: (password) => open({ password }) }).then(ok => { if (!ok && !ws) setStatus(LOCKED); });
  }
  /** One connection: send the password or token first. -> Promise<{ok, message, reason}>,
      settled by the server's answer (the shell then starts) or by the connection failing. */
  function open(auth) {
    setStatus("Connecting…", "idle");
    return loadXterm().then(() => new Promise((resolve) => {
      ensureTerm();
      term.reset();
      const sock = new WebSocket(url);
      sock.binaryType = "arraybuffer";
      ws = sock;
      let authed = false, settled = false;
      const settle = (r) => { if (!settled) { settled = true; resolve(r); } };
      sock.onopen = () => sock.send(JSON.stringify({ auth }));
      sock.onmessage = (e) => {
        if (authed) {
          if (typeof e.data !== "string") term.write(new Uint8Array(e.data));
          return;
        }
        let m = {};
        try { m = JSON.parse(typeof e.data === "string" ? e.data : ""); } catch (err) { /* not an answer */ }
        if (m.auth !== "ok") {
          if (m.reason === "expired") token = null;
          settle({ ok: false, reason: m.reason, message: m.message || "Locked." });
          return;
        }
        authed = true;
        token = m.token;
        tokenUntil = Date.now() + (m.expires_in || 0) * 1000;
        setStatus("Connected to the xeon", "live");
        refit();
        sendSize();
        term.focus();
        settle({ ok: true });
      };
      sock.onclose = (e) => {
        settle({ ok: false, message: "Couldn't connect. On the xeon: systemctl status xeon-term" });
        if (ws !== sock) return;
        ws = null;
        if (!authed) setStatus(e.code === 4001 ? LOCKED : "Couldn't connect. On the xeon: systemctl status xeon-term", e.code === 4001 ? null : "bad");
        else if (e.code === 1000) setStatus("Shell exited. Press Enter or Connect for a new one");
        else setStatus("Disconnected. Press Enter or Connect for a new shell", "bad");
      };
    })).catch(err => { setStatus(err.message, "bad"); return { ok: false, message: err.message }; });
  }
  function disconnect() {
    if (!ws) return;
    const sock = ws;
    ws = null;
    sock.close(1000);
    setStatus("Disconnected. Press Enter or Connect for a new shell");
  }

  function pressKey(seq) {
    if (!term) return;
    if (seq.length === 1 && seq >= "A" && seq <= "D") {  // arrow: ESC [ x, or ESC O x in app mode (less, vim)
      seq = (term.modes.applicationCursorKeysMode ? "\x1bO" : "\x1b[") + seq;
    }
    send(enc.encode(seq));
    term.focus();
  }

  XB.term = {
    available: (s) => !!(s && s.term && s.term.url),
    /** Every poll while the tab is visible: keep the URL and colors current, and open
        the first shell as soon as the address is known. */
    update(s) {
      url = s.term && s.term.url || null;
      const key = document.documentElement.dataset.theme;
      if (term && key !== themeKey) { themeKey = key; term.options.theme = theme(); }
      if (!opened && url && !$("tab-terminal").hidden) { opened = true; connect(); }
    },
    /** The tab was just shown: re-measure (it had no size while hidden). */
    shown(s) {
      if (s) XB.term.update(s);
      requestAnimationFrame(refit);
    },
  };

  $("term-connect").addEventListener("click", () => (ws ? disconnect() : connect()));
  $("term-keys").replaceChildren(...KEYS.map(([label, seq]) => {
    const b = el("button", { type: "button", class: "btn term-key" }, label);
    b.addEventListener("pointerdown", (e) => e.preventDefault());  // keep the phone keyboard up
    b.addEventListener("click", () => pressKey(seq));
    return b;
  }));
})(window.XB);
