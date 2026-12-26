"""Thin Gemini wrappers: structured text, image generation, vision critique.

A single shared Budget caps the number of image-generation calls across the
whole run (the user asked for a hard ceiling of 100 candidates).

Batch helpers (batch_generate_images / batch_wait / batch_image_results) drive
Google's Batch API for IMAGE generation only: it bills at a flat 50% of interactive
pricing but runs asynchronously (target <=24h, typically minutes). Text steps
(critique, verify, judge) are never batched -- they cost cents, and a queued text
job would stall the whole pipeline for a negligible saving.
"""
import base64
import io
import json
import os
import tempfile
import time
import threading
from pathlib import Path

from google import genai
from google.genai import types

from . import costs
from .config import (
    IMAGE_SIZE,
    IMAGE_MODEL,
    IMAGE_THINKING_LEVEL,
    TEXT_MODEL,
    CRITIQUE_MODEL,
    CRITIQUE_THINK,
    WEBP_QUALITY,
)

ROOT = Path(__file__).resolve().parent.parent
_V1BETA_BASE = "https://generativelanguage.googleapis.com/v1beta"
_IMAGE_TOKENS_BY_SIZE = {"1K": 1120, "2K": 1680, "4K": 3780, "8K": 8192}


def _supports_thinking(model: str) -> bool:
    norm = (model or "").removeprefix("models/")
    return norm not in ("gemini-3-pro-image", "gemini-2.5-flash-image")


def _extract_usage_counts(resp, images: int = 0, size_hint: str | None = None) -> tuple[int, int, int, int, int]:
    """Return (input_tokens, text_output_tokens, thought_tokens, image_tokens, total_tokens)."""
    u = getattr(resp, "usage_metadata", None)
    if not u:
        return 0, 0, 0, 0, 0
    pin = int(getattr(u, "prompt_token_count", 0) or 0)
    cand = int(getattr(u, "candidates_token_count", 0) or 0)
    thought = int(getattr(u, "thoughts_token_count", 0) or 0)
    tot = int(getattr(u, "total_token_count", 0) or 0)

    text_out = 0
    img_tok = 0
    details = getattr(u, "candidates_tokens_details", None) or []
    for entry in details:
        if isinstance(entry, dict):
            mod = str(entry.get("modality") or "").upper()
            toks = int(entry.get("token_count") or entry.get("tokenCount") or 0)
        else:
            mod = str(getattr(entry, "modality", "") or "").upper()
            toks = int(getattr(entry, "token_count", 0) or getattr(entry, "tokenCount", 0) or 0)
        if "IMAGE" in mod:
            img_tok += toks
        elif "TEXT" in mod:
            text_out += toks

    if images > 0:
        if not details and cand > 0:
            est = _IMAGE_TOKENS_BY_SIZE.get(str(size_hint or "1K").upper(), 1120) * images
            img_tok = min(cand, est)
            text_out = max(0, cand - img_tok)
        elif cand > img_tok:
            # NB3 generateContent transparent/segmentation calls can omit TEXT in
            # candidatesTokensDetails even though candidatesTokenCount exceeds image_tokens.
            text_out = max(text_out, cand - img_tok)
    else:
        text_out = max(text_out, cand - img_tok) if details else cand

    total = tot or (pin + text_out + thought + img_tok)
    return pin, text_out, thought, img_tok, total


def _record_usage(resp, model: str, kind: str, images: int = 0, batch: bool = False,
                  size_hint: str | None = None):
    """Log one call's token usage + cost to the cumulative SQLite DB. Never let
    accounting break a generation. batch=True prices at the 50% Batch-API rate."""
    try:
        pin, pout, thought, img_tok, tot = _extract_usage_counts(
            resp, images=images, size_hint=size_hint)
        costs.record(
            model, kind, pin, pout, tot, images=images, batch=batch,
            thought_tokens=thought, image_tokens=img_tok,
        )
    except costs.BudgetExceeded:
        # This is an intentional safety stop, not an accounting problem. Let the
        # caller fail the job before it makes further paid requests.
        raise
    except Exception as e:  # noqa: BLE001
        print(f"  [costs] record failed: {type(e).__name__}: {str(e)[:100]}", flush=True)


def _load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()
_client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

# TEXT_MODEL / IMAGE_MODEL come from config (env-overridable); imported above.


