"""Binary mask utilities and repair-mode routing for Nano Banana 3 surgical editing."""
from __future__ import annotations

import io
import re

import numpy as np
from PIL import Image, ImageDraw, ImageOps

_LIGHTING_RE = re.compile(
    r"\b(beam|flashlight|glow|light|shadow|ray|cone|flame|fire|aura|halo|"
    r"reflection|spark|illuminat|sunlight|moonlight|smoke|steam|splash)\b",
    re.I,
)
_RELOCATE_RE = re.compile(
    r"\b(move|relocat|reposition|shift|seat|place\s+(?:him|her|them)\s+(?:under|on|beside|next)|"
    r"standing\s+to\s+sitting|pose|turn\s+(?:around|away)|clipping|intersect)\b",
    re.I,
)


def _fast_dilate_binary(mask_u8: np.ndarray, dilate_px: int) -> np.ndarray:
    """Exact O(H*W) separable box dilation of a 2D uint8 binary mask (>0 -> 255)."""
    r = int(dilate_px)
    if r <= 0:
        return mask_u8
    h, w = mask_u8.shape
    m = (mask_u8 > 0).astype(np.int32)
    cs_h = np.cumsum(np.pad(m, ((0, 0), (r + 1, r)), mode="constant"), axis=1)
    mh = ((cs_h[:, 2 * r + 1:] - cs_h[:, :w]) > 0).astype(np.int32)
    cs_v = np.cumsum(np.pad(mh, ((r + 1, r), (0, 0)), mode="constant"), axis=0)
    mv = (cs_v[2 * r + 1:, :] - cs_v[:h, :]) > 0
    return (mv.astype(np.uint8)) * 255


def alpha_to_binary_mask(
    rgba_bytes: bytes,
    *,
    threshold: int = 32,
    dilate_px: int = 24,
    bbox_pad_px: int = 0,
    target_size: tuple[int, int] | None = None,
) -> bytes:
    """Convert an RGBA cutout's alpha channel into a binary white-on-black PNG mask."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(rgba_bytes))).convert("RGBA")
    alpha = im.getchannel("A")
    if target_size is not None and alpha.size != target_size:
        alpha = alpha.resize(target_size, Image.Resampling.BILINEAR)
    w, h = alpha.size
    a_arr = np.asarray(alpha, dtype=np.uint8)
    fg = a_arr >= int(threshold)
    base_u8 = (fg.astype(np.uint8)) * 255

    expanded_u8 = _fast_dilate_binary(base_u8, dilate_px) if dilate_px > 0 else base_u8

    if bbox_pad_px and bbox_pad_px > 0:
        ys, xs = np.where(fg)
        if len(xs) > 0 and len(ys) > 0:
            pad = int(bbox_pad_px)
            x0 = max(0, int(xs.min()) - pad)
            y0 = max(0, int(ys.min()) - pad)
            x1 = min(w - 1, int(xs.max()) + pad)
            y1 = min(h - 1, int(ys.max()) + pad)
            box_im = Image.new("L", (w, h), 0)
            ImageDraw.Draw(box_im).rectangle([x0, y0, x1, y1], fill=255)
            box_u8 = np.asarray(box_im, dtype=np.uint8)
            expanded_u8 = np.maximum(expanded_u8, box_u8)

    buf = io.BytesIO()
    Image.fromarray(expanded_u8, mode="L").save(buf, format="PNG")
    return buf.getvalue()


def mask_coverage(mask_bytes: bytes) -> float:
    """Percentage (0..100) of white (>127) editable pixels in a binary mask."""
    im = Image.open(io.BytesIO(mask_bytes)).convert("L")
    arr = np.asarray(im, dtype=np.uint8)
    if arr.size == 0:
        return 0.0
    return round(100.0 * float((arr > 127).sum()) / float(arr.size), 2)


def make_mask_overlay(base_bytes: bytes, mask_bytes: bytes) -> bytes:
    """Render a crimson translucent overlay showing the editable mask region on `base_bytes`."""
    base = ImageOps.exif_transpose(Image.open(io.BytesIO(base_bytes))).convert("RGBA")
    mask = Image.open(io.BytesIO(mask_bytes)).convert("L")
    if mask.size != base.size:
        mask = mask.resize(base.size, Image.Resampling.NEAREST)
    red = Image.new("RGBA", base.size, (220, 38, 38, 128))
    overlay = Image.composite(red, Image.new("RGBA", base.size, (0, 0, 0, 0)), mask)
    merged = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    merged.save(buf, format="PNG")
    return buf.getvalue()


def classify_repair_mode(defect: str = "", edit_instr: str = "") -> str:
    """Choose the surgical repair strategy for a localized edit:
    - 'semantic': cross-frame character relocation, major pose change, or clipping;
    - 'hard_mask_expanded': lighting/glow/shadow extending outside the object box;
    - 'hard_mask': in-place deletions/replacements (extra limb, duplicate prop, stray text).
    """
    text = f"{defect} {edit_instr}".strip()
    if _RELOCATE_RE.search(text):
        return "semantic"
    if _LIGHTING_RE.search(text):
        return "hard_mask_expanded"
    return "hard_mask"
