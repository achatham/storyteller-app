"""Production Storyteller toolbox for Antigravity editorial, triage, and chat agents."""
from __future__ import annotations

import io
import json
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from pipeline import costs, gem, masks, markup
from pipeline.config import (
    AGENT_SESSIONS_DIR,
    IMAGE_SIZE,
    IMAGE_THINKING_LEVEL,
    PAGE_IMAGE_MODEL,
    ROSTER_IMAGE_MODEL,
    SCENE_MAXW,
    SHEET_IMAGE_SIZE,
    SHEET_THINKING_LEVEL,
    WEBP_QUALITY,
)

from .. import db, scene


class StoryToolbox:
    """Book-scoped Storyteller tools operating directly on `webapp.db` and `webapp.scene`."""

    def __init__(self, book_id: int, work_dir: Path | None = None):
        self.book_id = int(book_id)
        self.work_dir = Path(work_dir) if work_dir else (AGENT_SESSIONS_DIR / f"work_{self.book_id}")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._candidates: dict[str, Path] = {}
        self._masks: dict[str, Path] = {}

    def _save_png(self, img_bytes: bytes, stem: str) -> Path:
        p = self.work_dir / f"{stem}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.open(io.BytesIO(img_bytes)).convert("RGB").save(str(p), "PNG")
        return p

    def _resolve_base_bytes(self, page_idx: int, source: str = "current") -> bytes | None:
        if source in self._candidates and self._candidates[source].is_file():
            return self._candidates[source].read_bytes()
        data = db.scene_data(self.book_id, page_idx)
        if data:
            return data
        hist = db.page_history(self.book_id, page_idx) if hasattr(db, "page_history") else []
        for g in hist:
            for a in reversed(g.get("attempts") or []):
                if a.get("data"):
                    return a["data"]
        return None

    def _sheet_bytes_map(self, ref_sheets: list[str] | None, page_idx: int) -> list[bytes]:
        if ref_sheets:
            out: list[bytes] = []
            for spec in ref_sheets:
                eid, _, vid = spec.partition("/")
                b = db.get_sheet(self.book_id, eid.strip(), (vid or "default").strip())
                if b:
                    out.append(b)
            return out
        ctx = scene.build_scene_context(self.book_id, page_idx)
        return list(ctx.get("ref_bytes") or [])

    # ---------------- read / inspection tools ----------------

    def get_registry_summary(self) -> dict[str, Any]:
        """Return compact registry summary with variant page counts and sheet availability."""
        reg = db.get_registry(self.book_id)
        usage = db.variant_usage(self.book_id)
        have_sheets = set(db.list_sheets(self.book_id))
        entities_out = []
        for e in reg.get("entities") or []:
            eid = e.get("id", "")
            vars_out = []
            for v in e.get("variants") or []:
                vid = v.get("id", "default")
                u = usage.get((eid, vid), {})
                vars_out.append({
                    "id": vid,
                    "label": v.get("label", ""),
                    "appearance": (v.get("appearance") or "")[:240],
                    "pages": u.get("pages", 0),
                    "first_page": u.get("first"),
                    "has_sheet": (eid, vid) in have_sheets,
                })
            if not vars_out:
                u = usage.get((eid, "default"), {})
                vars_out.append({
                    "id": "default",
                    "label": "",
                    "appearance": (e.get("base_appearance") or "")[:240],
                    "pages": u.get("pages", 0),
                    "first_page": u.get("first"),
                    "has_sheet": (eid, "default") in have_sheets,
                })
            entities_out.append({
                "id": eid,
                "type": e.get("type", "character"),
                "name": e.get("name", eid),
                "importance": e.get("importance", 3),
                "base_appearance": (e.get("base_appearance") or "")[:240],
                "variants": vars_out,
            })
        return {"ok": True, "book_id": self.book_id, "entities": entities_out, "image_paths": []}

    def search_book_pages(
        self,
        query: str = "",
        start_idx: int | None = None,
        end_idx: int | None = None,
        low_score_only: bool = False,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Search book pages by index range, text/brief keyword, or low scene score."""
        q = (query or "").strip().lower()
        rows: list[dict[str, Any]] = []
        with db.conn() as c:
            for p in c.execute(
                "SELECT idx, chapter_idx, title, setting, brief, cast_json, read_text "
                "FROM pages WHERE book_id=? ORDER BY idx",
                (self.book_id,),
            ):
                idx = int(p["idx"])
                if start_idx is not None and idx < start_idx:
                    continue
                if end_idx is not None and idx > end_idx:
                    continue
                sr = db.scene_row(self.book_id, idx)
                score = sr.get("score") if sr else None
                if low_score_only and score is not None and score >= 4:
                    continue
                txt = markup.plain(p["read_text"] or "")
                hay = f"{p['brief'] or ''} {p['setting'] or ''} {txt}".lower()
                if q and q not in hay:
                    continue
                rows.append({
                    "idx": idx,
                    "chapter_idx": p["chapter_idx"],
                    "title": p["title"],
                    "setting": p["setting"],
                    "brief": p["brief"],
                    "cast": json.loads(p["cast_json"] or "[]"),
                    "score": score,
                    "text_snippet": txt[:260],
                })
                if len(rows) >= limit:
                    break
        return {"ok": True, "count": len(rows), "pages": rows, "image_paths": []}

    def inspect_page(self, page_idx: int) -> dict[str, Any]:
        """Inspect page text, brief, cast, latest critique, and current rendered image."""
        page = db.get_page(self.book_id, page_idx)
        if not page:
            return {"ok": False, "error": f"No page {page_idx}", "image_paths": []}
        sr = db.scene_row(self.book_id, page_idx)
        trace = db.scene_trace(self.book_id, page_idx) or {}
        img_bytes = self._resolve_base_bytes(page_idx, "current")
        paths: list[str] = []
        if img_bytes:
            p = self._save_png(img_bytes, f"page_{page_idx}_current")
            self._candidates["current"] = p
            paths.append(str(p))
        return {
            "ok": True,
            "page_idx": page_idx,
            "setting": page.get("setting"),
            "brief": page.get("brief"),
            "cast": json.loads(page.get("cast_json") or "[]"),
            "read_text_snippet": markup.plain(page.get("read_text") or "")[:700],
            "scene_status": (sr or {}).get("status"),
            "score": (sr or {}).get("score"),
            "recent_attempts": (trace.get("attempts") or [])[-3:],
            "spec_error": trace.get("spec_error"),
            "image_paths": paths,
        }

    def inspect_sheet(self, entity_id: str, variant_id: str = "default") -> dict[str, Any]:
        """Inspect one character/setting/prop reference sheet image and registry text."""
        reg = db.get_registry(self.book_id)
        ent = next((e for e in reg.get("entities") or [] if e.get("id") == entity_id), None)
        var = next((v for v in (ent or {}).get("variants") or [] if v.get("id") == variant_id), None)
        data = db.get_sheet(self.book_id, entity_id, variant_id)
        paths = [str(self._save_png(data, f"sheet_{entity_id}_{variant_id}"))] if data else []
        return {
            "ok": True,
            "entity_id": entity_id,
            "variant_id": variant_id,
            "appearance": (var or {}).get("appearance") or (ent or {}).get("base_appearance", ""),
            "sheet_prompt": (var or {}).get("sheet_prompt") or (ent or {}).get("base_sheet_prompt", ""),
            "has_sheet": bool(data),
            "image_paths": paths,
        }

    def inspect_spec_errors(self) -> dict[str, Any]:
        """Inspect stored scene attempts/traces for spec_error != 'none' and low-score pages."""
        findings: list[dict[str, Any]] = []
        with db.conn() as c:
            rows = c.execute(
                "SELECT idx, gen_id, attempt, mode, min_score, critique "
                "FROM scene_attempts WHERE book_id=? ORDER BY idx, gen_id, attempt",
                (self.book_id,),
            ).fetchall()
        for r in rows:
            if not r["critique"]:
                continue
            try:
                cj = json.loads(r["critique"])
            except json.JSONDecodeError:
                continue
            se = cj.get("spec_error") or {}
            layer = str(se.get("layer") or "none").lower()
            if layer != "none" or (r["min_score"] is not None and r["min_score"] < 4):
                findings.append({
                    "page_idx": r["idx"],
                    "gen_id": r["gen_id"],
                    "attempt": r["attempt"],
                    "mode": r["mode"],
                    "min_score": r["min_score"],
                    "spec_error": se if layer != "none" else None,
                    "issues": cj.get("issues", []),
                    "fix_hint": cj.get("fix_hint", ""),
                })
        return {"ok": True, "count": len(findings), "findings": findings[:50], "image_paths": []}

    # ---------------- plan & registry mutation tools ----------------

    def split_companion_entity(
        self,
        host_entity_id: str,
        companion_id: str,
        companion_name: str,
        companion_base_appearance: str,
        variants: list[dict[str, str]],
        cleaned_host_base_appearance: str,
    ) -> dict[str, Any]:
        """Split a companion/animal/form out of a host character into its own entity."""
        reg = db.get_registry(self.book_id)
        found = False
        for e in reg.get("entities") or []:
            if e.get("id") == host_entity_id:
                e["base_appearance"] = cleaned_host_base_appearance
                found = True
        if not found:
            return {"ok": False, "error": f"Host {host_entity_id!r} not found", "image_paths": []}
        reg["entities"] = [e for e in reg.get("entities", []) if e.get("id") != companion_id]
        reg["entities"].append({
            "id": companion_id,
            "type": "character",
            "name": companion_name,
            "aliases": [companion_name],
            "importance": 4,
            "summary": f"Companion split from {host_entity_id}",
            "canonical_details": companion_base_appearance,
            "base_appearance": companion_base_appearance,
            "variants": [
                {
                    "id": v.get("id", "default"),
                    "label": v.get("label", ""),
                    "appearance": v.get("appearance", companion_base_appearance),
                    "sheet_prompt": v.get("sheet_prompt") or v.get("appearance", companion_base_appearance),
                }
                for v in variants
            ],
        })
        db.save_registry(self.book_id, reg)
        return {
            "ok": True,
            "companion_id": companion_id,
            "variant_ids": [v.get("id", "default") for v in variants],
            "image_paths": [],
        }

    def prune_variant(self, entity_id: str, variant_id: str, reason: str = "") -> dict[str, Any]:
        """Remove an unused/erroneous variant from the registry and delete any stale sheet."""
        usage = db.variant_usage(self.book_id)
        used = usage.get((entity_id, variant_id), {}).get("pages", 0)
        if used > 0:
            return {"ok": False, "error": f"Refusing to prune {entity_id}/{variant_id}: used on {used} pages",
                    "image_paths": []}
        reg = db.get_registry(self.book_id)
        removed = False
        for e in reg.get("entities") or []:
            if e.get("id") == entity_id:
                before = len(e.get("variants") or [])
                e["variants"] = [v for v in (e.get("variants") or []) if v.get("id") != variant_id]
                removed = len(e["variants"]) < before
        db.save_registry(self.book_id, reg)
        db.delete_sheet(self.book_id, entity_id, variant_id)
        return {"ok": True, "removed": removed, "reason": reason, "image_paths": []}

    def update_page_plan(
        self,
        page_idx: int,
        cast_add: list[dict[str, str]] | None = None,
        cast_remove_entities: list[str] | None = None,
        new_brief: str | None = None,
    ) -> dict[str, Any]:
        """Update one page's planned cast and/or illustration brief."""
        page = db.get_page(self.book_id, page_idx)
        if not page:
            return {"ok": False, "error": f"No page {page_idx}", "image_paths": []}
        cast = json.loads(page.get("cast_json") or "[]")
        rem = set(cast_remove_entities or [])
        if rem:
            cast = [c for c in cast if c.get("entity_id") not in rem]
        existing = {(c.get("entity_id"), c.get("variant_id") or "default") for c in cast}
        for c in (cast_add or []):
            eid = c.get("entity_id")
            vid = c.get("variant_id") or "default"
            if eid and (eid, vid) not in existing:
                cast.append({"entity_id": eid, "variant_id": vid})
                existing.add((eid, vid))
        db.update_page_plan(
            self.book_id, page_idx,
            brief=new_brief,
            cast=cast if (cast_add or cast_remove_entities) else None,
        )
        return {"ok": True, "page_idx": page_idx, "cast_count": len(cast), "image_paths": []}

    def fix_spec_error_root_cause(
        self,
        page_idx: int,
        layer: str,
        reason: str = "",
        new_brief: str | None = None,
        entity_id: str | None = None,
        variant_id: str = "default",
        new_appearance: str | None = None,
        new_sheet_prompt: str | None = None,
    ) -> dict[str, Any]:
        """Fix the upstream source of truth for a `spec_error`: `brief`, `character`, or `sheet`."""
        layer_norm = (layer or "").strip().lower()
        if layer_norm == "brief":
            if not new_brief:
                return {"ok": False, "error": "new_brief required for layer='brief'", "image_paths": []}
            db.update_page_brief(self.book_id, page_idx, new_brief)
            return {"ok": True, "layer": "brief", "page_idx": page_idx, "image_paths": []}
        reg = db.get_registry(self.book_id)
        ent = next((e for e in reg.get("entities") or [] if e.get("id") == entity_id), None)
        if not ent:
            return {"ok": False, "error": f"entity {entity_id!r} not found", "image_paths": []}
        var = next((v for v in ent.get("variants") or [] if v.get("id") == variant_id), None)
        if layer_norm == "character":
            if not new_appearance:
                return {"ok": False, "error": "new_appearance required", "image_paths": []}
            if var is not None:
                var["appearance"] = new_appearance
            else:
                ent["base_appearance"] = new_appearance
            db.save_registry(self.book_id, reg)
            return {"ok": True, "layer": "character", "entity_id": entity_id,
                    "variant_id": variant_id, "image_paths": []}
        if layer_norm == "sheet":
            if new_sheet_prompt:
                if var is not None:
                    var["sheet_prompt"] = new_sheet_prompt
                else:
                    ent["base_sheet_prompt"] = new_sheet_prompt
                db.save_registry(self.book_id, reg)
            db.delete_sheet(self.book_id, entity_id, variant_id)
            return {"ok": True, "layer": "sheet", "entity_id": entity_id,
                    "variant_id": variant_id, "sheet_invalidated": True, "image_paths": []}
        return {"ok": False, "error": f"Unknown layer {layer!r}", "image_paths": []}

    def generate_opaque_sheet(
        self,
        entity_id: str,
        variant_id: str = "default",
        sheet_prompt: str | None = None,
        appearance: str | None = None,
    ) -> dict[str, Any]:
        """Generate and save a clean opaque neutral reference sheet using NB3 + style card."""
        book = db.get_book(self.book_id) or {"style": "watercolor"}
        reg = db.get_registry(self.book_id)
        ent = next((e for e in reg.get("entities") or [] if e.get("id") == entity_id), None)
        if not ent:
            return {"ok": False, "error": f"Entity {entity_id!r} not found", "image_paths": []}
        var = next((v for v in ent.get("variants") or [] if v.get("id") == variant_id), None)
        app = appearance or (var or {}).get("appearance") or ent.get("base_appearance", "")
        sp = sheet_prompt or (var or {}).get("sheet_prompt") or ent.get("base_sheet_prompt") or app
        style_text = scene._style_text(book.get("style") or "")
        sref = scene.style_anchor_bytes(book)
        member = {
            "entity_id": entity_id,
            "variant_id": variant_id,
            "type": ent.get("type", "character"),
            "appearance": app,
            "sheet_prompt": sp,
        }
        req = scene.sheet_gen_request(member, style_text, sref, None)
        if not req:
            return {"ok": False, "error": "Insufficient appearance/sheet prompt", "image_paths": []}
        with costs.run_as(f"book:{self.book_id}"):
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                tmp_out = Path(td) / "sheet.webp"
                gem.generate_image(
                    req["prompt"], refs=req["ref_bytes"] or None, out_path=tmp_out,
                    aspect=req["aspect"], size=SHEET_IMAGE_SIZE,
                    model=ROSTER_IMAGE_MODEL, thinking_level=SHEET_THINKING_LEVEL,
                )
                raw = tmp_out.read_bytes()
        comp = scene._compress(raw, 0, WEBP_QUALITY)
        db.save_sheet(self.book_id, entity_id, variant_id, comp)
        out_p = self._save_png(comp, f"sheet_{entity_id}_{variant_id}")
        return {"ok": True, "entity_id": entity_id, "variant_id": variant_id,
                "image_paths": [str(out_p)]}

    # ---------------- surgical repair / interactive chat tools ----------------

    def segment_defect(
        self,
        page_idx: int,
        target_desc: str,
        dilate_px: int = 24,
        bbox_pad_px: int = 0,
        candidate_id: str = "current",
    ) -> dict[str, Any]:
        """Segment a defect or object region into a dilated binary mask + crimson preview."""
        base_bytes = self._resolve_base_bytes(page_idx, candidate_id)
        if not base_bytes:
            return {"ok": False, "error": f"No image found for page {page_idx}", "image_paths": []}
        base_size = Image.open(io.BytesIO(base_bytes)).size
        with costs.run_as(f"book:{self.book_id}"):
            rgba = gem.segment_object(base_bytes, target_desc, aspect="3:2", size="1K", thinking_level="medium")
        mask_bytes = masks.alpha_to_binary_mask(
            rgba, threshold=32, dilate_px=dilate_px, bbox_pad_px=bbox_pad_px, target_size=base_size
        )
        cov = masks.mask_coverage(mask_bytes)
        overlay = masks.make_mask_overlay(base_bytes, mask_bytes)
        mask_id = f"mask_{page_idx}_{uuid.uuid4().hex[:6]}"
        mask_p = self.work_dir / f"{mask_id}.png"
        mask_p.write_bytes(mask_bytes)
        self._masks[mask_id] = mask_p
        ov_p = self._save_png(overlay, f"{mask_id}_overlay")
        return {
            "ok": True,
            "mask_id": mask_id,
            "coverage_pct": cov,
            "image_paths": [str(ov_p)],
        }

    def hard_mask_edit_page(
        self,
        page_idx: int,
        mask_id: str,
        instruction: str,
        ref_sheets: list[str] | None = None,
        base_candidate: str = "current",
    ) -> dict[str, Any]:
        """Edit ONLY inside `mask_id` using NB3 hard masking."""
        base_bytes = self._resolve_base_bytes(page_idx, base_candidate)
        mask_p = self._masks.get(mask_id)
        if not base_bytes or not mask_p or not mask_p.is_file():
            return {"ok": False, "error": "Missing base image or mask_id", "image_paths": []}
        sheets = self._sheet_bytes_map(ref_sheets, page_idx)[:12]
        with costs.run_as(f"book:{self.book_id}"):
            out_bytes = gem.hard_mask_edit(
                base_bytes, mask_p.read_bytes(), instruction, refs=sheets or None,
                size=IMAGE_SIZE, thinking_level="medium", model=PAGE_IMAGE_MODEL,
            )
        cid = f"cand_{page_idx}_{uuid.uuid4().hex[:6]}"
        cp = self._save_png(out_bytes, cid)
        self._candidates[cid] = cp
        return {"ok": True, "candidate_id": cid, "mode": "hard_mask_edit", "image_paths": [str(cp)]}

    def semantic_edit_page(
        self,
        page_idx: int,
        instruction: str,
        ref_sheets: list[str] | None = None,
        base_candidate: str = "current",
    ) -> dict[str, Any]:
        """Full-frame semantic edit (for pose/composition changes across the frame)."""
        base_bytes = self._resolve_base_bytes(page_idx, base_candidate)
        if not base_bytes:
            return {"ok": False, "error": f"No base image for page {page_idx}", "image_paths": []}
        sheets = self._sheet_bytes_map(ref_sheets, page_idx)[:13]
        refs = [base_bytes] + sheets
        sz, tl = scene.page_gen_params(len(refs))
        book = db.get_book(self.book_id) or {"style": "watercolor"}
        prompt = (
            f"{scene._style_text(book.get('style') or '')}\n\n"
            f"Image 1 is the current illustration to edit in place: {instruction}\n"
            "Preserve identity and composition outside what the instruction asks to change."
        )
        with costs.run_as(f"book:{self.book_id}"):
            out_p = self.work_dir / f"cand_{page_idx}_{uuid.uuid4().hex[:6]}.webp"
            gem.generate_image(
                prompt, refs=refs, out_path=out_p, aspect="3:2",
                size=sz, thinking_level="medium" if len(refs) > 8 else tl,
                model=PAGE_IMAGE_MODEL,
            )
        cid = out_p.stem
        self._candidates[cid] = out_p
        return {"ok": True, "candidate_id": cid, "mode": "semantic_edit", "image_paths": [str(out_p)]}

    def regenerate_page(self, page_idx: int, fix: str = "") -> dict[str, Any]:
        """Fresh generation for `page_idx` using full NB3 context + Wave-0 style card."""
        ctx = scene.build_scene_context(self.book_id, page_idx)
        st = scene.new_scene_state()
        st["fix"] = fix or ""
        req = scene.build_round_request(ctx, st, {})
        with costs.run_as(f"book:{self.book_id}"):
            out_p = self.work_dir / f"cand_{page_idx}_{uuid.uuid4().hex[:6]}.webp"
            gem.generate_image(
                req["prompt"], refs=req["ref_bytes"], out_path=out_p, aspect="3:2",
                size=req["size"], thinking_level=req["thinking_level"], model=req["model"],
            )
        cid = out_p.stem
        self._candidates[cid] = out_p
        return {"ok": True, "candidate_id": cid, "mode": "fresh", "image_paths": [str(out_p)]}

    def verify_page_fix(self, page_idx: int, candidate_id: str, defect: str) -> dict[str, Any]:
        """Run `gemini-3.8-flash` medium FIX_VERIFY + full scene critique on `candidate_id`."""
        cp = self._candidates.get(candidate_id)
        if not cp or not cp.is_file():
            return {"ok": False, "error": f"Unknown candidate_id {candidate_id!r}", "image_paths": []}
        cand_bytes = cp.read_bytes()
        ctx = scene.build_scene_context(self.book_id, page_idx)
        with costs.run_as(f"book:{self.book_id}"):
            ver = scene._verify_fix(cand_bytes, defect)
            crit = gem.critique_image(
                cand_bytes, scene.critique_prompt(ctx),
                refs=ctx["ref_bytes"], ref_labels=ctx["ref_labels"],
                schema=scene.SCENE_CRITIQUE_SCHEMA, tries=2,
                lite_brief=scene.critique_prompt_lite(ctx),
            )
        mn, avg, _ = scene.score_critique(crit)
        return {
            "ok": True,
            "candidate_id": candidate_id,
            "resolved": bool(ver.get("resolved", True)),
            "still_present": ver.get("still_present", ""),
            "score": mn,
            "avg": avg,
            "verdict": crit.get("verdict"),
            "issues": crit.get("issues", []),
            "image_paths": [],
        }

    def commit_page_candidate(
        self,
        page_idx: int,
        candidate_id: str,
        score: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Store `candidate_id` into `scenes` and `scene_gens` for `page_idx`."""
        cp = self._candidates.get(candidate_id)
        if not cp or not cp.is_file():
            return {"ok": False, "error": f"Unknown candidate_id {candidate_id!r}", "image_paths": []}
        data = scene._compress(cp.read_bytes(), SCENE_MAXW, WEBP_QUALITY)
        ctx = scene.build_scene_context(self.book_id, page_idx)
        gen_id = db.next_gen_id(self.book_id, page_idx)
        trace = {
            "states": ctx["states"],
            "agent_note": note,
            "chosen": 1,
            "attempts": [{"n": 1, "mode": "agent_edit", "min": score}],
        }
        db.scene_store(self.book_id, page_idx, data, score, trace=json.dumps(trace))
        db.scene_attempt_add(
            self.book_id, page_idx, gen_id, 1, "agent_edit", note or "agent interactive edit",
            scene._compress(data, scene.DEBUG_MAXW, scene.DEBUG_QUALITY),
            json.dumps({"note": note, "min": score}), score, score,
        )
        db.scene_gen_add(
            self.book_id, page_idx, gen_id, ctx["page"]["brief"],
            json.dumps(ctx["states"]), 1, score,
        )
        return {"ok": True, "page_idx": page_idx, "gen_id": gen_id, "score": score, "image_paths": []}

    def stage_batch_redraws(self, redraws: list[dict[str, Any]]) -> dict[str, Any]:
        """Stage batch redraw/revise items in `batch_page_state` via `db.bake_stage_redraws`."""
        n = db.bake_stage_redraws(self.book_id, redraws)
        return {"ok": True, "staged": n, "image_paths": []}


def _attach_ag_images(res: dict[str, Any]) -> dict[str, Any]:
    from google.antigravity import Image as AGImage

    out = {k: v for k, v in res.items() if k != "image_paths"}
    imgs = [AGImage.from_file(p) for p in res.get("image_paths", []) if Path(p).is_file()]
    if imgs:
        out["attached_images"] = imgs
    return out


def make_antigravity_tools(tb: StoryToolbox, mode: str = "chat") -> list[Any]:
    """Return typed callable tools bound to `tb` for `prebatch`, `triage`, or `chat`."""

    def get_registry_summary() -> dict[str, Any]:
        """Return character, variant, prop, and setting summary with page counts."""
        return _attach_ag_images(tb.get_registry_summary())

    def search_book_pages(query: str = "", start_idx: int | None = None,
                          end_idx: int | None = None, low_score_only: bool = False) -> dict[str, Any]:
        """Search pages in this book by keyword, page index range, or low quality score."""
        return _attach_ag_images(tb.search_book_pages(
            query=query, start_idx=start_idx, end_idx=end_idx, low_score_only=low_score_only))

    def inspect_page(page_idx: int) -> dict[str, Any]:
        """Inspect one page's brief, source text, critiques, and current picture."""
        return _attach_ag_images(tb.inspect_page(page_idx))

    def inspect_sheet(entity_id: str, variant_id: str = "default") -> dict[str, Any]:
        """Inspect one character/setting/prop reference sheet image and text."""
        return _attach_ag_images(tb.inspect_sheet(entity_id, variant_id))

    def split_companion_entity(host_entity_id: str, companion_id: str, companion_name: str,
                               companion_base_appearance: str, variants: list[dict[str, str]],
                               cleaned_host_base_appearance: str) -> dict[str, Any]:
        """Split a companion/animal/form out of a host character into its own entity."""
        return _attach_ag_images(tb.split_companion_entity(
            host_entity_id, companion_id, companion_name,
            companion_base_appearance, variants, cleaned_host_base_appearance))

    def prune_variant(entity_id: str, variant_id: str, reason: str = "") -> dict[str, Any]:
        """Remove an unused 0-page erroneous/leaked variant from the registry."""
        return _attach_ag_images(tb.prune_variant(entity_id, variant_id, reason))

    def update_page_plan(page_idx: int, cast_add: list[dict[str, str]] | None = None,
                         cast_remove_entities: list[str] | None = None,
                         new_brief: str | None = None) -> dict[str, Any]:
        """Update a page's cast list and/or illustration brief."""
        return _attach_ag_images(tb.update_page_plan(page_idx, cast_add, cast_remove_entities, new_brief))

    def generate_opaque_sheet(entity_id: str, variant_id: str = "default",
                              sheet_prompt: str | None = None, appearance: str | None = None) -> dict[str, Any]:
        """Draw and save a clean opaque neutral reference sheet."""
        return _attach_ag_images(tb.generate_opaque_sheet(entity_id, variant_id, sheet_prompt, appearance))

    def inspect_spec_errors() -> dict[str, Any]:
        """Inspect pages with critic `spec_error` flags or low scores."""
        return _attach_ag_images(tb.inspect_spec_errors())

    def fix_spec_error_root_cause(page_idx: int, layer: str, reason: str = "",
                                  new_brief: str | None = None, entity_id: str | None = None,
                                  variant_id: str = "default", new_appearance: str | None = None,
                                  new_sheet_prompt: str | None = None) -> dict[str, Any]:
        """Fix the upstream source of truth (`brief`, `character`, or `sheet`) for a `spec_error`."""
        return _attach_ag_images(tb.fix_spec_error_root_cause(
            page_idx, layer, reason, new_brief, entity_id, variant_id, new_appearance, new_sheet_prompt))

    def segment_defect(page_idx: int, target_desc: str, dilate_px: int = 24,
                       bbox_pad_px: int = 0, candidate_id: str = "current") -> dict[str, Any]:
        """Segment a defect/object into a binary mask + crimson preview before hard-mask editing."""
        return _attach_ag_images(tb.segment_defect(
            page_idx, target_desc, dilate_px, bbox_pad_px, candidate_id))

    def hard_mask_edit_page(page_idx: int, mask_id: str, instruction: str,
                            ref_sheets: list[str] | None = None,
                            base_candidate: str = "current") -> dict[str, Any]:
        """Surgically edit ONLY white pixels in `mask_id` while preserving the rest of the image."""
        return _attach_ag_images(tb.hard_mask_edit_page(
            page_idx, mask_id, instruction, ref_sheets, base_candidate))

    def semantic_edit_page(page_idx: int, instruction: str,
                           ref_sheets: list[str] | None = None,
                           base_candidate: str = "current") -> dict[str, Any]:
        """Edit an illustration across the full frame (best for pose or layout changes)."""
        return _attach_ag_images(tb.semantic_edit_page(
            page_idx, instruction, ref_sheets, base_candidate))

    def regenerate_page(page_idx: int, fix: str = "") -> dict[str, Any]:
        """Regenerate a page freshly with full reference sheets and optional fix guidance."""
        return _attach_ag_images(tb.regenerate_page(page_idx, fix))

    def verify_page_fix(page_idx: int, candidate_id: str, defect: str) -> dict[str, Any]:
        """Check whether `defect` is resolved and critique `candidate_id`."""
        return _attach_ag_images(tb.verify_page_fix(page_idx, candidate_id, defect))

    def commit_page_candidate(page_idx: int, candidate_id: str,
                              score: float | None = None, note: str = "") -> dict[str, Any]:
        """Save `candidate_id` as the active illustration for `page_idx`."""
        return _attach_ag_images(tb.commit_page_candidate(page_idx, candidate_id, score, note))

    def stage_batch_redraws(redraws: list[dict[str, Any]]) -> dict[str, Any]:
        """Queue diagnosed pages for the next batch redraw/revise round."""
        return _attach_ag_images(tb.stage_batch_redraws(redraws))

    if mode == "prebatch":
        return [
            get_registry_summary,
            search_book_pages,
            inspect_sheet,
            split_companion_entity,
            prune_variant,
            update_page_plan,
            generate_opaque_sheet,
        ]
    if mode == "triage":
        return [
            inspect_spec_errors,
            search_book_pages,
            inspect_page,
            inspect_sheet,
            fix_spec_error_root_cause,
            stage_batch_redraws,
        ]
    return [
        inspect_page,
        inspect_sheet,
        get_registry_summary,
        update_page_plan,
        segment_defect,
        hard_mask_edit_page,
        semantic_edit_page,
        regenerate_page,
        verify_page_fix,
        commit_page_candidate,
    ]
