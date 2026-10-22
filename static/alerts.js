/* Settings, Alerts: turn phone/laptop alerts on or off for this device. The dashboard
   (push.py) decides what's worth an alert and sends it by Web Push; static/sw.js shows it,
   even when the page is closed. On an iPhone this works only in the Home Screen app. */
"use strict";
(function (XB) {
  const { $ } = XB;
  let status = null;

  const supported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const installed = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const apple = () => /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  function deviceLabel() {
    const ua = navigator.userAgent;
    return /iPhone/.test(ua) ? "iPhone" : /iPad/.test(ua) || apple() ? "iPad" : /Android/.test(ua) ? "Android"
      : /Mac OS X/.test(ua) ? "Mac" : /Windows/.test(ua) ? "Windows" : "Linux";
  }
  function keyBytes(b64) {
    const raw = atob(b64.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (b64.length % 4)) % 4));
    return Uint8Array.from(raw, c => c.charCodeAt(0));
  }
  async function post(path, body) {
    const r = await fetch(path, { method: "POST", cache: "no-store", body: JSON.stringify(body),
      headers: { "Content-Type": "application/json", "X-Xeon-BMC": "1" } });
    const data = await r.json().catch(() => ({}));
    return { ok: r.ok && data.ok, message: data.message || `HTTP ${r.status}` };
  }
  async function subscription() {
    const reg = await navigator.serviceWorker.getRegistration();
    return reg ? reg.pushManager.getSubscription() : null;
  }
  /** The dashboard lists devices by a hash of their address only; this is ours. */
  async function endpointId(endpoint) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
    return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
  }

  function show(text, buttons) {
    $("alerts-text").textContent = text;
    ["on", "test", "off"].forEach(b => { $("alerts-" + b).hidden = !buttons.includes(b); });
  }
  async function render() {
    show("Checking…", []);
    if (XB.isDemo()) { show("Alerts need the real dashboard (this is the in-browser demo).", []); return; }
    try {
      status = await (await fetch("api/push", { cache: "no-store" })).json();
    } catch (e) { show("Couldn't ask the dashboard: " + e.message, []); return; }
    if (!status.enabled) {
      show("Alerts are off on this dashboard. It needs --state-dir and python3-cryptography (see the README).", []);
      return;
    }
    if (!supported()) {
      show(apple() && !installed()
        ? "On iPhone, alerts work in the Home Screen app: tap Share, then Add to Home Screen, open xeon from there, and turn them on here."
        : "This browser can't receive alerts.", []);
      return;
    }
    if (Notification.permission === "denied") {
      show("Notifications are blocked for this site. Allow them in the browser's (or iPhone's) settings, then come back.", []);
      return;
    }
    const sub = await subscription().catch(() => null);
    const id = sub ? await endpointId(sub.endpoint) : null;
    const known = !!id && (status.devices || []).some(d => d.id === id);
    const others = (status.devices || []).length - (known ? 1 : 0);
    const more = others > 0 ? ` ${others} other device${others > 1 ? "s" : ""} get${others > 1 ? "" : "s"} them too.` : "";
    if (known) {
      show("On for this device: power changes, the OS not answering, hot temperatures, BMC alarms, failed services, "
        + "security updates and finished update jobs." + more, ["test", "off"]);
    } else {
      show("Off for this device." + more, ["on"]);
    }
  }

  async function turnOn() {
    // Asked straight from the click: browsers only show the permission prompt for one.
    const perm = await Notification.requestPermission();
    if (perm !== "granted") { await render(); return; }
    try {
      const reg = await navigator.serviceWorker.register("sw.js", { scope: "./" });
      await navigator.serviceWorker.ready;
      const old = await reg.pushManager.getSubscription();
      if (old) await old.unsubscribe();  // made with another key, or forgotten by the dashboard
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(status.key) });
      const r = await post("api/push/subscribe", { subscription: sub.toJSON(), label: deviceLabel() });
      XB.toast(r.message, !r.ok);
    } catch (e) {
      XB.toast("Couldn't turn alerts on: " + e.message, true);
    }
    await render();
  }
  async function turnOff() {
    try {
      const sub = await subscription();
      if (sub) {
        await post("api/push/unsubscribe", { endpoint: sub.endpoint });
        await sub.unsubscribe();
      }
      XB.toast("Alerts are off for this device");
    } catch (e) {
      XB.toast("Couldn't turn alerts off: " + e.message, true);
    }
    await render();
  }
  async function test() {
    const sub = await subscription().catch(() => null);
    const r = await post("api/push/test", { endpoint: sub ? sub.endpoint : null });
    XB.toast(r.ok ? r.message + ". It can take a few seconds." : r.message, !r.ok);
  }

  $("settings-btn").addEventListener("click", () => { render(); });
  $("alerts-on").addEventListener("click", turnOn);
  $("alerts-off").addEventListener("click", turnOff);
  $("alerts-test").addEventListener("click", test);
})(window.XB);
