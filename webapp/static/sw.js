// Service worker. Two strategies:
//  - /api/*  : NETWORK-FIRST (data must be fresh; fall back to the offline store
//              / cache when the network is gone -- or, for a saved book, when it
//              hasn't answered within SLOW_NET_MS, since a dead wifi link hangs
//              long before it fails).
//  - shell   : STALE-WHILE-REVALIDATE (HTML/JS/CSS/icons) -- serve the cached copy
//              instantly so reloads are fast even on a slow/flaky connection, and
//              refresh the cache in the background for next time. (Use the in-app
//              "Check for updates" to jump straight to a new build.)
//
// Auth bypass:
//  - Cross-origin requests (gstatic.com, googleapis.com, firebaseapp.com, etc.)
//    are never intercepted.
//  - Firebase Hosting reserved endpoints (/__/*, including /__/auth/*) and
//    /api/auth/* are bypassed straight to the network.
//
// Offline books: the reader's "Save for offline" downloads a book's meta, page
// text, chapter flows and every image into IndexedDB (see offline.js). When the
// network fails (or a session cookie expires while offline), we rebuild those
// exact /api/* responses from IndexedDB here, so a saved book reads with zero
// reader-side offline logic.
importScripts("/static/offline-idb.js");

const CACHE = "storyteller-v37";   // bumped: latency logging (perf.js)
const SLOW_NET_MS = 4000;          // how long /api/* waits on the network before a saved copy wins

// Hosts whose endpoints must always bypass service worker interception.
const AUTH_BYPASS_HOSTS = [
  "gstatic.com",
  "googleapis.com",
  "firebaseapp.com",
  "accounts.google.com",
];

// The app shell, fetched at install time. Without this the cache only ever held
// what happened to be requested while a previous worker was already in control --
// and since activate() wipes every older cache, a version bump left the app with
// NOTHING cached until the next online visit. Going offline in that window got you
// the browser's "site can't be reached" page even with books saved in IndexedDB.
// Precaching makes the hub survive an update on its own; a saved book's own reader
// HTML is stored in IndexedDB by the download (offline.js), which is never wiped.
const SHELL = [
  "/",
  "/static/perf.js",
  "/static/auth.js",
  "/static/markup.js",
  "/static/offline-idb.js",
  "/static/offline.js",
  "/static/vocab.js",
  "/static/manifest.webmanifest",
  "/static/icon-192.png",
  "/static/icon-512.png",
];

// Last-resort page for a navigation we have neither cached nor saved, so an
// offline tap lands somewhere with a way back to the (precached) library.
const OFFLINE_PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Storyteller — offline</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
 background:#f4efe6;color:#2b2622;font-family:Georgia,'Times New Roman',serif;padding:24px}
