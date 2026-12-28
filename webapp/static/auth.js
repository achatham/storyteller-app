// Storyteller client-side authentication (Firebase Auth + __session cookie sync)
// and static-hosting route/template helpers.
//
// Deployed hosts (e.g. Firebase Hosting *.web.app):
//   - Dynamically loads Firebase Auth v12.4.0 ESM SDK (no bundler required).
//   - Gates /api/* fetches until initial auth state + getRedirectResult() resolve
//     so zero unauthenticated /api/* requests leave the browser.
//   - Keeps a 14-day HttpOnly __session cookie synced via POST /api/auth/session
//     so <img> tags and EPUB download links authenticate seamlessly.
//   - Patches window.fetch to attach Authorization: Bearer <idToken> on same-origin
//     /api/* calls, retrying once on 401 after a forced token refresh + __session resync.
//   - Renders a full-screen "Sign in with Google" modal when signed out, or a
//     "Not authorized" modal on 403 with Switch account / Sign out actions.
//   - Preserves offline reading (IndexedDB + Service Worker) when offline or when
//     Firebase SDK cannot be reached on a dead connection.
//
// Local development (localhost / 127.0.0.1 / ::1):
//   - Bypasses Firebase Auth automatically unless ?auth=firebase is in the URL.
(function () {
  "use strict";

  const FIREBASE_CONFIG = {
    apiKey: "AIzaSyCfU1udbaF5C2H7-lzvVY4V32pWgCK6cLk",
    authDomain: "storyteller-294.firebaseapp.com",
    projectId: "storyteller-294",
    storageBucket: "storyteller-294.firebasestorage.app",
    messagingSenderId: "212956579529",
    appId: "1:212956579529:web:fac90a0176c36de73baf18",
  };
  const FIREBASE_SDK_VER = "12.4.0";
  const SDK_LOAD_TIMEOUT_MS = 8000;
  const SESSION_RESYNC_MS = 12 * 60 * 60 * 1000; // refresh __session on resume after 12h

  // ---- Static route & template helpers (also supports server.py substitution) ----
  function parseBookId(injected) {
    if (injected != null) {
      const s = String(injected).trim();
      if (/^\d+$/.test(s)) return Number(s);
    }
    const m = location.pathname.match(/^\/(?:book|read|settings|roster|debug)\/(\d+)(?:\/|$)/);
    if (m) return Number(m[1]);
    try {
      const qs = new URLSearchParams(location.search);
      const q = qs.get("book") || qs.get("id");
      if (q && /^\d+$/.test(q)) return Number(q);
    } catch (_) {}
    return null;
  }

  function parsePage(injected, defaultVal) {
    if (defaultVal === undefined) defaultVal = -1;
    if (injected != null) {
      const s = String(injected).trim();
      if (/^\d+$/.test(s)) return Number(s);
    }
    const m = location.pathname.match(/^\/(?:read|debug|book)\/\d+\/(\d+)(?:\/|$)/);
    if (m) return Number(m[1]);
    try {
      const qs = new URLSearchParams(location.search);
      const q = qs.get("page");
      if (q !== null && /^\d+$/.test(q)) return Number(q);
    } catch (_) {}
    return defaultVal;
  }

  function parseBuild(injected) {
    if (injected != null) {
      const s = String(injected).trim();
      if (s && !/^__[A-Z_]+__$/.test(s)) return s;
    }
    return "";
  }

  const StoryRoute = {
    bookId: parseBookId,
    page: parsePage,
    buildId: parseBuild,
  };
  window.StoryRoute = StoryRoute;

  // ---- Environment detection ----
  function isLocalHost() {
    const h = (location.hostname || "").toLowerCase();
    return h === "localhost" || h === "127.0.0.1" || h === "::1" || h === "[::1]";
  }

  function forceFirebaseAuth() {
    try {
      return new URLSearchParams(location.search).get("auth") === "firebase";
    } catch (_) {
      return false;
    }
  }

  const USE_FIREBASE = !isLocalHost() || forceFirebaseAuth();
  const rawFetch = window.fetch.bind(window);

  // ---- State ----
  // state: "bypass" | "booting" | "signed_in" | "signed_out" | "forbidden" | "offline_bypass"
  let state = USE_FIREBASE ? "booting" : "bypass";
  let fbMod = null;
  let fbAuth = null;
  let currentUser = null;
  let currentEmail = null;
  let lastSyncedToken = null;
  let lastSyncedAt = 0;
  let syncInFlight = null;
  let lastError = "";
  let busySignIn = false;

  // Modal state: null | "signed_out" | "forbidden" | "offline"
  let modalMode = null;
  let modalEl = null;

  // Waiters
  let bootPromise = null;
  let sdkPromise = null;
  let authWaiters = [];
  const listeners = new Set();

  function snapshot() {
    return {
      state,
      email: currentEmail,
      mode: USE_FIREBASE ? "firebase" : "bypass",
    };
  }

  function notifyListeners() {
    const snap = snapshot();
    updateAccountBar(snap);
    for (const fn of listeners) {
      try { fn(snap); } catch (_) {}
    }
  }

  function resolveAuthWaiters() {
    const list = authWaiters;
    authWaiters = [];
    for (const w of list) w.resolve();
  }

  function setState(next, opts) {
    opts = opts || {};
    state = next;
    if (opts.email !== undefined) currentEmail = opts.email;
    if (next === "signed_in" || next === "bypass" || next === "offline_bypass") {
      if (modalMode === "signed_out" || modalMode === "forbidden") hideModal();
      resolveAuthWaiters();
    } else if (next === "signed_out") {
      showModal("signed_out");
    } else if (next === "forbidden") {
      showModal("forbidden");
    }
    notifyListeners();
  }

  // ---- Utilities ----
  function esc(s) {
    return String(s ?? "").replace(/[&<>"]/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]
    ));
  }

  function withTimeout(promise, ms) {
    let timer;
    return Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("timeout")), ms);
      }),
    ]).finally(() => clearTimeout(timer));
  }

  function friendlyError(err) {
    const code = (err && err.code) || "";
    if (code === "auth/popup-closed-by-user" || code === "auth/cancelled-popup-request") {
      return "Sign-in window was closed. Tap Sign in with Google to try again.";
    }
    if (code === "auth/network-request-failed") {
      return "Network error while signing in. Check your connection and try again.";
    }
    if (code === "auth/unauthorized-domain") {
      return "This domain is not authorized for Firebase sign-in yet.";
    }
    if (code === "auth/popup-blocked") {
      return "Popup was blocked — redirecting to Google sign-in…";
    }
    return (err && err.message) ? String(err.message) : "Couldn’t complete sign-in. Please try again.";
  }

  // ---- Account bar (optional header sign-out slot in hub.html / settings.html) ----
  function updateAccountBar(snap) {
    const bar = document.getElementById("auth-bar");
    if (!bar) return;
    if (snap.mode !== "firebase" || snap.state !== "signed_in") {
      bar.hidden = true;
      return;
    }
    const emailEl = document.getElementById("auth-email");
    if (emailEl) emailEl.textContent = snap.email || "";
    const outEl = document.getElementById("auth-signout");
    if (outEl && !outEl.dataset.authBound) {
      outEl.dataset.authBound = "1";
      outEl.addEventListener("click", (e) => {
        e.preventDefault();
        signOutUser();
      });
    }
    bar.hidden = false;
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => updateAccountBar(snapshot()), { once: true });
  }

  // ---- Full-screen Auth / Offline Modal ----
  function injectStyle() {
    if (document.getElementById("auth-overlay-style")) return;
    const s = document.createElement("style");
    s.id = "auth-overlay-style";
    s.textContent =
      "#auth-overlay{position:fixed;inset:0;z-index:2147483647;display:flex;" +
      "align-items:center;justify-content:center;padding:24px;" +
      "background:rgba(43,38,34,.58);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);" +
      "font-family:system-ui,-apple-system,sans-serif}" +
      "#auth-overlay .auth-card{background:var(--panel,#fffdf8);color:var(--ink,#2b2622);" +
      "border:1px solid var(--line,#e0d4bd);max-width:370px;width:100%;padding:28px 24px;" +
      "border-radius:16px;text-align:center;box-shadow:0 18px 50px rgba(0,0,0,.3)}" +
      "#auth-overlay .auth-title{font-family:Georgia,'Times New Roman',serif;" +
      "font-size:1.3rem;font-weight:700;margin:0 0 8px}" +
      "#auth-overlay .auth-msg{color:var(--muted,#7c6d56);font-size:.94rem;" +
      "line-height:1.45;margin:0 0 18px;word-break:break-word}" +
      "#auth-overlay .auth-email{font-weight:600;color:var(--ink,#2b2622)}" +
      "#auth-overlay .auth-err{color:#9b3d2e;background:#fbf1ec;border:1px solid #e3c0b0;" +
      "border-radius:9px;padding:8px 10px;font-size:.82rem;line-height:1.35;margin:0 0 14px}" +
      "#auth-overlay .auth-btn{display:flex;align-items:center;justify-content:center;gap:10px;" +
      "width:100%;box-sizing:border-box;background:var(--accent,#7a5c3e);color:#fff;border:0;" +
      "border-radius:10px;padding:12px 18px;font-size:.98rem;font-weight:600;cursor:pointer}" +
      "#auth-overlay .auth-btn:disabled{opacity:.65;cursor:default}" +
      "#auth-overlay .auth-btn.secondary{background:var(--bg,#f4efe6);color:var(--ink,#2b2622);" +
      "border:1px solid var(--line,#e0d4bd);margin-top:10px;font-weight:500}";
    document.head.appendChild(s);
  }

  const GOOGLE_SVG =
    '<svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true">' +
    '<path fill="#fff" d="M17.64 9.2c0-.64-.06-1.25-.16-1.84H9v3.48h4.84a4.14 4.14 0 0 1-1.8 2.72v2.26h2.92a8.78 8.78 0 0 0 2.68-6.62z"/>' +
    '<path fill="#fff" d="M9 18c2.43 0 4.47-.8 5.96-2.18l-2.92-2.26c-.8.54-1.84.86-3.04.86-2.34 0-4.32-1.58-5.03-3.71H.96v2.33A9 9 0 0 0 9 18z"/>' +
    '<path fill="#fff" d="M3.97 10.71A5.41 5.41 0 0 1 3.69 9c0-.59.1-1.17.28-1.71V4.96H.96A9 9 0 0 0 0 9c0 1.45.35 2.83.96 4.04l3.01-2.33z"/>' +
    '<path fill="#fff" d="M9 3.58c1.32 0 2.51.45 3.44 1.35l2.58-2.59C13.46.89 11.43 0 9 0A9 9 0 0 0 .96 4.96l3.01 2.33C4.68 5.16 6.66 3.58 9 3.58z"/>' +
    "</svg>";

  function hideModal() {
    modalMode = null;
    if (modalEl) {
      modalEl.remove();
      modalEl = null;
    }
  }

  function showModal(mode) {
    // Never overwrite an active auth modal with an offline error modal.
    if (mode === "offline" && (modalMode === "signed_out" || modalMode === "forbidden")) {
      return;
    }
    modalMode = mode;
    if (!document.body) {
      document.addEventListener("DOMContentLoaded", () => {
        if (modalMode === mode) showModal(mode);
      }, { once: true });
      return;
    }
    injectStyle();
    if (!modalEl) {
      modalEl = document.createElement("div");
      modalEl.id = "auth-overlay";
      modalEl.setAttribute("role", "dialog");
      modalEl.setAttribute("aria-modal", "true");
      document.body.appendChild(modalEl);
    }

    const errHtml = lastError ? '<p class="auth-err">' + esc(lastError) + "</p>" : "";

    if (mode === "signed_out") {
      modalEl.innerHTML =
        '<div class="auth-card">' +
          '<p class="auth-title">📖 Sign in to Storyteller</p>' +
          '<p class="auth-msg">Sign in with an authorized Google account to open your library.</p>' +
          errHtml +
          '<button class="auth-btn" id="auth-signin" type="button"' + (busySignIn ? " disabled" : "") + ">" +
            GOOGLE_SVG + "<span>" + (busySignIn ? "Signing in…" : "Sign in with Google") + "</span>" +
          "</button>" +
        "</div>";
      modalEl.querySelector("#auth-signin").onclick = () => { signIn(); };
    } else if (mode === "forbidden") {
      const who = currentEmail
        ? 'Signed in as <span class="auth-email">' + esc(currentEmail) + "</span>, which isn’t authorized for this library."
        : "This Google account isn’t authorized for this library.";
      modalEl.innerHTML =
        '<div class="auth-card">' +
          '<p class="auth-title">Not authorized</p>' +
          '<p class="auth-msg">' + who + "</p>" +
          errHtml +
          '<button class="auth-btn" id="auth-switch" type="button"' + (busySignIn ? " disabled" : "") + ">" +
            (busySignIn ? "Switching account…" : "Switch account") +
          "</button>" +
          '<button class="auth-btn secondary" id="auth-logout" type="button">Sign out</button>' +
        "</div>";
      // Call signIn() directly on click so the user gesture is preserved for signInWithPopup.
      modalEl.querySelector("#auth-switch").onclick = () => { signIn(); };
      modalEl.querySelector("#auth-logout").onclick = () => { signOutUser({ noReload: true }); };
    } else {
      modalEl.innerHTML =
        '<div class="auth-card">' +
          '<p class="auth-title">Couldn’t reach the server</p>' +
          '<p class="auth-msg">Check your connection and try again.</p>' +
          '<button class="auth-btn" id="auth-retry" type="button">Retry</button>' +
        "</div>";
      modalEl.querySelector("#auth-retry").onclick = () => { location.reload(); };
    }
  }

  // ---- Firebase SDK loading & __session sync ----
  function loadFirebaseSdk() {
    if (sdkPromise) return sdkPromise;
    sdkPromise = withTimeout(
      Promise.all([
        import("https://www.gstatic.com/firebasejs/" + FIREBASE_SDK_VER + "/firebase-app.js"),
        import("https://www.gstatic.com/firebasejs/" + FIREBASE_SDK_VER + "/firebase-auth.js"),
      ]),
      SDK_LOAD_TIMEOUT_MS
    ).then(([appMod, authMod]) => {
      fbMod = authMod;
      const app = appMod.getApps().length
        ? appMod.getApps()[0]
        : appMod.initializeApp(FIREBASE_CONFIG);
      fbAuth = authMod.getAuth(app);
      return { appMod, authMod, auth: fbAuth };
    }).catch((err) => {
      sdkPromise = null;
      throw err;
    });
    return sdkPromise;
  }

  async function syncSession(user, forceRefresh) {
    if (!user) return { ok: false, status: 401 };
    if (syncInFlight && !forceRefresh) return syncInFlight;

    const task = (async () => {
      let token;
      try {
        token = await user.getIdToken(!!forceRefresh);
      } catch (err) {
        return { ok: false, status: 0, error: err };
      }
      if (!forceRefresh && token === lastSyncedToken && (Date.now() - lastSyncedAt) < SESSION_RESYNC_MS) {
        return { ok: true, status: 200, token };
      }
      try {
        let res = await rawFetch("/api/auth/session", {
          method: "POST",
          credentials: "same-origin",
          headers: { Authorization: "Bearer " + token },
        });
        if (res.status === 401 && !forceRefresh) {
          token = await user.getIdToken(true);
          res = await rawFetch("/api/auth/session", {
            method: "POST",
            credentials: "same-origin",
            headers: { Authorization: "Bearer " + token },
          });
        }
        if (res.ok) {
          lastSyncedToken = token;
          lastSyncedAt = Date.now();
          writeSyncedSession(user.uid);
          return { ok: true, status: res.status, token };
        }
        if (res.status === 401 || res.status === 403) {
          clearSyncedSession();
        }
        let body = null;
        try { body = await res.clone().json(); } catch (_) {}
        return { ok: false, status: res.status, body, res };
      } catch (err) {
        return { ok: false, status: 0, error: err };
      }
    })();

    syncInFlight = task;
    try {
      return await task;
    } finally {
      if (syncInFlight === task) syncInFlight = null;
    }
  }

  const SESSION_SYNC_KEY = "auth:session_synced";
  const REDIRECT_PENDING_KEY = "auth:redirect_pending";

  function readSyncedSession(uid) {
    try {
      const raw = localStorage.getItem(SESSION_SYNC_KEY);
      if (!raw) return false;
      const rec = JSON.parse(raw);
      return !!(rec && rec.uid === uid && (Date.now() - (rec.at || 0)) < SESSION_RESYNC_MS);
    } catch (_) {
      return false;
    }
  }

  function hasFreshSyncedSession() {
    try {
      const raw = localStorage.getItem(SESSION_SYNC_KEY);
      if (!raw) return false;
      const rec = JSON.parse(raw);
      return !!(rec && rec.uid && (Date.now() - (rec.at || 0)) < SESSION_RESYNC_MS);
    } catch (_) {
      return false;
    }
  }

  function writeSyncedSession(uid) {
    try {
      localStorage.setItem(SESSION_SYNC_KEY, JSON.stringify({ uid, at: Date.now() }));
    } catch (_) {}
  }

  function clearSyncedSession() {
    try { localStorage.removeItem(SESSION_SYNC_KEY); } catch (_) {}
  }

  function isRedirectPending() {
    try { return sessionStorage.getItem(REDIRECT_PENDING_KEY) === "1"; } catch (_) { return false; }
  }

  function setRedirectPending(on) {
    try {
      if (on) sessionStorage.setItem(REDIRECT_PENDING_KEY, "1");
      else sessionStorage.removeItem(REDIRECT_PENDING_KEY);
    } catch (_) {}
  }

  function _pNow() {
    return (typeof performance !== "undefined" && performance.now) ? performance.now() : Date.now();
  }
  function _pSpan(name, t0) {
    if (window.StoryPerf) window.StoryPerf.span(name, _pNow() - t0);
  }
  function _pMark(name) {
    if (window.StoryPerf) window.StoryPerf.mark(name);
  }

  let userSeq = 0;
  async function handleUserChange(user) {
    const seq = ++userSeq;
    currentUser = user || null;
    currentEmail = (user && user.email) || null;

    if (!user) {
      lastSyncedToken = null;
      lastSyncedAt = 0;
      clearSyncedSession();
      if (navigator.onLine === false) {
        setState("offline_bypass", { email: null });
      } else {
        setState("signed_out", { email: null });
      }
      return;
    }

    // Fast path: if this same user already synced __session recently in another
    // page/tab, unblock /api/* fetches immediately (they carry Authorization: Bearer
    // and the existing HttpOnly __session cookie; 401 retry re-syncs if ever stale).
    if (readSyncedSession(user.uid)) {
      lastError = "";
      lastSyncedAt = Date.now();
      if (window.StoryPerf) window.StoryPerf.meta("auth_session_cached", true);
      _pMark("auth_ready");
      setState("signed_in", { email: user.email || currentEmail });
      return;
    }

    const tSync = _pNow();
    const synced = await syncSession(user, false);
    _pSpan("auth_session_sync_ms", tSync);
    if (seq !== userSeq) return; // superseded by a newer auth event

    if (synced.ok) {
      lastError = "";
      writeSyncedSession(user.uid);
      _pMark("auth_ready");
      setState("signed_in", { email: user.email || currentEmail });
    } else if (synced.status === 403) {
      clearSyncedSession();
      const email = (synced.body && synced.body.email) || user.email || currentEmail;
      lastError = "";
      setState("forbidden", { email });
    } else if (synced.status === 0) {
      // Network unreachable while we hold a persisted Firebase user: allow SW/IndexedDB offline reading.
      _pMark("auth_ready");
      setState("offline_bypass", { email: user.email || currentEmail });
    } else {
      clearSyncedSession();
      lastError = "";
      setState("signed_out", { email: null });
    }
  }

  function ensureBoot() {
    if (!USE_FIREBASE) {
      _pMark("auth_ready");
      return Promise.resolve(snapshot());
    }
    if (bootPromise) return bootPromise;

    bootPromise = (async () => {
      const tBoot = _pNow();
      if (navigator.onLine === false) {
        _pMark("auth_ready");
        setState("offline_bypass");
        return snapshot();
      }
      try {
        const tSdk = _pNow();
        const { authMod, auth } = await loadFirebaseSdk();
        _pSpan("auth_sdk_ms", tSdk);

        // Only check getRedirectResult() when this session actually started a redirect sign-in.
        if (isRedirectPending()) {
          const tRedir = _pNow();
          try {
            await withTimeout(authMod.getRedirectResult(auth), SDK_LOAD_TIMEOUT_MS);
          } catch (err) {
            if (err && err.code && err.code !== "auth/no-auth-event") {
              lastError = friendlyError(err);
            }
          } finally {
            setRedirectPending(false);
          }
          _pSpan("auth_redirect_ms", tRedir);
        } else if (window.StoryPerf) {
          window.StoryPerf.meta("auth_redirect_skipped", true);
        }

        if (typeof auth.authStateReady === "function") {
          const tState = _pNow();
          await withTimeout(auth.authStateReady(), SDK_LOAD_TIMEOUT_MS);
          _pSpan("auth_state_ready_ms", tState);
        }

        await new Promise((resolve) => {
          let settled = false;
          authMod.onIdTokenChanged(auth, async (user) => {
            await handleUserChange(user);
            if (!settled) {
              settled = true;
              resolve();
            }
          });
        });
        _pSpan("auth_boot_ms", tBoot);
      } catch (err) {
        if (!fbAuth) {
          // Offline or dead Wi-Fi prevented loading Firebase SDK: let SW / IndexedDB handle offline books.
          _pMark("auth_ready");
          setState("offline_bypass");
        } else {
          lastError = friendlyError(err);
          setState("signed_out");
        }
      }
      return snapshot();
    })();

    return bootPromise;
  }

  // ---- Interactive Sign-In (popup with automatic redirect fallback) & Sign-Out ----
  const REDIRECT_FALLBACK_CODES = new Set([
    "auth/popup-blocked",
    "auth/operation-not-supported-in-this-environment",
    "auth/web-storage-unsupported",
    "auth/internal-error",
  ]);

  async function signIn() {
    if (!USE_FIREBASE || busySignIn) return;
    busySignIn = true;
    lastError = "";
    if (modalMode) showModal(modalMode);

    try {
      // Keep signInWithPopup synchronous with the click gesture when the SDK is
      // already loaded so Safari does not treat it as an unprompted popup.
      let authMod = fbMod;
      let auth = fbAuth;
      if (!authMod || !auth) {
        const loaded = await loadFirebaseSdk();
        authMod = loaded.authMod;
        auth = loaded.auth;
      }
      const provider = new authMod.GoogleAuthProvider();
      provider.setCustomParameters({ prompt: "select_account" });

      try {
        const cred = await authMod.signInWithPopup(auth, provider);
        if (cred && cred.user) {
          await handleUserChange(cred.user);
        }
      } catch (err) {
        const code = (err && err.code) || "";
        if (REDIRECT_FALLBACK_CODES.has(code)) {
          lastError = "";
          setRedirectPending(true);
          await authMod.signInWithRedirect(auth, provider);
          return;
        }
        lastError = friendlyError(err);
        if (modalMode) showModal(modalMode);
      }
    } catch (err) {
      lastError = friendlyError(err);
      showModal("signed_out");
    } finally {
      busySignIn = false;
      if (modalMode === "signed_out" || modalMode === "forbidden") {
        showModal(modalMode);
      }
    }
  }

  async function signOutUser(opts) {
    opts = opts || {};
    currentUser = null;
    currentEmail = null;
    lastSyncedToken = null;
    lastSyncedAt = 0;
    lastError = "";
    clearSyncedSession();

    try {
      await rawFetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
    } catch (_) {}

    if (fbAuth && fbMod && fbMod.signOut) {
      try { await fbMod.signOut(fbAuth); } catch (_) {}
    }

    if (!opts.silent) {
      setState("signed_out", { email: null });
      if (!opts.noReload) location.reload();
    }
  }

  async function getToken(forceRefresh) {
    if (!USE_FIREBASE) return null;
    await ensureBoot();
    if (!currentUser) return null;
    try {
      return await currentUser.getIdToken(!!forceRefresh);
    } catch (_) {
      return null;
    }
  }

  // Wait until initial auth state resolves AND (if online) the user is signed in.
  // Never fires unauthenticated /api/* calls while signed out or forbidden.
  async function waitForApiAuth(signal) {
    await ensureBoot();
    if (state === "bypass" || state === "signed_in" || state === "offline_bypass") {
      return;
    }
    if (signal && signal.aborted) {
      throw new DOMException("aborted", "AbortError");
    }
    await new Promise((resolve, reject) => {
      const entry = { resolve };
      authWaiters.push(entry);
      if (signal) {
        signal.addEventListener("abort", () => {
          const i = authWaiters.indexOf(entry);
          if (i >= 0) authWaiters.splice(i, 1);
          reject(new DOMException("aborted", "AbortError"));
        }, { once: true });
      }
    });
  }

  // ---- Authenticated window.fetch wrapper ----
  function resolveUrl(input) {
    try {
      const raw = typeof input === "string" ? input : (input && input.url) || "";
      return new URL(raw, location.href);
    } catch (_) {
      return null;
    }
  }

  function isProtectedApi(url) {
    if (!url || url.origin !== location.origin) return false;
    if (!url.pathname.startsWith("/api/")) return false;
    if (url.pathname === "/api/health") return false;
    if (url.pathname === "/api/auth/session" || url.pathname === "/api/auth/logout") return false;
    return true;
  }

  function buildAuthorizedArgs(input, init, token) {
    const opts = Object.assign({}, init || {});
    if (!opts.credentials) opts.credentials = "same-origin";
    const headers = new Headers(
      (init && init.headers) ||
      (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined)
    );
    if (token && !headers.has("Authorization")) {
      headers.set("Authorization", "Bearer " + token);
    }
    opts.headers = headers;
    return [input, opts];
  }

  async function inspectForbidden(res) {
    let email = currentEmail;
    try {
      const body = await res.clone().json();
      if (body && body.email) email = body.email;
    } catch (_) {}
    setState("forbidden", { email });
  }

  async function authFetch(input, init) {
    const url = resolveUrl(input);
    if (!USE_FIREBASE || !isProtectedApi(url)) {
      return rawFetch(input, init);
    }

    const usedCookieFastPath = state === "booting" && hasFreshSyncedSession();
    if (usedCookieFastPath) {
      if (window.StoryPerf) window.StoryPerf.meta("auth_cookie_fastpath", true);
    } else {
      await waitForApiAuth(init && init.signal);
    }

    const isReq = typeof Request !== "undefined" && input instanceof Request;
    const retryInput = isReq ? input.clone() : input;

    const token = (!usedCookieFastPath && currentUser) ? await getToken(false) : null;
    const [req1, opts1] = buildAuthorizedArgs(input, init, token);
    let res = await rawFetch(req1, opts1);

    if (res.status === 401) {
      clearSyncedSession();
      if (usedCookieFastPath) {
        await waitForApiAuth(init && init.signal);
      }
      if (currentUser) {
        const synced = await syncSession(currentUser, true);
        if (synced.status === 403) {
          const email = (synced.body && synced.body.email) || currentEmail;
          setState("forbidden", { email });
          return synced.res || res;
        }
        if (synced.ok && synced.token) {
          const [req2, opts2] = buildAuthorizedArgs(retryInput, init, synced.token);
          res = await rawFetch(req2, opts2);
          if (res.status === 401) setState("signed_out", { email: null });
          else if (res.status === 403) await inspectForbidden(res);
          return res;
        }
        if (synced.status !== 0) {
          setState("signed_out", { email: null });
        }
      } else {
        // Came back online after offline_bypass: boot Firebase & prompt sign-in.
        if (!fbAuth) {
          bootPromise = null;
          ensureBoot();
        } else {
          setState("signed_out", { email: null });
        }
      }
      return res;
    }

    if (res.status === 403) {
      await inspectForbidden(res);
    }

    return res;
  }

  if (USE_FIREBASE) {
    window.fetch = authFetch;
    // Start resolving auth immediately as soon as auth.js loads.
    ensureBoot();
  }

  // ---- Service Worker 401/403 notifications (for <img> loads, etc.) ----
  try {
    navigator.serviceWorker?.addEventListener("message", async (e) => {
      if (!USE_FIREBASE || !e.data || e.data.type !== "auth-required") return;
      if (e.data.status === 403) {
        setState("forbidden");
        return;
      }
      if (e.data.status === 401) {
        await ensureBoot();
        if (currentUser) {
          const synced = await syncSession(currentUser, true);
          if (synced.status === 403) {
            setState("forbidden", { email: (synced.body && synced.body.email) || currentEmail });
          } else if (!synced.ok && synced.status !== 0) {
            setState("signed_out", { email: null });
          }
        } else if (navigator.onLine !== false) {
          if (!fbAuth) {
            bootPromise = null;
            ensureBoot();
          } else {
            setState("signed_out", { email: null });
          }
        }
      }
    });
  } catch (_) {}

  // Keep __session fresh when resuming an installed PWA, and recover after offline boot.
  document.addEventListener("visibilitychange", () => {
    if (!USE_FIREBASE || document.visibilityState !== "visible") return;
    if (state === "offline_bypass" && navigator.onLine !== false && !fbAuth) {
      bootPromise = null;
      ensureBoot();
    } else if (currentUser && (Date.now() - lastSyncedAt) > SESSION_RESYNC_MS) {
      syncSession(currentUser, true);
    }
  });

  window.addEventListener("online", () => {
    if (USE_FIREBASE && state === "offline_bypass" && !fbAuth) {
      bootPromise = null;
      ensureBoot();
    }
  });

  // ---- Public API ----
  window.Auth = {
    route: StoryRoute,
    ready: ensureBoot,
    fetch: window.fetch,
    getToken,
    signIn,
    signOut: () => signOutUser(),
    state: snapshot,
    isBlocking: () => state === "signed_out" || state === "forbidden",
    onStateChange: (fn) => {
      if (typeof fn === "function") {
        listeners.add(fn);
        try { fn(snapshot()); } catch (_) {}
      }
      return () => listeners.delete(fn);
    },
    // Check a fetch Response for auth rejection (401/403) and ensure the modal is up.
    bounced: function (r) {
      if (!r) return false;
      if (r.status === 401) {
        if (USE_FIREBASE) setState("signed_out", { email: null });
        else showModal("offline");
        return true;
      }
      if (r.status === 403) {
        if (USE_FIREBASE) inspectForbidden(r);
        else showModal("offline");
        return true;
      }
      return false;
    },
    // Surface connectivity failure overlay (no-op if an auth modal is already shown).
    fail: function (opts) {
      opts = opts || {};
      if (state === "signed_out" || state === "forbidden") return;
      showModal(opts.offline ? "offline" : (USE_FIREBASE ? "signed_out" : "offline"));
    },
  };
})();