class Budget:
    """Thread-safe cap on total image-generation candidates."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True

    def remaining(self) -> int:
        with self._lock:
            return self.limit - self.used


def _retry(fn, tries=4, base=4.0, what="call"):
    last = None
    for attempt in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            msg = str(e)
            if attempt == tries - 1:      # last attempt -> give up now, don't sleep first
                break
            wait = base * (2 ** attempt)
            print(f"  [retry] {what} failed ({type(e).__name__}: {msg[:120]}); "
                  f"sleeping {wait:.0f}s")
            time.sleep(wait)
    raise last


def _block_reason(resp) -> str:
    """A short human tag for WHY a response carried no usable text -- the safety
    block reason (input rejected) or a non-STOP candidate finish reason -- so an
    empty critique/text result reports e.g. 'blocked: PROHIBITED_CONTENT' rather
    than a bare 'empty response'. Works for both an SDK response and our
    BatchResponse shim (which exposes block_reason/finish_reason as strings).
    Returns '' if nothing informative is found."""
    if resp is None:
        return ""
    br = getattr(resp, "block_reason", None)
    if br is None:
        pf = getattr(resp, "prompt_feedback", None)
        br = getattr(pf, "block_reason", None) if pf else None
    fr = getattr(resp, "finish_reason", None)
    if fr is None:
        cands = getattr(resp, "candidates", None) or []
        fr = getattr(cands[0], "finish_reason", None) if cands else None

    def _name(x):
        return getattr(x, "name", None) or (str(x) if x is not None else None)

    br, fr = _name(br), _name(fr)
    parts = []
    if br:
        parts.append(f"blocked: {br}")
    if fr and fr not in ("STOP", "FinishReason.STOP"):
        parts.append(f"finish={fr}")
    return "; ".join(parts)


# Block/finish tags that mean the model REFUSED on content policy -- re-issuing the
# same prompt won't help, only rewriting it will. Distinct from a transient empty
# response (network blip, truncation), which a plain retry can recover.
_POLICY_REASONS = ("IMAGE_SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII",
                   "IMAGE_PROHIBITED_CONTENT", "IMAGE_OTHER", "SAFETY")


def is_policy_refusal(reason: str) -> bool:
    """True if a _block_reason tag names a content-policy refusal (rewrite needed)."""
    return bool(reason) and any(k in reason.upper() for k in _POLICY_REASONS)


class ImageRefused(RuntimeError):
    """generate_image produced no image because the response was blocked/empty.
    `.reason` is the block/finish tag (e.g. 'blocked: IMAGE_SAFETY'); `.policy` is
    True for a content-policy refusal (rewriting the prompt is the only fix) vs a
    transient empty response (a plain regenerate may recover)."""

    def __init__(self, reason: str = ""):
        super().__init__("image generation returned no image"
                         + (f" [{reason}]" if reason else ""))
        self.reason = reason
        self.policy = is_policy_refusal(reason)


_SAFE_REWRITE_SCHEMA = {"type": "object",
                        "properties": {"prompt": {"type": "string"}},
                        "required": ["prompt"]}


def rewrite_prompt_safely(prompt: str, reason: str = "", model: str = TEXT_MODEL) -> str:
    """The image model refused `prompt` for a content-policy reason (`reason`); ask the
    text model to rewrite it into a policy-safe equivalent for a children's storybook --
    softening a child in peril/distress, injuries, gore, violence, weapons, nudity or
    frightening imagery, while KEEPING the same characters and their identity, the
    setting, composition, framing and art style -- so a retry can actually produce an
    image. One cheap text pass. Falls back to the original prompt if the rewrite comes
    back empty or itself errors, so it can never sink the draw."""
    instr = (
        "An image generator REFUSED to draw the prompt below for a content-safety "
        f"reason ({reason or 'safety'}). Rewrite the prompt so it passes a children's-"
        "book safety filter while depicting the SAME scene. Keep the same characters "
        "and their identity/appearance, the setting, the composition, camera framing "
        "and art style/medium. Soften or reframe ONLY what could trip a safety filter: "
        "a child in peril, distress or danger, injuries, blood/gore, violence, weapons "
        "aimed at people, nudity, or frightening imagery -- make it gentle and age-"
        "appropriate (e.g. 'a crying, terrified child' -> 'a young child with a sad, "
        "worried expression'; 'a sword plunged into his chest' -> 'a tense standoff, "
        "swords raised'). For a child who is hurt, unconscious or in danger, prefer these "
        "moves in order: (1) shift to the moment just before or just after; (2) show the "
        "others' reaction -- a friend kneeling beside them, a hand reaching out -- with the "
        "child small, at a distance or seen from behind; (3) if the child must be shown "
        "down, pose them as if peacefully asleep: face calm, eyes closed, normal skin "
        "colour, no wounds, blood, bruises, pallor, grime, tear tracks, ropes or restraints; "
        "(4) show the telling object instead. Remove words like lifeless, limp, motionless, "
        "cold as marble, bloodless, comatose, victim. Do not add any disclaimer or caption. "
        'Return JSON {"prompt": "<rewritten prompt>"}.\n\nPROMPT TO REWRITE:\n' + prompt)
    try:
        out = text_json(instr, schema=_SAFE_REWRITE_SCHEMA, model=model)
        return (out.get("prompt") or "").strip() or prompt
    except Exception:  # noqa: BLE001 -- a failed rewrite must never sink the draw
        return prompt


def _coerce_json(raw: str | None, reason: str = "") -> dict:
    """Parse a JSON object from a model response, raising (so the caller's
    retry kicks in) when the response is empty/blocked/truncated. `reason` (from
    _block_reason) is appended to the error so an empty result names WHY -- e.g.
    'blocked: PROHIBITED_CONTENT' -- instead of a bare 'empty response'."""
    if not raw or not raw.strip():
        extra = f" [{reason}]" if reason else ""
        raise ValueError(f"empty model response (no text — blocked or truncated?){extra}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Recover the FIRST JSON object and ignore any trailing junk (a duplicate
        # object, a stray brace, a markdown fence, explanatory prose) -- the common
        # "Extra data" failure mode of schema-less JSON-mode calls. raw_decode stops
        # at the end of the first value, unlike a first-{/last-} slice which re-includes
        # trailing braces and fails again. A malformation WITHIN the first object still
        # raises here, so the caller's retry kicks in.
        s = raw.find("{")
        if s == -1:
            raise ValueError(f"no JSON object in response: {raw[:160]!r}")
        obj, _ = json.JSONDecoder().raw_decode(raw[s:])
        return obj


def text_json(prompt: str, schema: dict | None = None, model: str = TEXT_MODEL,
              thinking_level: str | None = None, timeout: float | None = None,
              tries: int = 4) -> dict:
    """Call the text model and parse a JSON object out of the response.
    Empty/garbage responses are retried (not crash-on-None).

    thinking_level (Gemini 3 models): minimal|low|medium|high. None = model
    default (dynamic). Raise it for reasoning-heavy steps like the registry.
    timeout (seconds, per attempt) and tries bound interactive calls a person
    is waiting on; the defaults (no timeout, 4 tries) suit background work."""
    kwargs = dict(response_mime_type="application/json", response_schema=schema,
                  temperature=0.6)
    if thinking_level:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    if timeout:
        kwargs["http_options"] = types.HttpOptions(timeout=int(timeout * 1000))
    cfg = types.GenerateContentConfig(**kwargs)

    def _go():
        resp = _client.models.generate_content(model=model, contents=prompt, config=cfg)
        _record_usage(resp, model, "text")
        return _coerce_json(resp.text, _block_reason(resp))

    return _retry(_go, tries=tries, what="text_json")


def _detect_mime(raw: bytes, hint: str | None = None) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if hint:
        return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp"}.get(Path(hint).suffix.lower(), "image/png")
    return "image/png"


def _load_image_bytes(src, force_png: bool = False) -> tuple[bytes, str]:
    """Read image bytes and MIME type from Path, str, bytes, or PIL Image."""
    from PIL import Image, ImageOps
    if isinstance(src, Image.Image):
        im = ImageOps.exif_transpose(src)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    if isinstance(src, (bytes, bytearray)):
        raw = bytes(src)
        mime = _detect_mime(raw)
        if force_png and mime != "image/png":
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue(), "image/png"
        return raw, mime
    p = Path(src)
    raw = p.read_bytes()
    mime = _detect_mime(raw, str(p))
    if force_png and mime != "image/png":
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    return raw, mime


def _rest_image_part(src, image_metadata: dict | None = None,
                     force_png: bool = False) -> dict:
    raw, mime = _load_image_bytes(src, force_png=force_png)
    part: dict = {
        "inlineData": {
            "mimeType": mime,
            "data": base64.b64encode(raw).decode("ascii"),
        }
    }
    if image_metadata:
        part["imageMetadata"] = image_metadata
    return part


def _prepare_mask_png(base_image, mask_image) -> tuple[bytes, bytes]:
    """Return (base_png_bytes, binary_mask_png_bytes) aligned to `base_image`."""
    from PIL import Image
    base_raw, _ = _load_image_bytes(base_image, force_png=True)
    base_im = Image.open(io.BytesIO(base_raw))
    mask_raw, _ = _load_image_bytes(mask_image, force_png=True)
    mask_im = Image.open(io.BytesIO(mask_raw)).convert("L")
    if mask_im.size != base_im.size:
        mask_im = mask_im.resize(base_im.size, Image.Resampling.NEAREST)
    mbuf = io.BytesIO()
    mask_im.point(lambda v: 255 if v > 127 else 0).save(mbuf, "PNG")
    return base_raw, mbuf.getvalue()


def _build_rest_request(*, prompt: str = "", refs: list | None = None,
                        aspect: str | None = "3:2", size: str = IMAGE_SIZE,
                        model: str = IMAGE_MODEL,
                        thinking_level: str | None = IMAGE_THINKING_LEVEL,
                        background: str | None = None, task: str | None = None,
                        base_image=None, mask_image=None,
                        response_modalities: list[str] | None = None,
                        system_instruction: str | None = None) -> dict:
    """Build one v1beta generateContent/batch request body supporting NB3 fields."""
    if mask_image is not None and base_image is None:
        raise ValueError("mask_image requires base_image")
    task_up = str(task or "").upper()
    parts: list[dict] = []
    if base_image is not None and mask_image is not None:
        base_raw, mask_raw = _prepare_mask_png(base_image, mask_image)
        parts.append(_rest_image_part(
            base_raw, image_metadata={"referenceType": "BASE_IMAGE"}, force_png=True))
        parts.append(_rest_image_part(
            mask_raw, image_metadata={"referenceType": "MASK"}, force_png=True))
    elif base_image is not None:
        parts.append(_rest_image_part(base_image))
    if prompt and task_up != "UPSCALE":
        parts.append({"text": prompt})
    for r in (refs or []):
        parts.append(_rest_image_part(r))

    img_cfg: dict = {"imageSize": str(size).upper()}
    if aspect and task_up != "UPSCALE":
        img_cfg["aspectRatio"] = aspect
    if background and str(background).lower() != "auto":
        img_cfg["background"] = str(background).upper()
    if task_up:
        img_cfg["task"] = task_up

    gen_cfg: dict = {
        "responseModalities": response_modalities
        or (["IMAGE"] if task_up == "UPSCALE" else ["TEXT", "IMAGE"]),
        "imageConfig": img_cfg,
    }
    if thinking_level and _supports_thinking(model) and task_up != "UPSCALE":
        gen_cfg["thinkingConfig"] = {"thinkingLevel": str(thinking_level).upper()}

    req_body: dict = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_cfg,
    }
    if system_instruction:
        req_body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    return req_body


class _NonRetryableError(RuntimeError):
    """Raised on 4xx client errors from REST API so retry aborts cleanly."""


def _rest_generate_content(req_body: dict, model: str = IMAGE_MODEL,
                           kind: str = "image", images: int = 1,
                           size_hint: str | None = None,
                           timeout_s: float = 300.0):
    """Direct v1beta :generateContent REST caller for NB3 fields not yet in
    google-genai's strict pydantic schema (background, task, imageMetadata)."""
    import httpx
    norm_model = model.removeprefix("models/")
    url = f"{_V1BETA_BASE}/models/{norm_model}:generateContent"
    headers = {
        "x-goog-api-key": os.environ.get("GEMINI_API_KEY") or "",
        "Content-Type": "application/json",
    }

    def _go():
        with httpx.Client(timeout=timeout_s) as hc:
            r = hc.post(url, headers=headers, json=req_body)
        if r.status_code == 200:
            resp = BatchResponse(r.json())
            _record_usage(resp, model, kind, images=images, size_hint=size_hint)
            return resp
        if 400 <= r.status_code < 500 and r.status_code != 429:
            raise _NonRetryableError(f"HTTP {r.status_code}: {r.text[:400]}")
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:400]}")

    last = None
    for attempt in range(4):
        try:
            return _go()
        except (_NonRetryableError, costs.BudgetExceeded):
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 3:
                break
            time.sleep(4.0 * (2 ** attempt))
    raise last


