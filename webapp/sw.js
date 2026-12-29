// The app on the home screen: shows reminders and opens without a network. Nothing of the couple's is kept here:
// only the page itself is cached, /api/* always goes to the server.
const SHELL = "shell-1", PAGE = "/app", FILES = [PAGE, "/account.js", "/icon-192.png"];

self.addEventListener("install", e => {
  self.skipWaiting();
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(FILES)));
});
self.addEventListener("activate", e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== SHELL) await caches.delete(k);
  await self.clients.claim();
})()));

// The network first, so an update arrives at once; the copy only when there is no network.
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url), key = url.pathname;
  if (e.request.method !== "GET" || url.origin !== location.origin || !FILES.includes(key)) return;
  e.respondWith((async () => {
    const cache = await caches.open(SHELL);
    try {
      const r = await fetch(e.request);
      if (r.ok) e.waitUntil(cache.put(key, r.clone()));
      return r;
    } catch(err) { return (await cache.match(key)) || Response.error(); }
  })());
});

self.addEventListener("push", e => {
  if (e.notification) return;  // iOS 18.4+ shows it by itself
  let n = {};
  try { n = e.data.json().notification || {}; } catch(err) {}
  // Always show something: iOS takes the subscription away from an app that receives in silence.
  e.waitUntil(self.registration.showNotification(n.title || "Договорились", {body: n.body || "Загляните в планер", icon: "/icon-192.png", lang: "ru"}));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  e.waitUntil((async () => {
    const open = (await self.clients.matchAll({type: "window", includeUncontrolled: true})).find(c => new URL(c.url).pathname === PAGE);
    return open ? open.focus() : self.clients.openWindow(PAGE);
  })());
});
