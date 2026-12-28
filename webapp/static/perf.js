// Lightweight client-side latency tracking for app open and book open flows.
//
// Records milestones relative to navigation start (performance.now()), logs a
// readable summary to the browser console, and sends one best-effort JSON beacon
// to POST /api/perf so mobile/iPad timings appear in Cloud Run / server logs.
(function () {
  "use strict";

  const now = () =>
    (typeof performance !== "undefined" && performance.now)
      ? Math.round(performance.now() * 10) / 10
      : Date.now();

  let active = null;

  function parseServerTiming(res) {
    try {
      const hdr = res && res.headers && res.headers.get("Server-Timing");
      if (!hdr) return null;
      const out = { spans: {}, cold_start: false };
      for (const part of hdr.split(",")) {
        const seg = part.trim();
        if (!seg) continue;
        const [name, ...params] = seg.split(";").map((s) => s.trim());
        if (name === "cold_start") {
          out.cold_start = true;
          continue;
        }
        for (const p of params) {
          if (p.startsWith("dur=")) {
            const v = parseFloat(p.slice(4));
            if (isFinite(v)) out.spans[name] = Math.round(v * 10) / 10;
          }
        }
      }
      return out;
    } catch (_) {
      return null;
    }
  }

  function navMeta() {
    const out = {};
    try {
      const nav = performance.getEntriesByType && performance.getEntriesByType("navigation")[0];
      if (nav) {
        if (nav.type) out.nav_type = nav.type;
        if (isFinite(nav.responseEnd)) out.doc_ms = Math.round(nav.responseEnd * 10) / 10;
        if (isFinite(nav.domInteractive)) out.dom_interactive_ms = Math.round(nav.domInteractive * 10) / 10;
        if (nav.transferSize === 0 && nav.decodedBodySize > 0) out.doc_cached = true;
      }
    } catch (_) {}
    return out;
  }

  function start(flow, opts) {
    opts = opts || {};
    active = {
      flow: String(flow || "unknown"),
      book_id: (typeof opts.bookId === "number" && isFinite(opts.bookId)) ? opts.bookId : undefined,
      marks: {},
      spans: {},
      meta: Object.assign(navMeta(), opts.meta || {}),
      flushed: false,
      timer: null,
    };
    mark("perf_start");
    return active;
  }

  function mark(name, value) {
    if (!active) return;
    const t = typeof value === "number" ? Math.round(value * 10) / 10 : now();
    if (active.marks[name] === undefined) {
      active.marks[name] = t;
      try {
        if (typeof performance !== "undefined" && performance.mark) {
          performance.mark("story:" + active.flow + ":" + name);
        }
      } catch (_) {}
    }
    return t;
  }

  function span(name, durMs) {
    if (!active || typeof durMs !== "number" || !isFinite(durMs)) return;
    active.spans[name] = Math.round(durMs * 10) / 10;
  }

  function meta(key, value) {
    if (!active) return;
    active.meta[key] = value;
  }

  function recordServerTiming(prefix, res) {
    if (!active) return;
    const st = parseServerTiming(res);
    if (!st) return;
    if (st.cold_start) active.meta.cold_start = true;
    if (st.spans.total !== undefined) {
      span("srv_" + prefix, st.spans.total);
    }
    if (st.spans.auth !== undefined && active.spans.srv_auth === undefined) {
      span("srv_auth", st.spans.auth);
    }
  }

  function scheduleFlush(delayMs) {
    if (!active || active.flushed || active.timer) return;
    active.timer = setTimeout(() => flush("timeout"), delayMs || 5000);
  }

  function flush(reason) {
    if (!active || active.flushed) return;
    active.flushed = true;
    if (active.timer) {
      clearTimeout(active.timer);
      active.timer = null;
    }
    const total = now();
    if (reason) active.meta.flush_reason = reason;
    const payload = {
      flow: active.flow,
      total_ms: total,
      marks: active.marks,
      spans: active.spans,
      meta: active.meta,
    };
    if (active.book_id !== undefined) payload.book_id = active.book_id;
    try {
      console.info("[perf]", active.flow, payload);
    } catch (_) {}
    try {
      if (navigator.onLine === false) return;
      if (window.Auth && typeof window.Auth.isBlocking === "function" && window.Auth.isBlocking()) {
        return;
      }
      const body = JSON.stringify(payload);
      // Use keepalive fetch so auth.js attaches Authorization header when needed
      // and the beacon survives page navigation.
      fetch("/api/perf", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: true,
        credentials: "same-origin",
      }).catch(() => {});
    } catch (_) {}
  }

  window.StoryPerf = {
    now,
    start,
    mark,
    span,
    meta,
    recordServerTiming,
    scheduleFlush,
    flush,
  };
})();