def _save_or_return_image(resp, out_path: Path | None = None,
                          as_bytes: bool = False, preserve_alpha: bool = False):
    """Extract first inline image from SDK or REST response."""
    from PIL import Image
    for part in (resp.parts or []):
        if getattr(part, "inline_data", None) is None:
            continue
        if out_path is None and not as_bytes and hasattr(part, "as_image"):
            return part.as_image()
        pil = Image.open(io.BytesIO(part.inline_data.data))
        if as_bytes:
            buf = io.BytesIO()
            if preserve_alpha:
                pil.convert("RGBA").save(buf, "PNG")
            else:
                pil.convert("RGB").save(buf, "WEBP", quality=WEBP_QUALITY, method=6)
            return buf.getvalue()
        if out_path is None:
            return pil
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.suffix.lower() == ".webp":
            mode_img = pil.convert("RGBA") if preserve_alpha else pil.convert("RGB")
            mode_img.save(str(out_path), "WEBP", quality=WEBP_QUALITY, method=6)
        else:
            out_img = pil.convert("RGBA") if (preserve_alpha and out_path.suffix.lower() == ".png") else pil
            out_img.save(str(out_path))
        return out_path
    raise ImageRefused(_block_reason(resp))


def generate_image(prompt: str, refs: list[Path] | None = None, out_path: Path | None = None,
                   aspect: str | None = "3:2", size: str = IMAGE_SIZE,
                   model: str = IMAGE_MODEL, thinking_level: str | None = IMAGE_THINKING_LEVEL,
                   background: str | None = None, task: str | None = None,
                   base_image=None, mask_image=None,
                   preserve_alpha: bool = False) -> Path | None:
    """Generate or edit one image with `model`. `refs` are reference images (sheets).
    Uses direct v1beta REST when NB3-only fields (`background`, `task`, `base_image`,
    `mask_image`) are supplied, and the SDK otherwise."""
    from PIL import Image
    uses_rest = any(x is not None for x in (background, task, base_image, mask_image))
    if uses_rest:
        req_body = _build_rest_request(
            prompt=prompt, refs=refs, aspect=aspect, size=size, model=model,
            thinking_level=thinking_level, background=background, task=task,
            base_image=base_image, mask_image=mask_image,
        )
        resp = _rest_generate_content(req_body, model=model, kind="image", images=1, size_hint=size)
        return _save_or_return_image(resp, out_path=out_path, preserve_alpha=preserve_alpha)

    contents: list = [prompt]
    for r in (refs or []):
        contents.append(_pil(r) if isinstance(r, (bytes, bytearray)) else Image.open(r))
    img_kwargs = {"image_size": size}
    if aspect:
        img_kwargs["aspect_ratio"] = aspect
    cfg_kwargs: dict = {
        "response_modalities": ["TEXT", "IMAGE"],
        "image_config": types.ImageConfig(**img_kwargs),
    }
    if thinking_level and _supports_thinking(model):
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    cfg = types.GenerateContentConfig(**cfg_kwargs)

    def _go():
        resp = _client.models.generate_content(model=model, contents=contents, config=cfg)
        _record_usage(resp, model, "image", images=1, size_hint=size)
        return resp

    resp = _retry(_go, what="generate_image")
    return _save_or_return_image(resp, out_path=out_path, preserve_alpha=preserve_alpha)


