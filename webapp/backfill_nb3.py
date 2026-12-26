"""Resumable NB3 production backfill for the 15 books under a strict USD budget delta cap.

Usage:
    python3 -m webapp.backfill_nb3 --dry-run
    python3 -m webapp.backfill_nb3 --apply --budget-usd 23.0
"""
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PIL import Image

from pipeline import costs, gem, masks
from pipeline.config import (
    PAGE_IMAGE_MODEL,
    ROSTER_IMAGE_MODEL,
    SCENE_MAXW,
    SHEET_IMAGE_SIZE,
    SHEET_THINKING_LEVEL,
    WEBP_QUALITY,
)
from pipeline.run import PASS_THRESHOLD, SCENE_CRITIQUE_SCHEMA

from . import batchjob, cover, db, scene

DEFAULT_STATE_FILE = Path(
    os.environ.get("STORY_BACKFILL_STATE", "/data/backfill_nb3_state.json")
)
_BATCH_COST_EST = {"1K": 0.019, "2K": 0.029, "4K": 0.060}
_CRITIQUE_COST_EST = 0.004


def _sum_usage_usd() -> float:
    with costs._conn() as c:
        row = c.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM usage").fetchone()
    return float(row[0] or 0.0)


class BudgetGuard:
    """Tracks cumulative delta USD spent in `costs.DB` since backfill began."""

    def __init__(self, state: dict[str, Any], budget_usd: float, state_file: Path):
        self.state = state
        self.budget_usd = float(budget_usd)
        self.state_file = state_file
        if "start_cost_usd" not in state:
            state["start_cost_usd"] = round(_sum_usage_usd(), 6)
            save_state(state_file, state)
        self.start_cost_usd = float(state["start_cost_usd"])

    def spent_usd(self) -> float:
        return max(0.0, _sum_usage_usd() - self.start_cost_usd)

    def remaining_usd(self) -> float:
        return max(0.0, self.budget_usd - self.spent_usd())

    def allow(self, est_next_usd: float, label: str = "") -> bool:
        spent = self.spent_usd()
        if spent + est_next_usd > self.budget_usd:
            print(
                f"[backfill] budget guard STOP before {label or 'next step'}: "
                f"spent=${spent:.4f} + est=${est_next_usd:.4f} > cap=${self.budget_usd:.2f}",
                flush=True,
            )
            return False
        return True


