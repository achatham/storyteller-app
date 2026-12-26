"""Curated borderless, character-free medium specimens for Wave 0 Style Lock."""
from __future__ import annotations

import argparse
import io
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from pipeline import costs, gem
from pipeline.config import SHEET_IMAGE_SIZE, SHEET_THINKING_LEVEL, STYLES

from . import db

CURATED_STYLES = (
    "graphic_novel_painted",
    "shaded_fantasy",
    "gouache_matte",
    "cel_shaded",
    "crayon_childlike",
    "oil_painterly",
    "bold_picturebook",
    "watercolor",
    "ink_and_wash",
)

STYLE_REF_DIR = Path(__file__).resolve().parent / "static" / "style_refs"

_SPECIMEN_SCENES = {
    "graphic_novel_painted": "an empty lantern-lit cobbled alley under twilight gables with puddles and lush ivy",
    "shaded_fantasy": "an empty mossy stone archway opening onto an enchanted sunlit silver-beech glade",
    "gouache_matte": "an empty cozy cottage windowsill overlooking rolling misty hills with tea pots and books",
    "cel_shaded": "an empty sunny hilltop windmill overlooking bright fields and drifting fluffy clouds",
    "crayon_childlike": "an empty cheerful garden path leading to a crooked treehouse under a bright sun",
    "oil_painterly": "an empty golden-hour coastal bluff overlooking gleaming ocean waves and distant cliffs",
    "bold_picturebook": "an empty bright park pond surrounded by stylized trees, stepping stones, and tulips",
    "watercolor": "an empty warm wooden footbridge over a sunlit babbling brook framed by wildflowers",
    "ink_and_wash": "an empty storybook brick courtyard garden with an iron gate, lantern, and climbing roses",
}


def has_white_border(
    img_bytes: bytes,
    margin_px: int = 8,
    white_thresh: int = 240,
    frac: float = 0.65,
) -> bool:
    """Return True if any outer edge strip contains predominantly near-white pixels."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(img_bytes))).convert("RGB")
    arr = np.asarray(im, dtype=np.uint8)
    h, w, _ = arr.shape
    if h == 0 or w == 0:
        return True
    m = max(1, min(int(margin_px), h // 4, w // 4))
    near_white = (arr[:, :, 0] >= white_thresh) & (arr[:, :, 1] >= white_thresh) & (arr[:, :, 2] >= white_thresh)
    strips = (
        near_white[:m, :],
        near_white[-m:, :],
        near_white[:, :m],
        near_white[:, -m:],
    )
    return any(float(s.mean()) >= frac for s in strips)


def get_style_medium_ref(style_key: str) -> bytes | None:
    """Return curated borderless style card bytes: DB override -> bundled static card -> legacy sample."""
    if not style_key:
        return None
    data = db.get_style_medium_ref(style_key)
    if data:
        return data
    card = STYLE_REF_DIR / f"{style_key}.webp"
    if card.is_file():
        return card.read_bytes()
    return db.get_style_sample(style_key)


def _specimen_prompt(style_key: str, extra_anti_border: bool = False) -> str:
    style_desc = STYLES[style_key]
    subject = _SPECIMEN_SCENES.get(
        style_key,
        "an empty sunlit woodland stone archway and foliage path showing rich texture and lighting",
    )
    anti_border = (
        "Paint and pigment MUST extend all the way past every pixel of all four edges of the image."
        if extra_anti_border
        else "Artwork must fill the entire 3:2 canvas edge-to-edge."
    )
    return (
        f"{style_desc}\n\n"
        f"Paint an atmospheric pure-medium environment specimen depicting {subject}. "
        "Showcase the signature brushstrokes, line weight, pigment texture, surface grain, and lighting of this medium.\n\n"
        "STRICT REQUIREMENTS:\n"
        f"- FULL-BLEED BORDERLESS ARTWORK: {anti_border} ZERO white borders, ZERO picture frames, "
        "ZERO paper margins, ZERO deckled/vignette fades.\n"
        "- ENVIRONMENT ONLY: ZERO people, ZERO human figures, ZERO faces, ZERO animals, ZERO creatures.\n"
        "- ZERO text, ZERO labels, ZERO color swatches, ZERO hex codes, ZERO split-panel moodboards."
    )


def generate_style_medium_ref(
    style_key: str,
    *,
    out_path: Path | None = None,
    model: str | None = None,
    tries: int = 2,
    save_db: bool = False,
) -> bytes:
    """Generate and validate one full-bleed borderless Wave 0 medium specimen."""
    if style_key not in STYLES:
        raise ValueError(f"Unknown style key: {style_key!r}")
    from pipeline.config import SHEET_IMAGE_MODEL
    use_model = model or SHEET_IMAGE_MODEL

    best_data: bytes | None = None
    with tempfile.TemporaryDirectory() as td:
        for attempt in range(max(1, tries)):
            p = Path(td) / f"{style_key}_{attempt}.webp"
            prompt = _specimen_prompt(style_key, extra_anti_border=(attempt > 0))
            gem.generate_image(
                prompt,
                out_path=p,
                aspect="3:2",
                size=SHEET_IMAGE_SIZE,
                model=use_model,
                thinking_level=SHEET_THINKING_LEVEL,
            )
            data = p.read_bytes()
            best_data = data
            if not has_white_border(data):
                break
            print(f"[style_refs] {style_key} attempt {attempt + 1} showed border pixels; retrying", flush=True)

    assert best_data is not None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(best_data)
    if save_db:
        db.save_style_medium_ref(style_key, best_data)
    return best_data


def generate_all_curated(styles: list[str] | None = None, force: bool = False) -> list[Path]:
    """Generate missing (or forced) Wave 0 style cards into `webapp/static/style_refs/`."""
    STYLE_REF_DIR.mkdir(parents=True, exist_ok=True)
    targets = list(styles or CURATED_STYLES)
    written: list[Path] = []
    with costs.run_as("style_medium_refs"):
        for key in targets:
            out = STYLE_REF_DIR / f"{key}.webp"
            if out.is_file() and not force:
                print(f"[style_refs] skip existing {out.name} (bordered={has_white_border(out.read_bytes())})")
                written.append(out)
                continue
            data = generate_style_medium_ref(key, out_path=out)
            bordered = has_white_border(data)
            print(f"[style_refs] generated {out.name} ({len(data) // 1024}KB, bordered={bordered})", flush=True)
            written.append(out)
    return written


def main():
    ap = argparse.ArgumentParser(description="Generate curated Wave 0 NB3 style cards")
    ap.add_argument("--generate-all", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--styles", nargs="*", default=None)
    args = ap.parse_args()
    if args.generate_all or args.styles:
        generate_all_curated(styles=args.styles, force=args.force)


if __name__ == "__main__":
    main()
