"""Lightweight latency instrumentation for request timing and client beacons.

Logs single-line JSON records to stdout (parsed directly as jsonPayload by Cloud
Logging and readable locally) and formats RFC Server-Timing headers so both
DevTools and client-side JS can inspect server breakdowns.

Toggle with STORY_PERF_LOG=0 to disable emission.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import json
import os
import re
import time
from typing import Any, Callable

_current_timer: contextvars.ContextVar["RequestTimer | None"] = contextvars.ContextVar(
    "storyteller_perf_timer", default=None
)
_seen_first_request = False
_SAFE_TOKEN = re.compile(r"[^a-zA-Z0-9_-]+")
_sink: Callable[[dict[str, Any]], None] | None = None
_executor: concurrent.futures.ThreadPoolExecutor | None = None


def enabled() -> bool:
    return os.environ.get("STORY_PERF_LOG", "1").strip().lower() not in ("0", "false", "no", "off")


def set_sink(fn: Callable[[dict[str, Any]], None] | None) -> None:
    """Register a background persistence sink (e.g. Firestore write_perf_log)."""
    global _sink, _executor
    _sink = fn
    if fn is not None and _executor is None:
        _executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="perf-sink"
        )


def _run_sink(fn: Callable[[dict[str, Any]], None], record: dict[str, Any]) -> None:
    try:
        fn(record)
    except Exception:  # noqa: BLE001 -- perf logging must never disrupt traffic
        pass


def claim_cold_start() -> bool:
    global _seen_first_request
    if not _seen_first_request:
        _seen_first_request = True
        return True
    return False


class RequestTimer:
    """Collects named millisecond spans and metadata for a single HTTP request."""

    __slots__ = ("t0", "spans", "counts", "meta", "cold_start")

    def __init__(self, cold_start: bool = False):
        self.t0 = time.perf_counter()
        self.spans: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self.meta: dict[str, Any] = {}
        self.cold_start = cold_start

    def add_span(self, name: str, ms: float) -> None:
        self.spans[name] = self.spans.get(name, 0.0) + ms
        self.counts[name] = self.counts.get(name, 0) + 1

    def set_meta(self, key: str, value: Any) -> None:
        self.meta[key] = value

    def total_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000.0

    def rounded_spans(self) -> dict[str, float]:
        return {k: round(v, 1) for k, v in self.spans.items()}

    def server_timing_header(self, total_ms: float | None = None) -> str:
        parts = []
        for name, ms in self.spans.items():
            tok = _SAFE_TOKEN.sub("_", name).strip("_") or "span"
            parts.append(f"{tok};dur={ms:.1f}")
        tot = self.total_ms() if total_ms is None else total_ms
        parts.append(f"total;dur={tot:.1f}")
        if self.cold_start:
            parts.append("cold_start;desc=\"1\"")
        return ", ".join(parts)


def bind(timer: RequestTimer) -> contextvars.Token:
    return _current_timer.set(timer)


def reset(token: contextvars.Token) -> None:
    _current_timer.reset(token)


def current() -> RequestTimer | None:
    return _current_timer.get()


@contextlib.contextmanager
def span(name: str):
    """Time a block inside the active RequestTimer (no-op when unbound)."""
    timer = _current_timer.get()
    if timer is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        timer.add_span(name, (time.perf_counter() - t0) * 1000.0)


def set_meta(key: str, value: Any) -> None:
    timer = _current_timer.get()
    if timer is not None:
        timer.set_meta(key, value)


def emit(payload: dict[str, Any]) -> None:
    """Write a single JSON perf event line to stdout and dispatch to the async sink."""
    if not enabled():
        return
    record = {"event": "perf", "ts": time.time(), **payload}
    print(json.dumps(record, separators=(",", ":"), default=str), flush=True)
    if _sink is not None and _executor is not None:
        try:
            _executor.submit(_run_sink, _sink, record)
        except Exception:  # noqa: BLE001
            pass