def segment_object(image, target_prompt: str, aspect: str | None = None,
                   out_path: Path | None = None, size: str = "1K",
                   thinking_level: str | None = "medium",
                   model: str = IMAGE_MODEL) -> bytes | Path:
    """Segment object(s) from `image` onto a transparent RGBA PNG (returns PNG bytes or Path)."""
    req_body = _build_rest_request(
        prompt=target_prompt, base_image=image, aspect=aspect, size=size,
        model=model, thinking_level=thinking_level, background="TRANSPARENT",
    )
    resp = _rest_generate_content(req_body, model=model, kind="image", images=1, size_hint=size)
    if out_path is not None:
        return _save_or_return_image(resp, out_path=out_path, preserve_alpha=True)
    return _save_or_return_image(resp, as_bytes=True, preserve_alpha=True)


def hard_mask_edit(base_image, mask_image, prompt: str, refs: list | None = None,
                   out_path: Path | None = None, size: str = IMAGE_SIZE,
                   thinking_level: str | None = "medium",
                   model: str = IMAGE_MODEL) -> bytes | Path:
    """In-place hard-mask edit: modify ONLY white (>127) mask pixels of `base_image`."""
    req_body = _build_rest_request(
        prompt=prompt, refs=refs, aspect=None, size=size, model=model,
        thinking_level=thinking_level, base_image=base_image, mask_image=mask_image,
    )
    resp = _rest_generate_content(req_body, model=model, kind="image", images=1, size_hint=size)
    if out_path is not None:
        return _save_or_return_image(resp, out_path=out_path, preserve_alpha=False)
    return _save_or_return_image(resp, as_bytes=True, preserve_alpha=False)


