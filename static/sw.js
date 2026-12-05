// Rollback service worker: makes the app installable and lets Home open without signal.
// Trips logged offline are queued by the page itself (see base.html) and sent when the phone is back online.
const CACHE = "rollback-v1";
const PRECACHE = ["/offline", "/static/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
  );
  self.clients.claim();
});

function cacheFirst(request) {
  return caches.match(request).then(
    (hit) =>
      hit ||
      fetch(request).then((res) => {
        if (res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(request, copy));
        }
        return res;
      })
  );
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);

  if (url.origin !== self.location.origin) {
    if (url.hostname === "unpkg.com") event.respondWith(cacheFirst(req)); // the map library
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(cacheFirst(req));
    return;
  }
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          // Keep the latest Home page so the app opens offline (cleared when you log out).
          if (url.pathname === "/" && res.ok && !res.redirected) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put("/", copy));
          }
          return res;
        })
        .catch(() =>
          (url.pathname === "/" ? caches.match("/") : Promise.resolve(undefined)).then(
            (hit) => hit || caches.match("/offline")
          )
        )
    );
  }
});
