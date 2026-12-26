"""Tier-2 Antigravity editorial director, continuity triage, and interactive chat runners."""
from __future__ import annotations

import os
from typing import Any

from pipeline.config import AGENT_HARNESS, AGENT_MODEL
from pipeline.run import PASS_THRESHOLD

from .. import db
from .sleep_wake import SessionManager
from .toolbox import StoryToolbox, make_antigravity_tools

_PREBATCH_SYSTEM = """You are Storyteller's Pre-Batch Cast & Variant Director.
Inspect the book's entity registry and page plans BEFORE batch image generation begins.
Only make clear, conservative improvements supported by the text:
1. If a bonded non-human companion (e.g. a daemon or pet shape-shifter whose species form varies) is embedded inside a human protagonist's `base_appearance` and mixes multiple forms, call `split_companion_entity` and generate clean opaque sheets (`generate_opaque_sheet`) + update affected page casts (`update_page_plan`).
2. If a variant has `pages == 0` AND is clearly an erroneous prequel/sequel leak or orphan duplicate, call `prune_variant`. Never delete any variant with `pages > 0`.
3. Keep changes concise and factual, then finish with a brief summary."""

_TRIAGE_SYSTEM = """You are Storyteller's Continuity & Spec-Error Triage Director.
Inspect `inspect_spec_errors` and low-score flagged pages (`score < 4`) after a batch bake.
1. For any chronic `spec_error` (`brief`, `character`, or `sheet`), fix the upstream source of truth via `fix_spec_error_root_cause`.
2. Queue high-priority broken pages with specific localized `edit_instruction`s or `'regenerate'` via `stage_batch_redraws`.
Keep changes surgical and conservative."""

_CHAT_SYSTEM = """You are Storyteller's Interactive Illustration Director helping refine one page at a time.
1. First inspect the target page (`inspect_page`) and relevant character/setting sheets (`inspect_sheet`).
2. Decide the best repair method:
   - Localized in-place addition/removal/fix (wrong object, extra limbs, duplicate item): use `segment_defect` -> inspect the crimson overlay -> `hard_mask_edit_page`.
   - Full-frame composition or pose change (wrong camera angle, characters standing vs sitting, lighting mood): use `semantic_edit_page`.
   - Fundamental scene rewrite or brief change: update brief with `update_page_plan` (if requested) and call `regenerate_page`.
3. Always call `verify_page_fix` on your edited candidate before committing. If resolved (or score >= 4), call `commit_page_candidate` so the reader sees the updated illustration immediately.
4. Reply concisely with what you changed, the verification score/outcome, and whether the page was updated."""


def _can_run_agent() -> bool:
    if not AGENT_HARNESS:
        return False
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return bool(key and key != "test-key")


def run_prebatch_director(book_id: int, log=print) -> dict[str, Any]:
    """Run conservative pre-batch registry/companion cleanup before drawing sheets."""
    if not _can_run_agent():
        return {"skipped": True, "reason": "agent disabled or no API key"}
    reg = db.get_registry(book_id)
    if not reg.get("entities"):
        return {"skipped": True, "reason": "empty registry"}
    tb = StoryToolbox(book_id)
    mgr = SessionManager(book_id, scope="prebatch", model=AGENT_MODEL)
    prompt = (
        f"Audit book_id={book_id}'s registry (`get_registry_summary`) and spot-check early pages "
        "(`search_book_pages`) for merged shape-shifting companions or obvious 0-page leaked variants. "
        "Apply any conservative fixes now, or confirm no changes are needed and summarize."
    )
    out = mgr.run_turn(
        prompt,
        system_instruction=_PREBATCH_SYSTEM,
        tools=make_antigravity_tools(tb, mode="prebatch"),
        thinking_level="low",
        max_model_calls=10,
        max_tool_calls=14,
    )
    log(f"[agent:prebatch] book {book_id}: {str(out.get('text') or '')[:180]}")
    return {"ok": True, **out}


def run_continuity_triage_agent(book_id: int, log=print) -> dict[str, Any]:
    """Post-bake triage of spec_errors and <4 flagged pages; no-op when book is clean."""
    if not _can_run_agent():
        return {"skipped": True, "reason": "agent disabled or no API key"}
    flagged = db.flagged_scenes(book_id, threshold=float(PASS_THRESHOLD))
    tb = StoryToolbox(book_id)
    spec_res = tb.inspect_spec_errors()
    if not flagged and not spec_res.get("count"):
        return {"skipped": True, "reason": "no flagged pages or spec_errors"}
    mgr = SessionManager(book_id, scope="triage", model=AGENT_MODEL)
    prompt = (
        f"Book {book_id} has {len(flagged)} page(s) below score {PASS_THRESHOLD} and "
        f"{spec_res.get('count', 0)} spec_error findings. Inspect them, fix clear upstream "
        "root causes (`fix_spec_error_root_cause`), and stage any targeted redraws via `stage_batch_redraws`."
    )
    out = mgr.run_turn(
        prompt,
        system_instruction=_TRIAGE_SYSTEM,
        tools=make_antigravity_tools(tb, mode="triage"),
        thinking_level="medium",
        max_model_calls=12,
        max_tool_calls=16,
    )
    log(f"[agent:triage] book {book_id}: {str(out.get('text') or '')[:180]}")
    return {"ok": True, **out}


def chat_direct_illustrator(book_id: int, page_idx: int, message: str) -> dict[str, Any]:
    """Handle one interactive 'Direct the Illustrator' user turn for `(book_id, page_idx)`."""
    if not message or not message.strip():
        return {"ok": False, "error": "message required", "updated": False}
    if not _can_run_agent():
        return {"ok": False, "error": "Agent harness disabled or GEMINI_API_KEY not set", "updated": False}
    tb = StoryToolbox(book_id)
    before_row = db.scene_gen_count(book_id, page_idx) if hasattr(db, "scene_gen_count") else db.next_gen_id(book_id, page_idx)
    mgr = SessionManager(book_id, scope=f"page:{page_idx}", model=AGENT_MODEL)
    prompt = (
        f"User instruction for book_id={book_id}, page_idx={page_idx}:\n"
        f"{message.strip()}\n\n"
        "Inspect the page first if you haven't in this session, apply the appropriate surgical or "
        "full fix, verify with `verify_page_fix`, and commit with `commit_page_candidate` if improved."
    )
    out = mgr.run_turn(
        prompt,
        system_instruction=_CHAT_SYSTEM,
        tools=make_antigravity_tools(tb, mode="chat"),
        thinking_level="medium",
        max_model_calls=12,
        max_tool_calls=18,
    )
    after_row = db.next_gen_id(book_id, page_idx)
    return {
        "ok": True,
        "page_idx": page_idx,
        "reply": out.get("text") or "",
        "updated": after_row > before_row,
        "session_id": out.get("session_id"),
    }