def upscale_image(image, target_size: str = "4K", out_path: Path | None = None,
                  model: str = IMAGE_MODEL) -> bytes | Path:
    """Direct NB3 image upsampling (`task='UPSCALE'`). No text prompt or aspect_ratio."""
    req_body = _build_rest_request(
        prompt="", refs=[image], aspect=None, size=target_size, model=model,
        thinking_level=None, task="UPSCALE", response_modalities=["IMAGE"],
    )
    resp = _rest_generate_content(
        req_body, model=model, kind="image", images=1, size_hint=target_size)
    if out_path is not None:
        return _save_or_return_image(resp, out_path=out_path, preserve_alpha=False)
    return _save_or_return_image(resp, as_bytes=True, preserve_alpha=False)


def _pil(src):
    """Open an image for a request from raw bytes or a Path/str."""
    from PIL import Image
    return Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src)


def critique_image(image, brief: str, refs: list | None = None,
                   ref_labels: list[str] | None = None, schema: dict | None = None,
                   model: str = CRITIQUE_MODEL, tries: int = 4,
                   lite_brief: str | None = None,
                   thinking_level: str | None = CRITIQUE_THINK) -> dict:
    """Vision-model critique of a generated image against its brief. `image` and each
    of `refs` may be a Path or raw bytes (the bake holds candidates in memory).

    If `refs` are given they are attached AFTER the judged image as the canonical
    reference sheets for the named characters (labelled, in order via `ref_labels`),
    so the critic can check whether the figures in the image are actually the RIGHT
    people -- catching a totally-wrong face -- rather than only matching them against
    a text description.

    Fallback tiers, tried in order until one returns usable JSON:
      1. full prompt + judged image + reference sheets
      2. full prompt + judged image only (drops the sheets -- some multi-image
         critiques come back empty where the single-image call succeeds)
      3. `lite_brief` + judged image only -- a critique prompt with the embedded
         story passages removed. Those verbatim passages, alongside the child
         imagery, are what trip Gemini's PROHIBITED_CONTENT child-safety filter, so
         this tier reliably gets a score for a page the full prompt won't grade
         (at the cost of spoiler/detail grounding). Only used if `lite_brief` given."""
    cfg_kwargs: dict = dict(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0.3,
    )
    if thinking_level and _supports_thinking(model):
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    cfg = types.GenerateContentConfig(**cfg_kwargs)

    def _build(use_refs: bool, text: str = brief) -> list:
        contents = [text]
        if use_refs and refs:
            contents.append("THE IMAGE TO JUDGE:")
        contents.append(_pil(image))
        if use_refs and refs:
            contents.append(
                "CANONICAL CHARACTER REFERENCE SHEETS follow -- each shows what one named "
                "character is supposed to look like. Compare the figures in the image above "
                "against them to judge `figure_match`:")
            for i, r in enumerate(refs):
                label = ref_labels[i] if ref_labels and i < len(ref_labels) else f"character {i + 1}"
                contents.append(f"--- Reference: {label} ---")
                contents.append(_pil(r))
        return contents

    def _go(contents):
        resp = _client.models.generate_content(model=model, contents=contents, config=cfg)
        _record_usage(resp, model, "critique")
        return _coerce_json(resp.text, _block_reason(resp))

    tiers = [("critique", lambda: _go(_build(True)))]
    if refs:
        tiers.append(("critique(image-only)", lambda: _go(_build(False))))
    if lite_brief is not None:
        tiers.append(("critique(lite)", lambda: _go(_build(False, lite_brief))))
    last = None
    for i, (what, fn) in enumerate(tiers):
        try:
            return _retry(fn, tries=tries, what=what)
        except Exception as e:  # noqa: BLE001 -- try the next, less-blockable tier
            last = e
            if i + 1 < len(tiers):
                print(f"[gem] {what} failed ({str(e)[:80]}); trying {tiers[i + 1][0]}",
                      flush=True)
    raise last