def load_state(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {
        "sheets_done": [],
        "covers_done": {},
        "null_triaged": [],
        "pages_done": {},
        "active_job": None,
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _parallel_by_book(items: list[tuple[int, Any, Any]], what: str = "critique") -> dict[Any, Any]:
    """Execute `(book_id, key, fn)` in parallel attributing costs per `book_id`."""
    if not items:
        return {}

    def one(entry):
        bid, k, fn = entry
        with costs.run_as(f"book:{bid}"):
            try:
                return k, fn()
            except Exception as ex:  # noqa: BLE001
                print(f"[backfill] {what} failed for {k}: {str(ex)[:140]}", flush=True)
                return k, None

    out: dict[Any, Any] = {}
    with ThreadPoolExecutor(max_workers=batchjob.TEXT_WORKERS) as ex:
        for k, res in ex.map(one, items):
            if res is not None:
                out[k] = res
    return out


def _estimate_req_batch_cost(reqs: list[dict], include_critique: bool = True) -> float:
    tot = 0.0
    for r in reqs:
        sz = str(r.get("size") or r.get("image_size") or "2K").upper()
        tot += _BATCH_COST_EST.get(sz, 0.029)
        if include_critique:
            tot += _CRITIQUE_COST_EST
    return tot


def _run_or_reattach_batch(
    state: dict[str, Any],
    state_file: Path,
    job_tag: str,
    reqs: list[dict],
    model: str,
    *,
    preserve_alpha: bool = False,
) -> dict | None:
    active = state.get("active_job")
    size_hints = {str(r["key"]): str(r.get("size") or r.get("image_size") or "2K") for r in reqs}
    if active and active.get("tag") == job_tag and active.get("job_name"):
        job_name = active["job_name"]
        print(f"[backfill] reattaching {job_tag}: {job_name}", flush=True)
    else:
        job_name = gem.batch_generate_images(reqs, model=model, display_name=f"nb3-{job_tag}")
        state["active_job"] = {"tag": job_tag, "job_name": job_name, "created_at": time.time()}
        save_state(state_file, state)
        print(f"[backfill] submitted {job_tag}: {job_name} ({len(reqs)} reqs)", flush=True)

    st = gem.batch_wait(job_name)
    state["active_job"] = None
    save_state(state_file, state)
    if st != gem.BATCH_DONE:
        print(f"[backfill] {job_tag} ended {st}", flush=True)
        return None
    return gem.batch_image_results(
        job_name, model, size_hints=size_hints, preserve_alpha=preserve_alpha
    )


# ---------------- Target Collection ----------------


def collect_sheet_targets(book_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Collect missing page-used sheets, Book 23 Hermione Slytherin fix, and low-score (<=2) non-EDIT sheets."""
    books = [b for b in db.list_books() if not book_ids or b["id"] in book_ids]
    targets: dict[tuple[int, str, str], dict[str, Any]] = {}

    with db.conn() as c:
        latest_gens = {
            (r["book_id"], r["entity_id"], r["variant_id"]): (r["final_score"], r["descr"] or "")
            for r in c.execute(
                """SELECT sg.book_id, sg.entity_id, sg.variant_id, sg.final_score, sg.descr
                   FROM sheet_gens sg
                   JOIN (SELECT book_id, entity_id, variant_id, MAX(gen_id) mg
                         FROM sheet_gens GROUP BY book_id, entity_id, variant_id) m
                     ON sg.book_id=m.book_id AND sg.entity_id=m.entity_id
                    AND sg.variant_id=m.variant_id AND sg.gen_id=m.mg"""
            )
        }

    for b in books:
        bid = int(b["id"])
        reg = db.get_registry(bid)
        reg_map = {e.get("id"): e for e in reg.get("entities") or [] if e.get("id")}
        have = set(db.list_sheets(bid))

        def _member(eid: str, vid: str) -> dict | None:
            e = reg_map.get(eid)
            if not e:
                return None
            v = next((x for x in (e.get("variants") or []) if x.get("id") == vid), None)
            app = (v or {}).get("appearance") or e.get("base_appearance", "")
            sp = (v or {}).get("sheet_prompt") or e.get("base_sheet_prompt", "")
            if not (app or sp):
                return None
            return {
                "entity_id": eid,
                "variant_id": vid,
                "name": e.get("name", eid),
                "type": e.get("type", "character"),
                "appearance": app,
                "sheet_prompt": sp,
            }

        # 1. Missing non-view sheets referenced by pages
        for _, cast in db.page_casts(bid):
            for cm in cast:
                eid = cm.get("entity_id")
                vid = cm.get("variant_id") or "default"
                if not eid or vid.startswith("__") or (bid, eid, vid) in targets:
                    continue
                if (eid, vid) not in have:
                    info = latest_gens.get((bid, eid, vid))
                    if info and info[1].startswith("EDIT ("):
                        continue
                    m = _member(eid, vid)
                    if m:
                        targets[(bid, eid, vid)] = {
                            "book": b, "member": m, "old_score": None,
                            "reason": "missing_used", "force_replace": False,
                        }

        # 2. Explicit Book 23 Hermione Slytherin tie repair (fix even if prior EDIT touched proportions)
        if bid == 23 and "hermione_granger" in reg_map:
            info = latest_gens.get((23, "hermione_granger", "hogwarts_robes"))
            m = _member("hermione_granger", "hogwarts_robes")
            if m:
                targets[(23, "hermione_granger", "hogwarts_robes")] = {
                    "book": b,
                    "member": m,
                    "old_score": info[0] if info else None,
                    "reason": "gryffindor_tie_fix",
                    "force_replace": True,
                }

        # 3. Non-view, non-EDIT sheets with final_score <= 2
        for (gbid, eid, vid), (fscore, descr) in latest_gens.items():
            if gbid != bid or vid.startswith("__") or descr.startswith("EDIT ("):
                continue
            if fscore is not None and fscore <= 2 and (bid, eid, vid) not in targets:
                m = _member(eid, vid)
                if m:
                    targets[(bid, eid, vid)] = {
                        "book": b, "member": m, "old_score": fscore,
                        "reason": f"low_sheet_score_{fscore}", "force_replace": False,
                    }

    return list(targets.values())


def _patch_problem_sheet_specs(targets: list[dict[str, Any]]) -> None:
    """Safely update known defective prompts before regenerating broken sheets."""
    for t in targets:
        bid = t["book"]["id"]
        m = t["member"]
        eid, vid = m["entity_id"], m["variant_id"]
        if (bid, eid, vid) == (24, "seth_sorenson", "towel_wrap"):
            safe = (
                "An 11-year-old boy wrapped warmly from shoulders to knees in a big thick "
                "fluffy hooded terrycloth bathrobe/towel after a bath, cozy wholesome "
                "storybook character sheet, full head-to-toe figure, modest, warm gentle expression."
            )
            m["appearance"] = safe
            m["sheet_prompt"] = f"Full-body character reference sheet: {safe}"
            _update_registry_prompt(bid, eid, vid, safe, m["sheet_prompt"])
        elif (bid, eid, vid) == (23, "hermione_granger", "hogwarts_robes"):
            fix_txt = (
                f"{m['appearance']} MUST wear Hogwarts Gryffindor house robes over a white shirt "
                "with a distinctly crimson-and-gold striped Gryffindor house tie (NEVER green or silver)."
            ).strip()
            m["appearance"] = fix_txt
            m["sheet_prompt"] = f"{m['sheet_prompt']} Wearing a crimson-and-gold Gryffindor striped tie.".strip()
            _update_registry_prompt(bid, eid, vid, m["appearance"], m["sheet_prompt"])


def _update_registry_prompt(bid: int, eid: str, vid: str, appearance: str, sheet_prompt: str) -> None:
    reg = db.get_registry(bid)
    for e in reg.get("entities") or []:
        if e.get("id") != eid:
            continue
        var = next((v for v in (e.get("variants") or []) if v.get("id") == vid), None)
        if var is not None:
            var["appearance"] = appearance
            var["sheet_prompt"] = sheet_prompt
        else:
            e["base_appearance"] = appearance
            e["base_sheet_prompt"] = sheet_prompt
        db.save_registry(bid, reg)
        return


def collect_page_targets(book_ids: list[int] | None = None) -> tuple[list[int], list[dict[str, Any]]]:
    """Return `(null_idxs_by_book_tuples, prioritized_redraw_targets)` across selected books."""
    books = [b for b in db.list_books() if not book_ids or b["id"] in book_ids]
    book_by_id = {b["id"]: b for b in books}
    null_pages: list[tuple[int, int]] = []
    redraws: list[dict[str, Any]] = []

    with db.conn() as c:
        rows = c.execute(
            "SELECT book_id, idx, status, score FROM scenes WHERE status='done' ORDER BY book_id, idx"
        ).fetchall()

    for r in rows:
        bid, idx, sc = int(r["book_id"]), int(r["idx"]), r["score"]
        if bid not in book_by_id:
            continue
        if sc is None:
            null_pages.append((bid, idx))
            continue
        if sc < PASS_THRESHOLD:
            nrefs = len(scene.plan_page_sheets(bid, idx))
            tier = 0 if nrefs > 8 else int(sc)
            redraws.append({"book_id": bid, "idx": idx, "old_score": float(sc), "nrefs": nrefs, "tier": tier})

    redraws.sort(key=lambda x: (x["tier"], x["old_score"], -x["nrefs"], x["book_id"], x["idx"]))
    return null_pages, redraws


# ---------------- Passes ----------------


def run_pass_sheets(
    targets: list[dict[str, Any]],
    state: dict[str, Any],
    state_file: Path,
    guard: BudgetGuard,
) -> int:
    done_keys = set(state.get("sheets_done") or [])
    todo = [t for t in targets if f"{t['book']['id']}|{t['member']['entity_id']}|{t['member']['variant_id']}" not in done_keys]
    if not todo:
        return 0
    _patch_problem_sheet_specs(todo)
    reqs: list[dict] = []
    by_key: dict[str, dict[str, Any]] = {}
    for t in todo:
        b = t["book"]
        m = t["member"]
        bid, eid, vid = b["id"], m["entity_id"], m["variant_id"]
        style_text = scene._style_text(b["style"])
        sref = scene.style_anchor_bytes(b)
        sib = db.get_any_sheet(bid, eid, exclude_variant_id=vid)
        r = scene.sheet_gen_request(m, style_text, sref, sib)
        if not r:
            continue
        key = f"{bid}|{eid}|{vid}"
        by_key[key] = {**t, "req": r, "style_text": style_text}
        reqs.append({
            "key": key,
            "prompt": r["prompt"],
            "ref_bytes": r["ref_bytes"],
            "aspect": r["aspect"],
            "size": SHEET_IMAGE_SIZE,
            "thinking_level": SHEET_THINKING_LEVEL,
        })
    if not reqs:
        return 0
    if not guard.allow(_estimate_req_batch_cost(reqs), "pass_sheets"):
        return 0

    results = _run_or_reattach_batch(state, state_file, "sheets:v1", reqs, ROSTER_IMAGE_MODEL)
    if not results:
        return 0

    crit_items = [
        (by_key[k]["book"]["id"], k, lambda k=k, img=img: scene.critique_sheet(
            img, by_key[k]["req"]["desc"], by_key[k]["style_text"], tries=2))
        for k, img in results.items()
        if isinstance(img, (bytes, bytearray)) and k in by_key
    ]
    crits = _parallel_by_book(crit_items, what="sheet critique")

    saved = 0
    for k, img in results.items():
        if not isinstance(img, (bytes, bytearray)) or k not in by_key:
            continue
        info = by_key[k]
        bid = info["book"]["id"]
        eid, vid = info["member"]["entity_id"], info["member"]["variant_id"]
        crit = crits.get(k)
        new_sc = crit.get("score") if crit else None
        old_sc = info.get("old_score")
        accept = (
            (old_sc is None and info["reason"] == "missing_used")
            or (info.get("force_replace") and (new_sc is None or new_sc >= 4))
            or (new_sc is not None and (old_sc is None or new_sc > old_sc))
        )
        if accept:
            comp = scene._compress(bytes(img), 0, WEBP_QUALITY)
            db.save_sheet(bid, eid, vid, comp)
            scene._save_sheet_history(
                bid, eid, vid, info["member"].get("appearance", ""),
                {"attempts": [{"attempt": 1, "prompt": info["req"]["prompt"], "data": comp,
                               "critique": crit, "min": new_sc,
                               "avg": crit.get("avg") if crit else None}],
                 "chosen": 1},
            )
            saved += 1
        done_keys.add(k)
    state["sheets_done"] = sorted(done_keys)
    save_state(state_file, state)
    print(f"[backfill:sheets] saved {saved}/{len(reqs)} improved/missing sheets", flush=True)
    return saved


def run_pass_covers(
    book_ids: list[int] | None,
    state: dict[str, Any],
    state_file: Path,
    guard: BudgetGuard,
) -> int:
    covers_done: dict[str, Any] = state.setdefault("covers_done", {})
    books = [b for b in db.list_books() if (not book_ids or b["id"] in book_ids)
             and b.get("status") in cover.COVER_OK_STATUS]
    reqs: list[dict] = []
    meta: dict[str, dict[str, Any]] = {}
    for b in books:
        bid = int(b["id"])
        if str(bid) in covers_done:
            continue
        creq = cover.build_cover_request(bid)
        if not creq:
            continue
        k = creq["key"]
        meta[k] = creq
        reqs.append({
            "key": k,
            "prompt": creq["prompt"],
            "ref_bytes": creq["ref_bytes"],
            "aspect": "2:3",
            "size": creq["size"],
            "thinking_level": creq["thinking_level"],
        })
    if not reqs:
        return 0
    if not guard.allow(_estimate_req_batch_cost(reqs), "pass_covers"):
        return 0

    results = _run_or_reattach_batch(state, state_file, "covers:v1", reqs, cover.COVER_IMAGE_MODEL)
    if not results:
        return 0

    upgraded = 0
    for k, raw in results.items():
        if not isinstance(raw, (bytes, bytearray)) or k not in meta:
            continue
        creq = meta[k]
        bid = creq["book_id"]
        new_bytes = scene._compress(bytes(raw), cover.COVER_MAXW, cover.COVER_QUALITY)
        old_bytes = db.get_cover(bid)
        with costs.run_as(f"book:{bid}"):
            new_sc, _ = cover._score_cover(new_bytes, creq["crit_brief"], creq["sheet_refs"], creq["ref_labels"], print)
            old_sc = None
            if old_bytes:
                old_sc, _ = cover._score_cover(old_bytes, creq["crit_brief"], creq["sheet_refs"], creq["ref_labels"], print)

        accept = False
        reason = "kept_old"
        if not old_bytes:
            accept, reason = True, "new_missing"
        elif new_sc is not None and (old_sc is None or new_sc > old_sc):
            accept, reason = True, f"score_{old_sc}_to_{new_sc}"
        elif new_sc is not None and old_sc is not None and new_sc == old_sc:
            try:
                with costs.run_as(f"book:{bid}"):
                    ab = gem.judge_images(
                        [old_bytes, new_bytes],
                        cover.JUDGE_PROMPT if hasattr(cover, "JUDGE_PROMPT") else
                        "Compare Candidate 1 (existing) vs Candidate 2 (new NB3) for book cover quality, "
                        "character fidelity, style consistency, and borderless composition. "
                        'Return JSON {"best": 1 or 2, "why": "..."}.',
                        schema=scene.JUDGE_SCHEMA,
                    )
                if int(ab.get("best", 1)) == 2:
                    accept, reason = True, f"blind_ab_tiebreak_{new_sc}"
            except Exception:  # noqa: BLE001
                pass

        if accept:
            db.save_cover(
                bid, new_bytes, prompt=creq["prompt"],
                cast=[{f: m[f] for f in ("name", "label", "entity_id", "variant_id")} for m in creq["cast"]],
            )
            upgraded += 1
        covers_done[str(bid)] = {"old_score": old_sc, "new_score": new_sc, "accepted": accept, "reason": reason}
        save_state(state_file, state)
    print(f"[backfill:covers] upgraded {upgraded}/{len(reqs)} covers", flush=True)
    return upgraded


def _triage_null_pages(
    null_pages: list[tuple[int, int]],
    state: dict[str, Any],
    state_file: Path,
    guard: BudgetGuard,
) -> list[dict[str, Any]]:
    done_null = set(state.get("null_triaged") or [])
    todo = [(bid, idx) for (bid, idx) in null_pages if f"{bid}:{idx}" not in done_null]
    requeue: list[dict[str, Any]] = []
    if not todo:
        return requeue
    if not guard.allow(len(todo) * _CRITIQUE_COST_EST, "null_triage"):
        return requeue

    def _score_one(bid: int, idx: int) -> dict[str, Any]:
        blob = db.scene_data(bid, idx)
        if not blob:
            return {"score": None, "tier": "missing"}
        ctx = scene.build_scene_context(bid, idx)
        sc = None
        crit = None
        try:
            crit = gem.critique_image(
                blob, scene.critique_prompt(ctx),
                refs=ctx["ref_bytes"], ref_labels=ctx["ref_labels"],
                schema=SCENE_CRITIQUE_SCHEMA, tries=2,
                lite_brief=scene.critique_prompt_lite(ctx),
            )
            sc, _, _ = scene.score_critique(crit)
        except Exception:  # noqa: BLE001
            with tempfile.TemporaryDirectory() as td:
                mc = scene._minimal_score(blob, Path(td), ctx["style_text"])
            if mc:
                sc = min(mc["physical"], mc["style_ok"], mc["no_stray_text"])
                crit = mc
        return {"score": sc, "crit": crit}

    items = [(bid, f"{bid}:{idx}", lambda bid=bid, idx=idx: _score_one(bid, idx)) for bid, idx in todo]
    scored = _parallel_by_book(items, what="null triage")
    kept_pass = 0
    for bid, idx in todo:
        k = f"{bid}:{idx}"
        res = scored.get(k) or {}
        sc = res.get("score")
        if sc is not None:
            with db.conn() as c:
                c.execute("UPDATE scenes SET score=?, updated_at=? WHERE book_id=? AND idx=?",
                          (sc, time.time(), bid, idx))
        if sc is None or sc < PASS_THRESHOLD:
            nrefs = len(scene.plan_page_sheets(bid, idx))
            requeue.append({"book_id": bid, "idx": idx, "old_score": sc, "nrefs": nrefs, "tier": 0 if nrefs > 8 else 1})
        else:
            kept_pass += 1
        done_null.add(k)
    state["null_triaged"] = sorted(done_null)
    save_state(state_file, state)
    print(f"[backfill:null_triage] {kept_pass} existing scored >=4 (saved redraw), {len(requeue)} queued", flush=True)
    return requeue


def _best_setting_anchors(book_ids: set[int]) -> dict[tuple[int, str, str], dict[str, Any]]:
    """Collect existing `score >= 4` scenes scoped strictly to `(book_id, entity_id, view)` with >=3 pages."""
    anchors: dict[tuple[int, str, str], dict[str, Any]] = {}
    for bid in book_ids:
        counts: dict[tuple[str, str], int] = {}
        pages = db.get_pages(bid)
        pkeys: dict[int, tuple[str, str] | None] = {}
        for p in pages:
            plan = scene.plan_page_sheets(bid, p["idx"])
            skey = scene._primary_setting_key(plan)
            pkeys[p["idx"]] = skey
            if skey:
                counts[skey] = counts.get(skey, 0) + 1
        for p in pages:
            skey = pkeys.get(p["idx"])
            if not skey or counts.get(skey, 0) < 3 or (bid, *skey) in anchors:
                continue
            sr = db.scene_row(bid, p["idx"])
            if sr and sr.get("status") == "done" and (sr.get("score") or 0) >= PASS_THRESHOLD:
                blob = db.scene_data(bid, p["idx"])
                if blob:
                    anchors[(bid, *skey)] = {"bytes": blob, "label": f"same setting on page {p['idx']}"}
    return anchors


def _maybe_store_improved_page(
    bid: int,
    idx: int,
    cand_bytes: bytes,
    new_sc: int | None,
    new_avg: float | None,
    old_sc: float | None,
    ctx: dict[str, Any],
    req: dict[str, Any],
    crit: dict[str, Any] | None,
    mode: str,
) -> bool:
    accept = False
    if new_sc is not None:
        if old_sc is None or new_sc > old_sc:
            accept = True
        elif new_sc == old_sc and new_sc < PASS_THRESHOLD:
            old_blob = db.scene_data(bid, idx)
            if old_blob:
                try:
                    with costs.run_as(f"book:{bid}"):
                        ab = gem.judge_images(
                            [old_blob, cand_bytes],
                            "Compare Candidate 1 (existing) vs Candidate 2 (new NB3) against this brief:\n"
                            f"{ctx['page']['brief']}\n"
                            'Return JSON {"best": 1 or 2, "why": "..."}.',
                            schema=scene.JUDGE_SCHEMA,
                        )
                    if int(ab.get("best", 1)) == 2:
                        accept = True
                except Exception:  # noqa: BLE001
                    pass
    if accept:
        gen_id = db.next_gen_id(bid, idx)
        dbg = scene._compress(cand_bytes, scene.DEBUG_MAXW, scene.DEBUG_QUALITY)
        comp = scene._compress(cand_bytes, SCENE_MAXW, WEBP_QUALITY)
        trace = {
            "states": ctx["states"],
            "chosen": 1,
            "nb3_backfill": {"old_score": old_sc, "new_score": new_sc, "mode": mode},
            "attempts": [{"n": 1, "mode": mode, "min": new_sc, "avg": new_avg,
                          "issues": (crit or {}).get("issues", [])}],
        }
        db.scene_attempt_add(
            bid, idx, gen_id, 1, mode, req["prompt"], dbg,
            json.dumps(crit) if crit else None, new_sc, new_avg,
        )
        db.scene_store(bid, idx, comp, new_sc, trace=json.dumps(trace))
        db.scene_gen_add(bid, idx, gen_id, ctx["page"]["brief"], json.dumps(ctx["states"]), 1, new_sc)
    return accept


def _run_round2_repairs(
    chunk_tag: str,
    repair_pool: list[dict[str, Any]],
    state: dict[str, Any],
    state_file: Path,
    guard: BudgetGuard,
) -> int:
    if not repair_pool:
        return 0
    seg_targets = []
    sem_targets = []
    for item in repair_pool:
        crit = item["crit"]
        defect = "; ".join(crit.get("issues") or []) or crit.get("fix_hint") or ""
        edit_instr = (crit.get("edit_instruction") or crit.get("fix_hint") or "").strip()
        if not edit_instr:
            continue
        rm = masks.classify_repair_mode(defect, edit_instr)
        item["defect"] = defect
        item["edit_instr"] = edit_instr
        item["repair_mode"] = rm
        if rm in ("hard_mask", "hard_mask_expanded"):
            seg_targets.append(item)
        else:
            sem_targets.append(item)

    masks_by_key: dict[str, bytes] = {}
    if seg_targets and guard.allow(len(seg_targets) * 0.02, f"{chunk_tag}:seg"):
        seg_reqs = [{
            "key": it["key"],
            "base_image_bytes": it["cand"],
            "prompt": f"Segment ONLY the region needing repair: {it['defect'] or it['edit_instr']}. Return transparent RGBA background.",
            "background": "TRANSPARENT",
            "aspect": "3:2",
            "size": "1K",
            "thinking_level": "medium",
        } for it in seg_targets]
        seg_res = _run_or_reattach_batch(
            state, state_file, f"{chunk_tag}:seg", seg_reqs, PAGE_IMAGE_MODEL, preserve_alpha=True
        ) or {}
        for it in seg_targets:
            sb = seg_res.get(it["key"])
            if not isinstance(sb, (bytes, bytearray)):
                sem_targets.append(it)
                continue
            try:
                sz = Image.open(io.BytesIO(it["cand"])).size
                exp = it["repair_mode"] == "hard_mask_expanded"
                mb = masks.alpha_to_binary_mask(
                    bytes(sb), threshold=32, dilate_px=42 if exp else 24,
                    bbox_pad_px=64 if exp else 0, target_size=sz,
                )
                if 0.5 <= masks.mask_coverage(mb) <= 65.0:
                    masks_by_key[it["key"]] = mb
                else:
                    sem_targets.append(it)
            except Exception:  # noqa: BLE001
                sem_targets.append(it)

    r2_reqs: list[dict] = []
    r2_meta: dict[str, dict[str, Any]] = {}
    for it in seg_targets + sem_targets:
        k = it["key"]
        if k in r2_meta:
            continue
        st = scene.new_scene_state()
        st["draft"] = it["cand"]
        st["pending_defect"] = it["defect"]
        st["edit_instr"] = it["edit_instr"]
        st["mask_bytes"] = masks_by_key.get(k)
        rq = scene.build_round_request(it["ctx"], st, {})
        item_req = {
            "key": k,
            "prompt": rq["prompt"],
            "ref_bytes": rq["ref_bytes"],
            "aspect": "3:2",
            "size": rq.get("size", "2K"),
            "thinking_level": "medium",
        }
        if rq.get("base_image_bytes") is not None:
            item_req["base_image_bytes"] = rq["base_image_bytes"]
        if rq.get("mask_bytes") is not None:
            item_req["mask_bytes"] = rq["mask_bytes"]
        r2_reqs.append(item_req)
        r2_meta[k] = {**it, "r2_req": rq}

    if not r2_reqs or not guard.allow(_estimate_req_batch_cost(r2_reqs), f"{chunk_tag}:r2"):
        return 0
    r2_res = _run_or_reattach_batch(state, state_file, f"{chunk_tag}:r2", r2_reqs, PAGE_IMAGE_MODEL)
    if not r2_res:
        return 0

    crit_items = []
    for k, img in r2_res.items():
        if not isinstance(img, (bytes, bytearray)) or k not in r2_meta:
            continue
        it = r2_meta[k]
        def _score_r2(it=it, img=bytes(img)):
            ctx = it["ctx"]
            c = gem.critique_image(
                img, scene.critique_prompt(ctx),
                refs=ctx["ref_bytes"], ref_labels=ctx["ref_labels"],
                schema=SCENE_CRITIQUE_SCHEMA, tries=2,
                lite_brief=scene.critique_prompt_lite(ctx),
            )
            v = scene._verify_fix(img, it["defect"]) if it.get("defect") else {"resolved": True}
            return c, bool(v.get("resolved", True))
        crit_items.append((it["ctx"]["book_id"], k, _score_r2))
    crits = _parallel_by_book(crit_items, what="r2 critique")

    improved = 0
    for k, img in r2_res.items():
        if not isinstance(img, (bytes, bytearray)) or k not in crits:
            continue
        c, ok = crits[k]
        if not ok:
            continue
        it = r2_meta[k]
        new_sc, new_avg, _ = scene.score_critique(c)
        cur_sc = it["best_score_so_far"]
        if _maybe_store_improved_page(
            it["ctx"]["book_id"], it["ctx"]["idx"], bytes(img), new_sc, new_avg, cur_sc,
            it["ctx"], it["r2_req"], c, it["r2_req"]["mode"],
        ):
            improved += 1
    return improved


def run_pass_pages(
    targets: list[dict[str, Any]],
    state: dict[str, Any],
    state_file: Path,
    guard: BudgetGuard,
    chunk_size: int = 60,
) -> int:
    pages_done: dict[str, Any] = state.setdefault("pages_done", {})
    todo = [t for t in targets if f"{t['book_id']}:{t['idx']}" not in pages_done]
    if not todo:
        return 0
    anchors = _best_setting_anchors({t["book_id"] for t in todo})
    total_improved = 0

    for c_idx in range(0, len(todo), chunk_size):
        chunk = todo[c_idx:c_idx + chunk_size]
        reqs: list[dict] = []
        meta: dict[str, dict[str, Any]] = {}
        for t in chunk:
            bid, idx = t["book_id"], t["idx"]
            try:
                ctx = scene.build_scene_context(bid, idx)
            except Exception as ex:  # noqa: BLE001
                print(f"[backfill:pages] ctx failed b{bid}:p{idx}: {ex}", flush=True)
                continue
            skey = ctx.get("setting_key")
            hero = anchors.get((bid, *skey)) if skey else None
            rq = scene.build_round_request(ctx, scene.new_scene_state(), {}, hero_anchor=hero)
            k = f"{bid}:{idx}"
            meta[k] = {"target": t, "ctx": ctx, "req": rq}
            reqs.append({
                "key": k,
                "prompt": rq["prompt"],
                "ref_bytes": rq["ref_bytes"],
                "aspect": "3:2",
                "size": rq["size"],
                "thinking_level": rq["thinking_level"],
            })
        if not reqs:
            continue
        tag = f"pages:c{c_idx}"
        if not guard.allow(_estimate_req_batch_cost(reqs), tag):
            break
        results = _run_or_reattach_batch(state, state_file, tag, reqs, PAGE_IMAGE_MODEL)
        if not results:
            continue

        crit_items = [
            (
                meta[k]["ctx"]["book_id"],
                k,
                lambda k=k, img=bytes(img): gem.critique_image(
                    img, scene.critique_prompt(meta[k]["ctx"]),
                    refs=meta[k]["ctx"]["ref_bytes"], ref_labels=meta[k]["ctx"]["ref_labels"],
                    schema=SCENE_CRITIQUE_SCHEMA, tries=2,
                    lite_brief=scene.critique_prompt_lite(meta[k]["ctx"]),
                ),
            )
            for k, img in results.items()
            if isinstance(img, (bytes, bytearray)) and k in meta
        ]
        crits = _parallel_by_book(crit_items, what="page r1 critique")

        r2_pool: list[dict[str, Any]] = []
        for k, img in results.items():
            if not isinstance(img, (bytes, bytearray)) or k not in meta:
                continue
            info = meta[k]
            bid, idx = info["target"]["book_id"], info["target"]["idx"]
            old_sc = info["target"].get("old_score")
            c = crits.get(k)
            new_sc, new_avg = (scene.score_critique(c)[:2] if c else (None, None))
            kept = _maybe_store_improved_page(
                bid, idx, bytes(img), new_sc, new_avg, old_sc, info["ctx"], info["req"], c, "fresh"
            )
            if kept:
                total_improved += 1
            best_sc = max(x for x in (old_sc, new_sc) if x is not None) if (old_sc is not None or new_sc is not None) else None
            if c and new_sc is not None and new_sc < PASS_THRESHOLD:
                r2_pool.append({
                    "key": k, "ctx": info["ctx"], "cand": bytes(img),
                    "crit": c, "best_score_so_far": best_sc,
                })
            else:
                pages_done[k] = {"old": old_sc, "new": new_sc, "accepted": kept}

        if r2_pool:
            total_improved += _run_round2_repairs(tag, r2_pool, state, state_file, guard)
            for it in r2_pool:
                sr = db.scene_row(it["ctx"]["book_id"], it["ctx"]["idx"])
                pages_done[it["key"]] = {
                    "old": it["best_score_so_far"],
                    "final": sr.get("score") if sr else None,
                    "r2": True,
                }
        save_state(state_file, state)
        print(
            f"[backfill:pages] chunk {c_idx // chunk_size + 1}: "
            f"improved={total_improved} spent=${guard.spent_usd():.2f}/${guard.budget_usd:.2f}",
            flush=True,
        )
    return total_improved


def main() -> None:
    ap = argparse.ArgumentParser(description="Resumable NB3 production backfill")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--budget-usd", type=float, default=23.0)
    ap.add_argument("--passes", default="sheets,covers,pages")
    ap.add_argument("--chunk-size", type=int, default=60)
    ap.add_argument("--book-ids", default="")
    ap.add_argument("--state-file", default=str(DEFAULT_STATE_FILE))
    args = ap.parse_args()

    if not args.dry_run and not args.apply:
        args.dry_run = True

    book_ids = [int(x) for x in args.book_ids.split(",") if x.strip()] or None
    passes = {p.strip().lower() for p in args.passes.split(",") if p.strip()}
    state_file = Path(args.state_file)
    state = load_state(state_file)

    sheets = collect_sheet_targets(book_ids) if "sheets" in passes else []
    covers_todo = [
        b["id"] for b in db.list_books()
        if ("covers" in passes) and (not book_ids or b["id"] in book_ids)
        and b.get("status") in cover.COVER_OK_STATUS
        and str(b["id"]) not in (state.get("covers_done") or {})
    ]
    null_pages, redraws = collect_page_targets(book_ids) if "pages" in passes else ([], [])

    est_sheets = len(sheets) * 0.020
    est_covers = len(covers_todo) * 0.036
    est_null = len(null_pages) * _CRITIQUE_COST_EST
    est_pages = len(redraws) * 0.033
    est_total = est_sheets + est_covers + est_null + est_pages

    print("=== NB3 BACKFILL PLAN ===", flush=True)
    print(f"Sheets to repair/draw : {len(sheets)} (~${est_sheets:.2f})", flush=True)
    print(f"Covers to upgrade     : {len(covers_todo)} (~${est_covers:.2f})", flush=True)
    print(f"NULL-score triage     : {len(null_pages)} (~${est_null:.2f})", flush=True)
    print(f"Low/<4 & >8-ref pages : {len(redraws)} (~${est_pages:.2f})", flush=True)
    print(f"Uncapped projection   : ~${est_total:.2f} (budget cap=${args.budget_usd:.2f})", flush=True)

    if args.dry_run and not args.apply:
        return

    guard = BudgetGuard(state, args.budget_usd, state_file)
    if "sheets" in passes:
        run_pass_sheets(sheets, state, state_file, guard)
    if "covers" in passes:
        run_pass_covers(book_ids, state, state_file, guard)
    if "pages" in passes:
        extra = _triage_null_pages(null_pages, state, state_file, guard)
        seen_p = {(r["book_id"], r["idx"]) for r in redraws}
        for e in extra:
            if (e["book_id"], e["idx"]) not in seen_p:
                redraws.append(e)
        redraws.sort(key=lambda x: (x["tier"], x.get("old_score") or 0.0, -x["nrefs"], x["book_id"], x["idx"]))
        run_pass_pages(redraws, state, state_file, guard, chunk_size=args.chunk_size)

    print(
        f"=== NB3 BACKFILL FINISHED === spent_delta=${guard.spent_usd():.4f} "
        f"(cap=${args.budget_usd:.2f})",
        flush=True,
    )


if __name__ == "__main__":
    main()