div{max-width:340px;text-align:center}h1{font-size:1.4rem;margin:0 0 10px}
p{color:#9a8a70;font-family:system-ui,sans-serif;font-size:.95rem;line-height:1.45;margin:0 0 20px}
a{display:inline-block;background:#7a5c3e;color:#fff;text-decoration:none;font-family:system-ui,sans-serif;
 padding:12px 22px;border-radius:10px;font-weight:600}</style></head>
<body><div><h1>📴 You're offline</h1>
<p>This page isn't saved on this device. Books you saved for offline reading are still available.</p>
<a href="/">Go to your library</a></div></body></html>`;

// Fill the cache up front, skipping non-OK or redirected responses.
async function precache() {
  const c = await caches.open(CACHE);
  await Promise.all(SHELL.map(async (path) => {
    try {
      const res = await fetch(path, { cache: "reload", credentials: "same-origin" });
      if (res.ok && !res.redirected) await c.put(path, res);
    } catch (_) {}
  }));
}

self.addEventListener("install", (e) =>
  e.waitUntil(precache().then(() => self.skipWaiting(), () => self.skipWaiting())));
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));

function isAuthBypassUrl(url) {
  if (url.pathname.startsWith("/__/")) return true;
  if (url.pathname.startsWith("/api/auth/")) return true;
  const host = url.hostname.toLowerCase();
  for (const suffix of AUTH_BYPASS_HOSTS) {
    if (host === suffix || host.endsWith("." + suffix)) return true;
  }
  return false;
}

// Cache only successful, same-origin, non-redirected responses (never a 202
// "generating", never auth endpoints, never 401/403).
// The library listing is deliberately never cached: a stale copy served offline
// makes the hub render every book on the server as if it were readable, hiding
// the saved-books view and handing the user cards that die when tapped. Letting
// the request fail is what lets hub.html fall back to the offline library.
//
// Cache-busted requests are skipped too. `dl=` (the offline download), `r=`
// (image retry / manual refresh) are single-use by construction, so an entry
// stored under one can never be matched again -- caching them wastes quota.
function cacheable(req) {
  const u = new URL(req.url);
  if (u.pathname === "/api/books") return false;
  if (u.pathname.startsWith("/api/auth/") || u.pathname.startsWith("/__/")) return false;
  return !u.searchParams.has("dl") && !u.searchParams.has("r");
}

function maybeCache(req, res) {
  try {
    if (res && res.ok && !res.redirected && cacheable(req) &&
        new URL(res.url).origin === location.origin) {
      const copy = res.clone();
      caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
    }
  } catch (_) {}
  return res;
}

// Tell every open page that an /api request returned 401/403 so auth.js can
// refresh the __session cookie or raise the Sign-in / Not-authorized modal --
// especially important for <img> loads, which are not JS fetch() calls.
async function notifyAuthRequired(status) {
  try {
    const cs = await self.clients.matchAll({ includeUncontrolled: true, type: "window" });
    for (const c of cs) c.postMessage({ type: "auth-required", status });
  } catch (_) {}
}

// Rebuild a Response from the offline store, or null if this URL wasn't saved.
async function fromOffline(url) {
  try {
    const rec = await self.OfflineDB.getResponse(url.pathname);
    if (!rec) return null;
    return new Response(rec.body, {
      status: 200,
      headers: { "Content-Type": rec.type || "application/octet-stream", "X-Offline": "1" },
    });
  } catch (_) { return null; }
}

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (isAuthBypassUrl(url)) return;
  if (url.origin !== location.origin) return;

  if (url.pathname.startsWith("/api/")) {           // network-first
    e.respondWith((async () => {
      const net = apiFromNetwork(req, url);
      // Network-first is not network-only. "Offline" on a tablet is often a wifi
      // link that is up but dead (asleep, out of range, captive), where fetch
      // doesn't fail for a long time -- it just hangs. A saved book sat on that
      // for the whole wait before its own copy was consulted. Give the network a
      // short head start, then serve the saved copy if we hold one; the network
      // response, if it ever lands, still refreshes the cache.
      const slow = new Promise((r) => setTimeout(() => r(null), SLOW_NET_MS));
      const first = await Promise.race([net, slow]);
      if (first) return first;
      return (await fromOffline(url)) || net;
    })());
    return;
  }

  e.respondWith((async () => {                       // stale-while-revalidate
    const cached = await caches.match(req);
    const net = fetch(req).then((res) => maybeCache(req, res));
    if (cached) { net.catch(() => {}); return cached; }
    try {
      return await net;
    } catch (_) {
      // Nothing cached and no network. A saved book's reader HTML lives in the
      // offline store (put there by the download), so serve that; otherwise give
      // navigations a real page instead of resolving to undefined, which is what
      // turned an uncached offline tap into the browser's network-error screen.
      return (await fromOffline(url)) ||
        (req.mode === "navigate"
          ? new Response(OFFLINE_PAGE, { status: 200, headers: { "Content-Type": "text/html; charset=utf-8" } })
          : Response.error());
    }
  })());
});

// The /api/* network path: fresh from the server when it answers, the saved or
// cached copy when it can't. Never rejects.
async function apiFromNetwork(req, url) {
  try {
    const res = await fetch(req);
    // 401: missing/expired __session cookie or ID token. Notify open pages so
    // auth.js can silently resync __session (or show sign-in), while still
    // serving any saved IndexedDB copy so offline books keep reading.
    if (res.status === 401) {
      notifyAuthRequired(401);
      return (await fromOffline(url)) || res;
    }
    // 403: authenticated account is not authorized. Notify open pages and
    // return the 403 directly without masking it with cached data.
    if (res.status === 403) {
      notifyAuthRequired(403);
      return res;
    }
    // A 202 means "not drawn yet". If we have the page saved offline, prefer
    // the saved image over the placeholder so a bake-in-progress book still
    // shows its saved pictures.
    if (res.status === 202) return (await fromOffline(url)) || res;
    return maybeCache(req, res);
  } catch (_) {
    return (await fromOffline(url)) || (await caches.match(req)) || Response.error();
  }
}