def judge_images(images: list, prompt: str, schema: dict | None = None,
                 model: str = CRITIQUE_MODEL) -> dict:
    """Show the model several candidate images (Paths or bytes, labelled Candidate
    1..N) alongside `prompt`, and return its JSON verdict (e.g. which candidate is best)."""
    contents = [prompt]
    for i, p in enumerate(images):
        contents.append(f"--- Candidate {i + 1} ---")
        contents.append(_pil(p))
    cfg = types.GenerateContentConfig(
        response_mime_type="application/json", response_schema=schema, temperature=0.2)

    def _go():
        resp = _client.models.generate_content(model=model, contents=contents, config=cfg)
        _record_usage(resp, model, "critique")
        return _coerce_json(resp.text, _block_reason(resp))

    return _retry(_go, what="judge_images")


def vision_json(contents: list, schema: dict | None = None, model: str = CRITIQUE_MODEL,
                thinking_level: str | None = CRITIQUE_THINK, kind: str = "critique",
                temperature: float = 0.3) -> dict:
    """A structured-JSON call over an arbitrary sequence of text and image parts
    (`contents` = strs and image BYTES, in order). The general form of critique_image /
    judge_images for reviews that interleave several labelled images with their
    text -- e.g. the continuity critic, which looks at five consecutive pages at once."""
    parts = [_pil(c) if isinstance(c, (bytes, bytearray)) else c for c in contents]
    kwargs = dict(response_mime_type="application/json", response_schema=schema,
                  temperature=temperature)
    if thinking_level and _supports_thinking(model):
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    cfg = types.GenerateContentConfig(**kwargs)

    def _go():
        resp = _client.models.generate_content(model=model, contents=parts, config=cfg)
        _record_usage(resp, model, kind)
        return _coerce_json(resp.text, _block_reason(resp))

    return _retry(_go, what="vision_json")


