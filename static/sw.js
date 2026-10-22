/* Service worker: shows the dashboard's alerts (Web Push, sent by push.py). It caches
   nothing and handles no page loads, so the dashboard always comes fresh from the Jetson.
   Alert text goes into the notification as plain text; a tap only ever opens this dashboard. */
"use strict";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("push", (e) => {
  let m = {};
  try { m = e.data ? e.data.json() : {}; } catch (err) { m = {}; }
  const text = (v) => (typeof v === "string" ? v : "");
  e.waitUntil(self.registration.showNotification(text(m.title) || "xeon", {
    body: text(m.body),
    tag: text(m.tag) || undefined,  // a newer alert about the same thing replaces the old one
    icon: "static/icon-192.png",
    badge: "static/icon-192.png",
    data: { url: text(m.url) || "./" },
    requireInteraction: m.urgency === "high",
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const target = new URL((e.notification.data && e.notification.data.url) || "./", self.registration.scope);
  if (target.origin !== self.location.origin) return;  // never anywhere but the dashboard
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const win = wins.find(w => new URL(w.url).origin === target.origin);
    if (!win) return self.clients.openWindow(target.href);
    await win.focus();
    return win.navigate ? win.navigate(target.href).catch(() => null) : null;
  })());
});
