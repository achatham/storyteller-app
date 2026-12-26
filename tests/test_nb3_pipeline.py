"""Offline unit tests for Nano Banana 3 pipeline, masks, batch bake, style cards, and toolbox."""
from __future__ import annotations

import base64
import importlib
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image


def _make_png(color=(120, 140, 160), size=(64, 64), mode="RGB") -> bytes:
    im = Image.new(mode, size, color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_webp(color=(120, 140, 160), size=(64, 64)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="WEBP")
    return buf.getvalue()


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("STORY_COST_DB", str(tmp_path / "costs.db"))
    monkeypatch.setenv("STORY_APP_DB", str(tmp_path / "storyteller.db"))
    monkeypatch.setenv("STORY_AGENT_SESSIONS", str(tmp_path / "agent_sessions"))

    import pipeline.config as cfg
    import pipeline.costs as costs
    import webapp.db as db
    import webapp.style_refs as style_refs
    import webapp.scene as scene
    import webapp.cover as cover
    import webapp.batch_bake as bb

    for mod in (cfg, costs, db, style_refs, scene, cover, bb):
        importlib.reload(mod)
    db.init()
    return SimpleNamespace(
        tmp_path=tmp_path, cfg=cfg, costs=costs, db=db,
        style_refs=style_refs, scene=scene, cover=cover, bb=bb,
    )


def test_nb3_costs_pricing_and_migration(tmp_path, monkeypatch):
    legacy_db = tmp_path / "legacy_costs.db"
    c = sqlite3.connect(str(legacy_db))
    c.execute(
        "CREATE TABLE usage(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, run TEXT, "
        "model TEXT, kind TEXT, input_tokens INTEGER, output_tokens INTEGER, "
        "total_tokens INTEGER, images INTEGER, cost_usd REAL, batch INTEGER DEFAULT 0)"
    )
    c.execute(
        "INSERT INTO usage(ts,run,model,kind,input_tokens,output_tokens,total_tokens,images,cost_usd,batch) "
        "VALUES (1.0,'book:1','gemini-nano-banana-3','image',0,1120,1120,1,0.0336,0)"
    )
    c.commit()
    c.close()

    monkeypatch.setenv("STORY_COST_DB", str(legacy_db))
    import pipeline.costs as costs
    importlib.reload(costs)

    assert costs.cost_for("gemini-nano-banana-3", 0, 0, batch=False, image_tokens=1120) == pytest.approx(0.0336)
    assert costs.cost_for("gemini-nano-banana-3", 0, 0, batch=True, image_tokens=1680) == pytest.approx(0.0252)
    assert costs.cost_for("gemini-nano-banana-3", 0, 0, batch=True, image_tokens=3780) == pytest.approx(0.0567)

    c_split = costs.record(
        "gemini-nano-banana-3", "image", 1_000_000, 1_000_000, None,
        images=1, run="book:2", batch=False, thought_tokens=1_000_000, image_tokens=1_000_000,
    )
    assert c_split == pytest.approx(1.50 + 7.50 + 7.50 + 30.00)
    assert "gemini-nano-banana-3" in costs.report(run="book:2")


def test_masks_dilation_coverage_and_classify():
    from pipeline import masks

    im = Image.new("RGBA", (100, 80), (0, 0, 0, 0))
    for y in range(30, 50):
        for x in range(40, 60):
            im.putpixel((x, y), (255, 0, 0, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    rgba = buf.getvalue()

    tight = masks.alpha_to_binary_mask(rgba, threshold=32, dilate_px=0, bbox_pad_px=0)
    dilated = masks.alpha_to_binary_mask(rgba, threshold=32, dilate_px=10, bbox_pad_px=0)
    padded = masks.alpha_to_binary_mask(rgba, threshold=32, dilate_px=10, bbox_pad_px=20)
    assert 0.0 < masks.mask_coverage(tight) < masks.mask_coverage(dilated) < masks.mask_coverage(padded)

    ov = masks.make_mask_overlay(_make_png(size=(100, 80)), dilated)
    ov_im = Image.open(io.BytesIO(ov))
    assert ov_im.size == (100, 80)

    assert masks.classify_repair_mode("move him to the left side", "") == "semantic"
    assert masks.classify_repair_mode("flashlight beam extends too far", "") == "hard_mask_expanded"
    assert masks.classify_repair_mode("extra 6th finger on left hand", "") == "hard_mask"


def test_gem_usage_and_batch_jsonl_entries(env_db):
    import pipeline.gem as gem
    importlib.reload(gem)

    # GenerateContent quirk: candidatesTokenCount > image_tokens with omitted TEXT entry
    resp = gem.BatchResponse({
        "candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 500,
            "thoughtsTokenCount": 200,
            "candidatesTokenCount": 1800,
            "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1680}],
        },
    })
    pin, pout, thought, img_tok, _ = gem._extract_usage_counts(resp, images=1, size_hint="2K")
    assert (pin, pout, thought, img_tok) == (500, 120, 200, 1680)

    base = _make_png(size=(32, 32))
    mask = _make_png(color=255, size=(32, 32), mode="L")
    ref = _make_webp()

    e_std = gem._batch_request_entry({
        "key": "p1", "prompt": "draw cat", "ref_bytes": [ref], "aspect": "3:2",
        "size": "2K", "thinking_level": "minimal",
    }, "gemini-nano-banana-3")["request"]
    assert e_std["generationConfig"]["imageConfig"] == {"imageSize": "2K", "aspectRatio": "3:2"}
    assert e_std["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}

    e_seg = gem._batch_request_entry({
        "key": "seg1", "base_image_bytes": base, "prompt": "cut out owl",
        "background": "TRANSPARENT", "size": "1K", "thinking_level": "medium",
    }, "gemini-nano-banana-3")["request"]
    assert e_seg["generationConfig"]["imageConfig"]["background"] == "TRANSPARENT"

    e_mask = gem._batch_request_entry({
        "key": "m1", "base_image_bytes": base, "mask_bytes": mask,
        "prompt": "fix window", "ref_bytes": [ref], "size": "2K", "thinking_level": "medium",
    }, "gemini-nano-banana-3")["request"]
    parts = e_mask["contents"][0]["parts"]
    assert parts[0]["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
    assert parts[1]["imageMetadata"] == {"referenceType": "MASK"}
    assert base64.b64decode(parts[1]["inlineData"]["data"])[:8] == b"\x89PNG\r\n\x1a\n"

    e_up = gem._batch_request_entry({
        "key": "u1", "refs": [base], "task": "UPSCALE", "size": "4K", "prompt": "ignored",
    }, "gemini-nano-banana-3")["request"]
    assert e_up["generationConfig"]["responseModalities"] == ["IMAGE"]
    assert e_up["generationConfig"]["imageConfig"] == {"imageSize": "4K", "task": "UPSCALE"}
    assert "thinkingConfig" not in e_up["generationConfig"]
    assert all("text" not in p for p in e_up["contents"][0]["parts"])


def test_role_prompts_crowd_promotion_cover_and_spec_error(env_db, monkeypatch):
    from pipeline import run as prun

    db, scene, cover = env_db.db, env_db.scene, env_db.cover
    monkeypatch.setattr(scene, "_character_states", lambda *a, **k: {})
    bid = db.create_book("Book", "Author", "b.pdf", "shaded_fantasy", 200, "application/pdf", b"%PDF")
    db.save_style_medium_ref("shaded_fantasy", _make_webp((10, 20, 30)))

    entities = [{"id": f"c{i}", "type": "character", "name": f"Char{i}", "importance": 3,
                 "base_appearance": f"desc {i}", "variants": []} for i in range(11)]
    entities.append({"id": "great_hall", "type": "setting", "name": "Great Hall", "importance": 5,
                     "base_appearance": "vast vaulted hall", "variants": []})
    db.save_registry(bid, {"entities": entities})
    for i in range(11):
        db.save_sheet(bid, f"c{i}", "default", _make_webp((i * 15, 20, 30)))
    db.save_sheet(bid, "great_hall", "default", _make_webp((90, 90, 90)))

    cast = [{"entity_id": f"c{i}", "variant_id": "default"} for i in range(11)] + [
        {"entity_id": "great_hall", "variant_id": "default", "view": "high_table"}
    ]
    db.save_sheet(bid, "great_hall", "__v_high_table", _make_webp((99, 88, 77)))
    db.add_page(bid, 0, 0, "P0", "Read text", "Great Hall", "Initial brief", cast, "")

    ctx = scene.build_scene_context(bid, 0)
    assert ctx["style_ref_bytes"] is not None
    assert len(ctx["ref_bytes"]) == 12  # 11 chars + 1 setting; + 1 style + 1 hero = 14
    assert ctx["setting_key"] == ("great_hall", "high_table")

    rq = scene.build_round_request(ctx, scene.new_scene_state(), {},
                                   hero_anchor={"bytes": _make_webp((5, 5, 5)), "label": "p -1"})
    assert len(rq["ref_bytes"]) == 14
    assert rq["size"] == "2K"
    assert rq["thinking_level"] == "medium"  # >8 refs crowd promotion
    assert "[STYLE/MEDIUM ONLY]" in rq["prompt"]
    assert "[IDENTITY ONLY]" in rq["prompt"]
    assert "[SETTING CONTINUITY ONLY]" in rq["prompt"]

    # Small cast uses 2K + minimal
    p = prun.build_scene_prompt(ctx["spread"], ctx["members"][:2], ctx["ref_members"][:2],
                                ctx["style_text"], has_style_ref=True)
    assert "[STYLE/MEDIUM ONLY]" in p
    assert scene.page_gen_params(4) == ("2K", "minimal")
    assert scene.page_gen_params(9) == ("2K", "medium")

    # 3-layer apply_spec_error
    st = scene.new_scene_state()
    trace = {}
    assert scene.apply_spec_error(
        bid, ctx, {"spec_error": {"layer": "brief", "suggested_fix": "Fixed brief", "contradiction": "x"}},
        st, trace, 0, persist_db=True,
    ) == "brief"
    assert db.get_page(bid, 0)["brief"] == "Fixed brief"
    # once per layer
    assert scene.apply_spec_error(
        bid, ctx, {"spec_error": {"layer": "brief", "suggested_fix": "Second brief"}},
        st, trace, 0, persist_db=True,
    ) is None
    assert scene.apply_spec_error(
        bid, ctx, {"spec_error": {"layer": "character", "contradiction": "Char0 wears green",
                                  "suggested_fix": "green tunic"}},
        st, trace, 0, persist_db=True,
    ) == "character"
    reg_after = db.get_registry(bid)
    assert reg_after["entities"][0]["base_appearance"] == "green tunic"
    assert scene.apply_spec_error(
        bid, ctx, {"spec_error": {"layer": "sheet", "contradiction": "Char1 sheet bad",
                                  "suggested_fix": "clean full body Char1"}},
        st, trace, 0, persist_db=True,
    ) == "sheet"
    assert not db.has_sheet(bid, "c1", "default")

    # Cover batch request excludes style card from sheet_refs
    cover.gem = cover.gem  # imported cleanly
    # Avoid live plan LLM call by monkeypatching _plan
    original_plan = cover._plan
    try:
        cover._plan = lambda *a, **kw: {
            "characters": [{"name": "Char0", "look": "default"}],
            "scene": "Char0 standing heroically in front of the Great Hall.",
        }
        creq = cover.build_cover_request(bid)
        assert creq is not None
        assert creq["has_style_ref"] is True
        assert len(creq["ref_bytes"]) == 2  # style_card + Char0 sheet
        assert len(creq["sheet_refs"]) == 1  # sheet_refs excludes style_card
    finally:
        cover._plan = original_plan


def test_batch_bake_non_burn_setting_scope_and_hard_mask(env_db, monkeypatch):
    import pipeline.gem as gem
    import pipeline.masks as masks

    db, scene, bb = env_db.db, env_db.scene, env_db.bb
    bid = db.create_book("Book2", "Author2", "b2.pdf", "watercolor", 200, "application/pdf", b"%PDF")
    db.save_style_medium_ref("watercolor", _make_webp((20, 40, 60)))
    db.save_registry(bid, {"entities": [
        {"id": "lyra", "type": "character", "name": "Lyra", "importance": 5, "base_appearance": "girl", "variants": []},
        {"id": "corridor", "type": "setting", "name": "Corridor", "importance": 4, "base_appearance": "stone hall", "variants": []},
        {"id": "office", "type": "setting", "name": "Office", "importance": 4, "base_appearance": "warm wood room", "variants": []},
    ]})
    db.save_sheet(bid, "lyra", "default", _make_webp((1, 2, 3)))
    db.save_sheet(bid, "corridor", "default", _make_webp((4, 5, 6)))
    db.save_sheet(bid, "office", "default", _make_webp((7, 8, 9)))

    for idx in (0, 1, 2):
        db.add_page(bid, idx, 0, f"P{idx}", "text", "Corridor", "in corridor",
                    [{"entity_id": "lyra", "variant_id": "default"},
                     {"entity_id": "corridor", "variant_id": "default"}], "")
    db.add_page(bid, 3, 0, "P3", "text", "Office", "in office",
                [{"entity_id": "lyra", "variant_id": "default"},
                 {"entity_id": "office", "variant_id": "default"}], "")
    db.bps_init(bid, [0, 1, 2, 3])

    counts = bb._count_setting_pages(bid)
    assert counts[("corridor", "")] == 3
    assert counts[("office", "")] == 1

    # Non-burn attempt counter on ImageRefused
    runs = {i: bb._build_page_run(bid, i) for i in (0, 1, 3)}
    monkeypatch.setattr(bb.batchjob, "submit_image_batch", lambda *a, **k: "jobs/1")
    monkeypatch.setattr(bb.batchjob, "collect_image_batch", lambda *a, **k: {
        "0": _make_webp((9, 9, 9)),
        "1": gem.ImageRefused("blocked: IMAGE_SAFETY"),
        "3": _make_webp((8, 8, 8)),
    })
    monkeypatch.setattr(gem, "rewrite_prompt_safely", lambda p, r: "SAFE PROMPT")

    anchors = {("corridor", ""): {"bytes": _make_webp((44, 55, 66)), "label": "same setting on p -1"}}
    bb._run_generate(bid, 0, runs, [0, 1, 3], setting_anchors=anchors)

    assert runs[0].attempt == 1
    assert runs[1].attempt == 0  # policy refusal did NOT burn attempt
    assert runs[1].state["safe_prompt"] == "SAFE PROMPT"
    # Setting-scoped anchor used for p0 (corridor), NOT p3 (office)
    assert anchors[("corridor", "")]["bytes"] in runs[0].req["ref_bytes"]
    assert anchors[("corridor", "")]["bytes"] not in runs[3].req["ref_bytes"]

    # Batch Round-2 hard-mask coverage guard: excessive mask (>65%) falls back to semantic edit
    runs[0].state["draft"] = _make_png(size=(256, 256))
    runs[0].state["pending_defect"] = "extra goblet on table"
    runs[0].state["edit_instr"] = "remove extra goblet"
    # Mock segmentation returning almost entire white alpha (>65%) -> fallback
    big_rgba = _make_png(color=(255, 0, 0, 255), size=(256, 256), mode="RGBA")
    monkeypatch.setattr(bb.batchjob, "run_image_batch", lambda *a, **k: {"0": big_rgba})
    bb._prepare_round_masks(bid, 1, runs, [0])
    assert runs[0].state["mask_bytes"] is None

    # Valid small cutout (~5.1% after 24px dilation on 256x256) attaches hard mask
    small = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    for y in range(120, 130):
        for x in range(120, 130):
            small.putpixel((x, y), (255, 0, 0, 255))
    sbuf = io.BytesIO()
    small.save(sbuf, "PNG")
    monkeypatch.setattr(bb.batchjob, "run_image_batch", lambda *a, **k: {"0": sbuf.getvalue()})
    bb._prepare_round_masks(bid, 2, runs, [0])
    assert runs[0].state["mask_bytes"] is not None
    assert 0.5 <= masks.mask_coverage(runs[0].state["mask_bytes"]) <= 65.0
    mreq = scene.build_round_request(runs[0].ctx, runs[0].state, {})
    assert mreq["mode"] == "hard_mask_edit"
    assert mreq["mask_bytes"] == runs[0].state["mask_bytes"]

    # Minimal picture-only fallback score when full critique failed but style_text exists
    monkeypatch.setattr(bb, "_compress", lambda data, w, q: data)
    monkeypatch.setattr(scene, "_minimal_score", lambda data, td, st: {
        "physical": 4, "style_ok": 5, "no_stray_text": 5, "issues": [],
    })
    pr_min = bb._build_page_run(bid, 3)
    pr_min.cand = _make_webp((11, 22, 33))
    pr_min.attempt = 1
    bb._finalise_page(bid, pr_min)
    assert db.bps_get(bid, 3)["best_score"] == 4


def test_curated_style_cards_and_agent_toolbox(env_db):
    from webapp.agent import StoryToolbox

    db, style_refs = env_db.db, env_db.style_refs
    assert not style_refs.has_white_border(_make_webp((30, 40, 50)))
    assert style_refs.has_white_border(_make_webp((250, 250, 250)))

    # Verify all 9 curated Wave 0 style cards exist and are borderless
    for key in style_refs.CURATED_STYLES:
        p = style_refs.STYLE_REF_DIR / f"{key}.webp"
        assert p.is_file(), f"Missing curated style card: {p}"
        assert not style_refs.has_white_border(p.read_bytes()), f"White border on {p}"

    bid = db.create_book("Compass", "Pullman", "gc.epub", "graphic_novel_painted", 200, "application/epub+zip", b"EPUB")
    db.agent_session_upsert(bid, "prebatch", "conv-123", {"step": "ok"})
    sess = db.agent_session_get(bid, "prebatch")
    assert sess and sess["session_id"] == "conv-123" and sess["state"]["step"] == "ok"
    db.save_registry(bid, {"entities": [{
        "id": "lyra", "type": "character", "name": "Lyra", "importance": 5,
        "base_appearance": "girl with her daemon Pantalaimon (ermine or moth)",
        "variants": [
            {"id": "default", "label": "Jordan", "appearance": "wool skirt", "sheet_prompt": "girl"},
            {"id": "infant", "label": "baby", "appearance": "baby"},
        ],
    }]})
    db.add_page(bid, 0, 0, "Ch1", "Lyra whispered to Pan", "Jordan", "Lyra listens",
                [{"entity_id": "lyra", "variant_id": "default"}], "")

    tb = StoryToolbox(bid)
    summary = tb.get_registry_summary()
    assert len(summary["entities"]) == 1
    assert tb.split_companion_entity(
        "lyra", "pantalaimon", "Pantalaimon", "shape-shifting daemon",
        [{"id": "moth", "label": "moth", "appearance": "tiny brown moth"}],
        "girl in wool skirt",
    )["ok"]
    assert tb.prune_variant("lyra", "infant", "prequel leak")["removed"]
    # Used variant cannot be pruned
    assert not tb.prune_variant("lyra", "default", "used")["ok"]
    assert tb.update_page_plan(0, cast_add=[{"entity_id": "pantalaimon", "variant_id": "moth"}],
                               new_brief="Lyra listens with tiny moth Pan")["ok"]
    assert db.get_page(bid, 0)["brief"] == "Lyra listens with tiny moth Pan"
    assert tb.fix_spec_error_root_cause(0, "character", entity_id="pantalaimon", variant_id="moth",
                                        new_appearance="palm-sized dark brown moth")["ok"]
    assert tb.stage_batch_redraws([{"idx": 0, "action": "regenerate"}])["staged"] == 1


def test_backfill_targets_no_regression_and_budget_guard(env_db, monkeypatch):
    import webapp.backfill_nb3 as bf

    importlib.reload(bf)
    db, costs = env_db.db, env_db.costs
    bid = db.create_book("Test", "Auth", "t.pdf", "watercolor", 200, "application/pdf", b"%PDF")
    db.save_style_medium_ref("watercolor", _make_webp((15, 25, 35)))
    db.save_registry(bid, {"entities": [
        {"id": "c_missing", "type": "character", "name": "Missy", "importance": 4,
         "base_appearance": "red coat", "variants": []},
        {"id": "c_manual", "type": "character", "name": "Manny", "importance": 4,
         "base_appearance": "blue hat", "variants": []},
        {"id": "c_bad", "type": "character", "name": "Bad", "importance": 3,
         "base_appearance": "green cloak", "variants": []},
    ]})
    # Manual EDIT sheet must never be collected
    db.save_sheet(bid, "c_manual", "default", _make_webp((1, 1, 1)))
    db.sheet_gen_add(bid, "c_manual", "default", 1, "EDIT (gemini): manual fix", 1, None)
    # Low-score non-EDIT sheet must be collected
    db.save_sheet(bid, "c_bad", "default", _make_webp((2, 2, 2)))
    db.sheet_gen_add(bid, "c_bad", "default", 1, "green cloak", 1, 2.0)

    db.add_page(bid, 0, 0, "P0", "text", "Room", "Brief",
                [{"entity_id": "c_missing", "variant_id": "default"}], "")
    old_img = _make_webp((50, 60, 70))
    db.scene_store(bid, 0, old_img, 3.0)

    sheets = bf.collect_sheet_targets([bid])
    keys = {(t["member"]["entity_id"], t["member"]["variant_id"]) for t in sheets}
    assert ("c_missing", "default") in keys
    assert ("c_bad", "default") in keys
    assert ("c_manual", "default") not in keys

    nulls, redraws = bf.collect_page_targets([bid])
    assert nulls == [] and len(redraws) == 1 and redraws[0]["idx"] == 0

    # Strict no-regression gate: worse score leaves existing image intact
    monkeypatch.setattr(env_db.scene, "_ensure_sheet", lambda *a, **k: None)
    ctx = env_db.scene.build_scene_context(bid, 0)
    assert not bf._maybe_store_improved_page(
        bid, 0, _make_webp((99, 99, 99)), 2, 2.0, 3.0, ctx, {"prompt": "p"}, {}, "fresh"
    )
    assert db.scene_data(bid, 0) == old_img
    # Strictly higher score replaces image
    new_img = _make_webp((88, 77, 66))
    monkeypatch.setattr(bf.scene, "_compress", lambda d, w, q: d)
    assert bf._maybe_store_improved_page(
        bid, 0, new_img, 5, 5.0, 3.0, ctx, {"prompt": "p"}, {}, "fresh"
    )
    assert db.scene_data(bid, 0) == new_img and db.scene_score(bid, 0) == 5

    # Delta budget guard halts before overshoot
    state_file = env_db.tmp_path / "bf_state.json"
    st = bf.load_state(state_file)
    guard = bf.BudgetGuard(st, budget_usd=0.05, state_file=state_file)
    assert guard.allow(0.04, "step1")
    costs.record("gemini-3.8-flash", "critique", 10_000, 10_000, run="book:1")
    assert not guard.allow(0.02, "step2")