# ---------------- batch API (image generation only) ----------------
# The Batch API takes a JSONL file of {"key","request"} lines and, asynchronously,
# produces a JSONL file of {"key","response"} lines. Only image generation goes
# through it: the responses are reconstructed into a minimal stand-in for the SDK
# response so image extraction / block-reason / usage recording match the
# interactive generate_image path.

POLL_SECONDS = int(os.environ.get("STORY_BATCH_POLL", "20"))

# Terminal batch states (no further polling will change them).
BATCH_DONE = "JOB_STATE_SUCCEEDED"
BATCH_TERMINAL = {"JOB_STATE_SUCCEEDED", "JOB_STATE_FAILED",
                  "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}


def _image_part(data: bytes, image_metadata: dict | None = None,
                force_png: bool = False) -> dict:
    return _rest_image_part(data, image_metadata=image_metadata, force_png=force_png)


def _batch_request_entry(r: dict, model: str) -> dict:
    """Build one JSONL line {"key", "request"} for batchGenerateContent."""
    base_src = r.get("base_image_bytes") if r.get("base_image_bytes") is not None else r.get("base_image")
    mask_src = r.get("mask_bytes") if r.get("mask_bytes") is not None else r.get("mask_image")
    refs = r.get("ref_bytes") if r.get("ref_bytes") is not None else r.get("refs")
    tlevel = r["thinking_level"] if "thinking_level" in r else IMAGE_THINKING_LEVEL
    aspect = r.get("aspect_ratio") if "aspect_ratio" in r else r.get("aspect", "3:2")
    size = str(r.get("size") or r.get("image_size") or IMAGE_SIZE).upper()
    req_body = _build_rest_request(
        prompt=r.get("prompt") or "",
        refs=refs,
        aspect=aspect,
        size=size,
        model=model,
        thinking_level=tlevel,
        background=r.get("background"),
        task=r.get("task"),
        base_image=base_src,
        mask_image=mask_src,
        response_modalities=r.get("response_modalities"),
        system_instruction=r.get("system_instruction"),
    )
    return {"key": str(r["key"]), "request": req_body}


def batch_generate_images(requests: list[dict], model: str,
                          display_name: str = "storyteller-batch") -> str:
    """Submit one image-generation batch and return its job name. Each request accepts
        {"key": str, "prompt": str, "ref_bytes": [...], "aspect": "3:2",
         "size": "2K", "thinking_level": "minimal", "background": ..., "task": ...,
         "base_image_bytes": ..., "mask_bytes": ...}
    Uploaded as a JSONL file so a whole book of inline reference images is not capped
    by a request-size limit."""
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False,
                                     encoding="utf-8") as tf:
        path = tf.name
        for r in requests:
            tf.write(json.dumps(_batch_request_entry(r, model)) + "\n")

    def _go():
        f = _client.files.upload(file=path, config={"mime_type": "jsonl"})
        job = _client.batches.create(model=model, src=f.name,
                                     config={"display_name": display_name})
        return job.name

    try:
        return _retry(_go, what="batch_submit")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def batch_state(job_name: str) -> str:
    """Current state string of a batch job (e.g. JOB_STATE_RUNNING)."""
    return _client.batches.get(name=job_name).state.name


def batch_wait(job_name: str, on_state=None) -> str:
    """Poll a job to a terminal state and return it. `on_state(state)` is called on
    every poll so the caller can mirror progress (e.g. into batch_jobs)."""
    while True:
        st = batch_state(job_name)
        if on_state:
            on_state(st)
        if st in BATCH_TERMINAL:
            return st
        time.sleep(POLL_SECONDS)


def active_batch_jobs(scan_limit: int = 200) -> set | None:
    """Names of batch jobs not yet in a terminal state, from the LIVE Batch API -- the
    source of truth for "still outstanding" (the API doesn't report per-request progress
    mid-flight, so callers sum their own recorded request counts over this set). Active
    jobs are recent, so scanning the most-recent `scan_limit` (newest first) captures
    them. Returns a set of names, or None on error so callers show 'unknown', not a
    false zero."""
    try:
        active = set()
        for i, j in enumerate(_client.batches.list(config={"page_size": 100})):
            if i >= scan_limit:
                break
            if j.state.name not in BATCH_TERMINAL:
                active.add(j.name)
        return active
    except Exception:  # noqa: BLE001 -- indicator only; never break the cost page
        return None


class _Blob:
    def __init__(self, d: dict):
        self.mime_type = d.get("mimeType") or d.get("mime_type")
        raw = d.get("data")
        self.data = base64.b64decode(raw) if isinstance(raw, str) else raw


class _Part:
    def __init__(self, p: dict):
        self.text = p.get("text")
        idata = p.get("inlineData") or p.get("inline_data")
        self.inline_data = _Blob(idata) if idata else None


