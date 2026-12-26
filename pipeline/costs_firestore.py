"""Firestore pre-aggregated cost rollups backend for ``pipeline/costs.py``.

Collapses per-call Gemini usage rows into one rollup document per
``(run, model, kind, batch)`` tuple inside ``cost_rollups/{hash}``, updated
atomically via ``firestore.Increment(...)``.

All queries use single-field equality (``run == ...`` or ``book_id == ...``) or
stream the tiny ~200-doc collection, requiring zero composite Firestore indexes.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from typing import Any

COLLECTION = "cost_rollups"

_WORK_BOOK_RE = re.compile(r"/work/(\d+)$")

_client_lock = threading.Lock()
_client: Any | None = None


def set_client_for_tests(client: Any | None):
    global _client
    with _client_lock:
        _client = client


def _get_client():
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            from google.cloud import firestore

            project = (
                os.environ.get("GOOGLE_CLOUD_PROJECT")
                or os.environ.get("FIREBASE_PROJECT_ID")
                or None
            )
            database = os.environ.get("STORY_FIRESTORE_DATABASE", "(default)")
            _client = firestore.Client(project=project, database=database)
    return _client


def extract_book_id(run: str) -> int | None:
    """Extract integer book_id from 'book:<id>' or '.../work/<id>' runs."""
    r = (run or "").strip()
    if r.startswith("book:"):
        tail = r[5:].strip()
        if tail.isdigit():
            return int(tail)
    m = _WORK_BOOK_RE.search(r)
    if m:
        return int(m.group(1))
    return None


def rollup_doc_id(run: str, model: str, kind: str, batch: bool) -> str:
    raw = f"{run}\0{model}\0{kind}\0{1 if batch else 0}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _col():
    return _get_client().collection(COLLECTION)


def run_cost(run: str) -> float:
    from google.cloud.firestore_v1.base_query import FieldFilter

    total = 0.0
    q = _col().where(filter=FieldFilter("run", "==", run))
    for snap in q.stream():
        d = snap.to_dict() or {}
        total += float(d.get("cost_usd") or 0.0)
    return total


def record(
    model: str,
    kind: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int | None = None,
    images: int = 0,
    run: str | None = None,
    batch: bool = False,
    thought_tokens: int = 0,
    image_tokens: int = 0,
) -> float:
    from google.cloud import firestore

    from . import costs

    cost = costs.cost_for(
        model,
        input_tokens,
        output_tokens,
        batch=batch,
        thought_tokens=thought_tokens,
        image_tokens=image_tokens,
    )
    total = (
        total_tokens
        if total_tokens is not None
        else input_tokens + output_tokens + thought_tokens + image_tokens
    )
    if run is None:
        run = costs._resolve_run()

    budget = costs._book_budget(run)
    if not batch and budget is not None:
        spent = run_cost(run)
        if spent + cost > budget:
            raise costs.BudgetExceeded(
                f"book budget ${budget:.2f} reached (next call ${cost:.4f})"
            )

    doc_id = rollup_doc_id(run, model, kind, bool(batch))
    payload: dict[str, Any] = {
        "run": run,
        "book_id": extract_book_id(run),
        "model": model,
        "kind": kind,
        "batch": bool(batch),
        "calls": firestore.Increment(1),
        "input_tokens": firestore.Increment(int(input_tokens or 0)),
        "output_tokens": firestore.Increment(int(output_tokens or 0)),
        "total_tokens": firestore.Increment(int(total or 0)),
        "images": firestore.Increment(int(images or 0)),
        "cost_usd": firestore.Increment(float(cost)),
        "thought_tokens": firestore.Increment(int(thought_tokens or 0)),
        "image_tokens": firestore.Increment(int(image_tokens or 0)),
        "updated_at": time.time(),
    }
    _col().document(doc_id).set(payload, merge=True)
    return cost


def _fetch_rollups(run: str | None = None) -> list[dict[str, Any]]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    if run is not None:
        snaps = _col().where(filter=FieldFilter("run", "==", run)).stream()
    else:
        snaps = _col().stream()
    return [s.to_dict() or {} for s in snaps]


def report(run: str | None = None) -> str:
    from . import costs

    scope = f"run = {run!r}" if run is not None else "cumulative (all-time)"
    docs = _fetch_rollups(run)
    if not docs:
        return "No usage recorded yet (firestore:cost_rollups)."

    grouped: dict[tuple[str, str, bool], list[int | float]] = {}
    for d in docs:
        key = (str(d.get("model") or ""), str(d.get("kind") or ""), bool(d.get("batch")))
        acc = grouped.setdefault(key, [0, 0, 0, 0, 0.0, 0, 0])
        acc[0] += int(d.get("calls") or 0)
        acc[1] += int(d.get("input_tokens") or 0)
        acc[2] += int(d.get("output_tokens") or 0)
        acc[3] += int(d.get("images") or 0)
        acc[4] += float(d.get("cost_usd") or 0.0)
        acc[5] += int(d.get("thought_tokens") or 0)
        acc[6] += int(d.get("image_tokens") or 0)

    text_cost = img_cost = 0.0
    text_in = text_out = img_in = img_out = img_n = calls = 0
    lines = [f"=== Gemini cost report — {scope} ===", "db: firestore:cost_rollups", ""]
    lines.append(
        f"{'model':<30} {'kind':<9} {'calls':>5} {'in_tok':>10} {'out_tok':>10} {'imgs':>5} {'USD':>9}"
    )
    for (model, kind, batch), (n, sin, sout, simg, _stored, sthought, simg_tok) in sorted(
        grouped.items()
    ):
        scost = costs.cost_for(
            model,
            int(sin),
            int(sout),
            batch=batch,
            thought_tokens=int(sthought),
            image_tokens=int(simg_tok),
        )
        calls += int(n)
        tag = f"{kind} (batch)" if batch else kind
        lines.append(
            f"{model:<30} {tag:<9} {int(n):>5} {int(sin):>10,} "
            f"{int(sout + sthought + simg_tok):>10,} {int(simg):>5} {scost:>9.4f}"
        )
        if kind == "image":
            img_cost += scost
            img_in += int(sin)
            img_out += int(sout + sthought + simg_tok)
            img_n += int(simg)
        else:
            text_cost += scost
            text_in += int(sin)
            text_out += int(sout + sthought)
    total = text_cost + img_cost
    lines += [
        "",
        f"TEXT  : {text_in:>10,} in / {text_out:>10,} out tok   ${text_cost:.4f}",
        f"IMAGE : {img_in:>10,} in / {img_out:>10,} out tok   {img_n} imgs   ${img_cost:.4f}",
        f"{'-' * 52}",
        f"TOTAL : {calls} calls   ${total:.4f}",
    ]
    return "\n".join(lines)


def book_report(book_id) -> dict[str, Any]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    from . import costs

    bid = int(book_id)
    snaps = _col().where(filter=FieldFilter("book_id", "==", bid)).stream()
    grouped: dict[tuple[str, str, bool], list[int]] = {}
    for snap in snaps:
        d = snap.to_dict() or {}
        key = (str(d.get("model") or ""), str(d.get("kind") or ""), bool(d.get("batch")))
        acc = grouped.setdefault(key, [0, 0, 0, 0, 0])
        acc[0] += int(d.get("input_tokens") or 0)
        acc[1] += int(d.get("output_tokens") or 0)
        acc[2] += int(d.get("images") or 0)
        acc[3] += int(d.get("thought_tokens") or 0)
        acc[4] += int(d.get("image_tokens") or 0)

    text = img = 0.0
    n_img = 0
    saved = 0.0
    by_model = []
    for (model, kind, batch), (sin, sout, simg, sthought, simg_tok) in sorted(grouped.items()):
        cost = costs.cost_for(
            model, sin, sout, batch=batch, thought_tokens=sthought, image_tokens=simg_tok
        )
        if batch:
            saved += (
                costs.cost_for(
                    model, sin, sout, batch=False, thought_tokens=sthought, image_tokens=simg_tok
                )
                - cost
            )
        by_model.append({
            "model": model,
            "kind": kind,
            "batch": batch,
            "in": sin,
            "out": sout + sthought + simg_tok,
            "images": simg,
            "usd": round(cost, 4),
        })
    for m in by_model:
        if m["kind"] == "image":
            img += m["usd"]
            n_img += m["images"]
        else:
            text += m["usd"]
    return {
        "text_usd": round(text, 4),
        "image_usd": round(img, 4),
        "total_usd": round(text + img, 4),
        "images": n_img,
        "by_model": by_model,
        "batch_saved_usd": round(saved, 4),
    }