class _Usage:
    def __init__(self, u: dict | None):
        u = u or {}
        self.prompt_token_count = u.get("promptTokenCount") or u.get("prompt_token_count") or 0
        self.candidates_token_count = (u.get("candidatesTokenCount")
                                       or u.get("candidates_token_count") or 0)
        self.thoughts_token_count = (u.get("thoughtsTokenCount")
                                     or u.get("thoughts_token_count") or 0)
        self.total_token_count = u.get("totalTokenCount") or u.get("total_token_count") or 0
        self.candidates_tokens_details = (u.get("candidatesTokensDetails")
                                          or u.get("candidates_tokens_details") or [])


class BatchResponse:
    """A minimal stand-in for an SDK GenerateContentResponse, built from a batch
    result-file JSON object (REST camelCase). Exposes exactly the attributes the
    rest of gem.py reads (.parts, .text, .usage_metadata, block/finish reason) so
    batch results flow through the same image-extraction / _block_reason / usage-
    recording code paths. Hand-rolled rather than model_validate() so a newly-added
    API field (e.g. usageMetadata.serviceTier) never breaks parsing."""

    def __init__(self, obj: dict):
        cands = obj.get("candidates") or []
        self.parts = []
        self.finish_reason = None
        if cands:
            content = cands[0].get("content") or {}
            self.parts = [_Part(p) for p in (content.get("parts") or [])]
            self.finish_reason = cands[0].get("finishReason") or cands[0].get("finish_reason")
        pf = obj.get("promptFeedback") or obj.get("prompt_feedback") or {}
        self.block_reason = pf.get("blockReason") or pf.get("block_reason")
        self.usage_metadata = _Usage(obj.get("usageMetadata") or obj.get("usage_metadata"))

    @property
    def text(self):
        joined = "".join(p.text for p in self.parts if p.text)
        return joined or None


def _batch_responses(job_name: str) -> dict:
    """{key: BatchResponse | None} for a SUCCEEDED job (None = that request errored).
    Handles both the file destination (our submit path) and an inline destination."""
    job = _client.batches.get(name=job_name)
    if job.state.name != BATCH_DONE:
        raise RuntimeError(f"batch {job_name} not done: {job.state.name}")
    out: dict = {}
    dest = job.dest
    inlined = getattr(dest, "inlined_responses", None)
    if inlined:
        for i, r in enumerate(inlined):
            key = (r.metadata or {}).get("key") if r.metadata else None
            out[key or str(i)] = None if getattr(r, "error", None) else r.response
        return out
    file_name = getattr(dest, "file_name", None)
    if not file_name:
        raise RuntimeError(f"batch {job_name} has no results destination")
    raw = _client.files.download(file=file_name)
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        key = str(obj.get("key"))
        if obj.get("error") or obj.get("response", {}).get("error"):
            out[key] = None
        else:
            try:
                out[key] = BatchResponse(obj["response"])
            except Exception as e:  # noqa: BLE001
                print(f"  [batch] parse failed for key {key}: {type(e).__name__}: {str(e)[:120]}",
                      flush=True)
                out[key] = None
    return out


def _response_image_bytes(resp, quality: int = WEBP_QUALITY,
                          preserve_alpha: bool = False) -> bytes | None:
    """The first inline image of a response as WebP bytes (or RGBA PNG bytes when
    `preserve_alpha=True`), or None if it carries no image."""
    from PIL import Image
    for part in resp.parts or []:
        if getattr(part, "inline_data", None) is not None:
            pil = Image.open(io.BytesIO(part.inline_data.data))
            buf = io.BytesIO()
            if preserve_alpha:
                pil.convert("RGBA").save(buf, "PNG")
            else:
                pil.convert("RGB").save(buf, "WEBP", quality=quality, method=6)
            return buf.getvalue()
    return None


def batch_image_results(job_name: str, model: str,
                        size_hints: dict[str, str] | None = None,
                        preserve_alpha: bool = False,
                        preserve_alpha_keys: set[str] | None = None) -> dict:
    """Collect a SUCCEEDED image batch: {key: webp/png bytes | ImageRefused | None}.
    bytes = the generated image; an ImageRefused instance (not raised) = the model
    answered but produced no image, carrying the block reason so the caller can
    rewrite a policy-refused prompt exactly as it does for generate_image; None =
    the request itself errored. Every answered request is billed at the batch rate."""
    out: dict = {}
    for key, resp in _batch_responses(job_name).items():
        if resp is None:
            out[key] = None
            continue
        sh = (size_hints or {}).get(str(key))
        _record_usage(resp, model, "image", images=1, batch=True, size_hint=sh)
        alpha = preserve_alpha or bool(preserve_alpha_keys and str(key) in preserve_alpha_keys)
        img = _response_image_bytes(resp, preserve_alpha=alpha)
        out[key] = img if img else ImageRefused(_block_reason(resp))
    return out
