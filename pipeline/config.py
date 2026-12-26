"""Per-section configuration, driven by environment variables so the same
pipeline can target any book / page range / output directory / art style.

  Section / output:
    STORY_OUT      output directory (default output/enders_game)
    STORY_PAGES    inclusive 1-based PDF page range for THIS section, "35,54"
    STORY_LABEL    human label for the section, e.g. "1. Third"

  Which book (so the prompts never hard-code a specific title):
    STORY_PDF      path to the source PDF
    STORY_BOOK     display title (blank => prompts stay generic, "this novel")
    STORY_AUTHOR   author name (used in prompts + the book footer)
    STORY_BODY     whole-book body page range for the registry, "start,end".
                   end may be <=0 to offset from the last page (e.g. -3 trims
                   trailing ad pages).
    STORY_REGISTRY path to the book's entity registry json
    STORY_ASSETS   dir of the book's shared canonical reference sheets

  Look:
    STORY_STYLE    art-style key (see STYLES below), default "watercolor"
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(os.environ.get("STORY_OUT", str(ROOT / "output" / "enders_game")))
_p = os.environ.get("STORY_PAGES", "35,54").split(",")
PAGES = (int(_p[0]), int(_p[1]))
LABEL = os.environ.get("STORY_LABEL", "1. Third")

# ---- which book ----
# STORY_PDF may point at a .pdf or a (decrypted) .epub; the format is detected
# from the suffix. PDFs are sectioned by page range (STORY_PAGES / STORY_BODY);
# epubs are sectioned by chapter index (STORY_CHAPTERS, 1-based inclusive).
PDF = Path(os.environ.get("STORY_PDF", str(ROOT / "stories" / "Ender's Game.pdf")))
IS_EPUB = PDF.suffix.lower() == ".epub"
BOOK_TITLE = os.environ.get("STORY_BOOK", "")
BOOK_AUTHOR = os.environ.get("STORY_AUTHOR", "")
_b = os.environ.get("STORY_BODY", "35,-3").split(",")
BODY_PAGES = (int(_b[0]), int(_b[1]))
_c = os.environ.get("STORY_CHAPTERS", "1,1").split(",")
CHAPTERS = (int(_c[0]), int(_c[1]))

OUT.mkdir(parents=True, exist_ok=True)
(OUT / "candidates").mkdir(exist_ok=True)
(OUT / "characters").mkdir(exist_ok=True)
(OUT / "scenes").mkdir(exist_ok=True)

# Book-level registry + shared canonical sheets live outside any one section.
# Per-book so switching books does not mix one book's sheets into another.
REGISTRY = Path(os.environ.get("STORY_REGISTRY", str(ROOT / "output" / "registry.json")))
ASSETS = Path(os.environ.get("STORY_ASSETS", str(ROOT / "output" / "assets" / "sheets")))
ASSETS.mkdir(parents=True, exist_ok=True)

# A book-agnostic reference phrase for prompts. If a title is configured the
# book is named; otherwise prompts stay generic ("this novel") so the image /
# text model does not latch onto any particular known book or its cover art.
if BOOK_TITLE and BOOK_AUTHOR:
    BOOK_REF = f"{BOOK_AUTHOR}'s *{BOOK_TITLE}*"
elif BOOK_TITLE:
    BOOK_REF = f"*{BOOK_TITLE}*"
else:
    BOOK_REF = "this novel"
TITLE_OUT = BOOK_TITLE or "Untitled"

# ---- selectable art styles ----
# Each is a complete style prefix prepended to every image prompt. Pick with
# STORY_STYLE=<key>. Add new looks here; the rest of the pipeline is agnostic.
STYLES = {
    "watercolor": (
        "Warm classic children's picture-book watercolor: soft washes, gentle "
        "outlines, cozy lighting, slightly muted but rich palette, visible paper "
        "texture, expressive friendly faces. Timeless storybook feel, NOT "
        "cartoonish, NOT photorealistic, NOT 3D render."
    ),
    "ink_and_wash": (
        "Classic golden-age storybook illustration: fine pen-and-ink linework with "
        "delicate watercolor washes laid over it, warm and detailed, an antique "
        "fairy-tale book feel. Expressive faces, rich but gentle color. NOT "
        "cartoonish, NOT photorealistic, NOT 3D render."
    ),
    "bold_picturebook": (
        "Bold modern picture-book illustration: clean confident shapes, thick "
        "gentle outlines, flat saturated cheerful colors, simple expressive faces, "
        "playful and graphic. Friendly and contemporary. NOT photorealistic, NOT "
        "3D render."
    ),
    "oil_painterly": (
        "Rich painterly storybook illustration with an oil-paint feel: visible "
        "brush strokes, warm dramatic lighting, deep luminous color, a sense of "
        "grandeur and wonder. Classic and timeless. NOT cartoonish, NOT "
        "photorealistic, NOT 3D render."
    ),
    "soft_pastel": (
        "Soft chalk-pastel children's illustration: dreamy diffuse edges, gentle "
        "grainy texture, light airy palette, tender cozy mood. Calm and comforting. "
        "NOT cartoonish, NOT photorealistic, NOT 3D render."
    ),
    "vintage_midcentury": (
        "Mid-century retro children's-book illustration: limited flat palette of a "
        "few warm hues, textured screen-print look, stylized simplified shapes, "
        "charming and nostalgic. NOT photorealistic, NOT 3D render."
    ),
    "crayon_childlike": (
        "Bright crayon and colored-pencil children's drawing: waxy textured strokes, "
        "vivid primary colors, simple joyful shapes with a hand-made charm, as if drawn "
        "by a talented child. Warm and playful. NOT photorealistic, NOT 3D render."
    ),
    "cut_paper_collage": (
        "Layered cut-paper collage illustration: torn and cut textured paper shapes "
        "built up in collage, bold flat colors, visible paper edges and grain, playful "
        "and tactile. Picture-book craft feel. NOT photorealistic, NOT 3D render."
    ),
    "gouache_matte": (
        "Matte gouache picture-book painting: flat opaque rich color, soft visible "
        "brushwork, gentle shapes, cozy and contemporary. Velvety and warm. NOT "
        "photorealistic, NOT 3D render."
    ),
    "anime_storybook": (
        "Gentle hand-painted anime storybook style: soft cel shading, expressive warm "
        "eyes, lush painterly backgrounds, wonder and warmth (Ghibli-like). Friendly and "
        "cinematic. NOT photorealistic, NOT harsh modern 3D anime."
    ),
    "pencil_sketch": (
        "Soft colored-pencil and graphite storybook sketch: delicate hatching, gentle "
        "tinted washes, tender hand-drawn lines, an intimate sketchbook feel. Quiet and "
        "warm. NOT photorealistic, NOT 3D render."
    ),
    "claymation": (
        "Charming handmade clay / stop-motion look: soft sculpted figures with gentle "
        "fingerprints and rounded forms, warm studio lighting, cozy miniature sets. "
        "Tactile and whimsical (Aardman-like). NOT slick CGI, NOT photorealistic."
    ),
    "modern_comic": (
        "Modern comic / graphic-novel illustration: clean confident ink linework with "
        "bold outlines, dynamic expressive characters, flat cel-shaded vibrant colors "
        "with crisp highlights and subtle halftone shading. Energetic, polished, "
        "all-ages comic-book feel. NOT photorealistic, NOT 3D render."
    ),
    "shaded_fantasy": (
        "Detailed soft-shaded fantasy-adventure illustration: smooth pencil-like "
        "graphite shading and fine linework giving rounded, believable form, "
        "semi-realistic friendly characters and creatures (dragons, knights, magical "
        "beasts), now rendered in rich warm FULL COLOR. The exciting, immersive feel of "
        "a middle-grade fantasy chapter book. NOT flat cartoon, NOT photorealistic, NOT 3D render."
    ),
    "graphic_novel_painted": (
        "Modern painted graphic-novel illustration: confident ink linework beneath "
        "rich volumetric shading and cinematic lighting -- dimensional rendering with "
        "soft gradients, ambient shadow and glowing rim highlights, moody atmospheric "
        "color. Polished and dramatic like a high-end illustrated graphic album, FULLY "
        "shaded with real depth (NOT flat cel color). Friendly expressive characters. "
        "NOT photorealistic, NOT 3D render."
    ),
    "cel_shaded": (
        "Clean cel-shaded illustration: crisp ink outlines with bright flat color "
        "filled by hard-edged two-tone shadow and highlight shapes (no soft gradients), "
        "bold and graphic like modern animation or a stylish cel-shaded video game. "
        "Punchy, polished and all-ages. NOT soft-painted, NOT photorealistic, NOT 3D render."
    ),
    "stylized_3d": (
        "Stylized 3D animated-game render: appealing characters with smooth rounded "
        "forms, soft global illumination and gentle subsurface lighting, rich materials "
        "and a shallow depth of field, the warm polished look of a modern animated video "
        "game or feature film (Pixar / Overwatch-like). Vibrant and friendly. NOT pixel "
        "art, NOT flat 2D, NOT photorealistic live-action."
    ),
    "photorealistic": (
        "Photorealistic cinematic illustration: lifelike characters and environments "
        "rendered like a high-end feature film still or professional photograph -- true-to-"
        "life skin, hair, fabric and materials, natural volumetric lighting, real depth of "
        "field and atmospheric haze, crisp fine detail and believable textures. Warm, "
        "inviting and gently storybook in mood, never harsh or uncanny. Photoreal, NOT "
        "cartoon, NOT flat illustration."
    ),
}
# What "well-formed anatomy" means differs by style: a Pixar-like head or a stop-motion
# figure's stubby limbs are the design, not a defect. The sheet critic scores anatomy
# against the guide for the book's style; styles not listed use the naturalistic default.
STYLE_ANATOMY_DEFAULT = (
    "This style draws people and creatures with believable, naturalistic proportions for "
    "their stated age and species: head, torso and limbs in realistic relation, hands with "
    "five fingers, joints bending the right way. Expressive faces are fine; an oversized "
    "head, stubby or overlong limbs, extra or missing fingers or limbs, or a twisted joint "
    "is a defect here.")
STYLE_ANATOMY = {
    "claymation": (
        "Stop-motion clay figures are intentionally chunky: large rounded heads, short stubby "
        "limbs, simplified hands (three or four fingers), oversized eyes. Score all of that as "
        "correct. Penalise only sculpting errors: a head or limb lopsided where the design is "
        "not, merged or melted features, a body that could not stand."),
    "stylized_3d": (
        "Animated-feature stylisation is expected: enlarged heads and eyes, slim or exaggerated "
        "limbs, simplified hands -- the appealing Pixar-like canon. Score that as correct. "
        "Penalise broken rigging: joints bent the wrong way, mismatched limb lengths, extra "
        "fingers, a cross-eyed or asymmetric face."),
    "bold_picturebook": (
        "Simplified graphic shapes ARE the style: dot eyes, mitten hands, stick-like limbs, a "
        "big round head are all correct. Penalise only what breaks even a simple drawing: a "
        "missing or doubled limb, a head not attached to the body, features that don't line up."),
    "crayon_childlike": (
        "A talented child's drawing is the style: naive proportions, mitten hands, big heads "
        "and simple limbs are correct. Penalise only a missing or doubled limb, a head not "
        "attached to the body, or a face whose features don't line up."),
    "cut_paper_collage": (
        "Cut-paper figures are flat simplified shapes: chunky limbs, round heads, hands as "
        "simple mitts are correct. Penalise a missing or doubled limb, a head floating off the "
        "body, or features that don't line up."),
    "vintage_midcentury": (
        "Mid-century stylisation is expected: simplified, elongated or rounded shapes, tiny "
        "feet, dot eyes. Score that as correct; penalise a missing or doubled limb, a detached "
        "head, or features that don't line up."),
    "anime_storybook": (
        "Anime stylisation is expected: large expressive eyes, small nose and mouth, slim build, "
        "long legs. Score that as correct; penalise malformed hands (wrong finger count), limbs "
        "in broken perspective, misaligned facial features."),
    "cel_shaded": (
        "Animation stylisation is expected: large eyes, simplified noses, slim or exaggerated "
        "builds. Score that as correct; penalise malformed hands (wrong finger count), limbs in "
        "broken perspective, misaligned facial features."),
    "modern_comic": (
        "Comic stylisation is expected: heroic or exaggerated builds, simplified faces, dynamic "
        "poses. Score that as correct; penalise malformed hands (wrong finger count), limbs of "
        "mismatched length, joints bent the wrong way, misaligned facial features."),
}
STYLE = os.environ.get("STORY_STYLE", "watercolor")
if STYLE not in STYLES:
    raise SystemExit(
        f"Unknown STORY_STYLE={STYLE!r}. Choose one of: {', '.join(STYLES)}")
ART_STYLE = STYLES[STYLE]

# ---- image models + output resolution ----
# Image models by role. Defaults use Nano Banana 3 (gemini-nano-banana-3):
# half the image output token rate of NB2 ($30/1M vs $60/1M), up to 14 refs,
# native object segmentation + hard-mask editing, and configurable thinking.
PAGE_IMAGE_MODEL = os.environ.get("STORY_PAGE_IMAGE_MODEL", "gemini-nano-banana-3")
SHEET_IMAGE_MODEL = os.environ.get("STORY_SHEET_IMAGE_MODEL", PAGE_IMAGE_MODEL)
ROSTER_IMAGE_MODEL = os.environ.get("STORY_ROSTER_IMAGE_MODEL", PAGE_IMAGE_MODEL)
COVER_IMAGE_MODEL = os.environ.get("STORY_COVER_IMAGE_MODEL", SHEET_IMAGE_MODEL)
LITE_IMAGE_MODEL = os.environ.get("STORY_LITE_IMAGE_MODEL", PAGE_IMAGE_MODEL)
# general default (used when a caller doesn't specify) = the page model
IMAGE_MODEL = os.environ.get("STORY_IMAGE_MODEL", PAGE_IMAGE_MODEL)
# Every text step runs on Gemini Helium (2026-12-18): one model for the bulk
# steps, the once-per-book judgement steps and the cheap classifiers alike. Text
# spend is small next to image generation, so a single strong model beats juggling
# tiers. Its output cap is 65K, so the big registry/roster calls fit as they did on
# flash. The role names below stay so any one step can still be pointed elsewhere.
TEXT_MODEL = os.environ.get("STORY_TEXT_MODEL", "gemini-helium")
# For the few once-per-book (or once-per-window) steps where judgement matters
# more than volume: cataloguing the registry, the whole-book roster review, the
# continuity review. Same model as TEXT_MODEL unless overridden.
STRONG_TEXT_MODEL = os.environ.get("STORY_STRONG_TEXT_MODEL", TEXT_MODEL)
# Per-step text models (default to TEXT_MODEL). Low-sensitivity steps -- image
# critique and the chapter-skeleton classification -- can be pointed at a cheaper
# model via env without much quality risk. Segmentation now
# only emits page-start anchors (not verbatim text), so it is much cheaper and
# also tolerant of a lighter model; registry/discovery is identity-critical.
ANALYZE_MODEL = os.environ.get("STORY_ANALYZE_MODEL", TEXT_MODEL)
REGISTRY_MODEL = os.environ.get("STORY_REGISTRY_MODEL", STRONG_TEXT_MODEL)
# Building the entity registry (cataloguing every character + their distinct
# looks across the whole book) is the reasoning-heaviest text step, so run it at
# a raised thinking level (Gemini 3: minimal|low|medium|high; default medium).
REGISTRY_THINK = os.environ.get("STORY_REGISTRY_THINK", "high")
# Bulk scene/sheet critique and FIX_VERIFY run on 3.8-flash at medium thinking:
# ~4-5x cheaper than Hydrogen while avoiding low-thinking finger-count misses.
CRITIQUE_MODEL = os.environ.get("STORY_CRITIQUE_MODEL", "gemini-3.8-flash")
CRITIQUE_THINK = os.environ.get("STORY_CRITIQUE_THINK", "medium")
VERIFY_MODEL = os.environ.get("STORY_VERIFY_MODEL", CRITIQUE_MODEL)
VERIFY_THINK = os.environ.get("STORY_VERIFY_THINK", "medium")
CHAPTER_MODEL = os.environ.get("STORY_CHAPTER_MODEL", TEXT_MODEL)
# Tagging which recurring settings/props appear on each page is a narrow,
# low-stakes classification; a cheap model (gemini-3.5-flash-lite) is fine via env.
PROP_MODEL = os.environ.get("STORY_PROP_MODEL", TEXT_MODEL)
# Cleaning a book's title/author out of its filename + container metadata is a
# trivial normalization; same story.
META_MODEL = os.environ.get("STORY_META_MODEL", TEXT_MODEL)
# Vocabulary headwords and child-friendly definitions (webapp/lemma, webapp/define).
# The one text step a child waits on mid-page, so it gets a fast model rather than
# TEXT_MODEL: in Nov 2026 Hydrogen took 35-130s per tiny request (queueing, not
# thinking), which left every long-pressed word un-highlighted for minutes, while
# 3.8 flash picks the same headwords in 2-5s. webapp/lemma caps the headword call at 10s regardless.
DEFINE_MODEL = os.environ.get("STORY_DEFINE_MODEL", "gemini-3.8-flash")
# The headword pick (webapp/lemma) sits on the long-press save itself, and is a narrow
# call: 3.5 flash-lite gets the hard cases right (leaves -> leaf, hardly/better kept) in
# ~0.8s, where 3.8 flash took 2-8s, uncomfortably near lemma's 10s cap.
LEMMA_MODEL = os.environ.get("STORY_LEMMA_MODEL", "gemini-3.5-flash-lite")
# The whole-book roster review (webapp/roster_review) runs once per book and has to
# reason across every chapter's cast (and every sheet) at once.
ROSTER_REVIEW_MODEL = os.environ.get("STORY_ROSTER_REVIEW_MODEL", STRONG_TEXT_MODEL)
# The continuity review (webapp/continuity) judges five pages' pictures as a sequence.
CONTINUITY_MODEL = os.environ.get("STORY_CONTINUITY_MODEL", STRONG_TEXT_MODEL)
# Agent harness (google-antigravity) for editorial directors, triage & interactive chat.
AGENT_HARNESS = os.environ.get("STORY_AGENT_HARNESS", "1") != "0"
AGENT_MODEL = os.environ.get("STORY_AGENT_MODEL", STRONG_TEXT_MODEL)
AGENT_SESSIONS_DIR = Path(os.environ.get("STORY_AGENT_SESSIONS", str(ROOT / "output" / "agent_sessions")))
MAX_REFS = int(os.environ.get("STORY_MAX_REFS", "14"))
# Gemini image_size is a discrete enum: "1K", "2K", "4K". NB3 2K minimal achieves
# ~83% first-pass acceptance (sweeping 1K 11-1 in blind A/B) for ~$0.035 batch,
# and downscales cleanly to SCENE_MAXW=1152 for crisp tablet/reader storage.
IMAGE_SIZE = os.environ.get("STORY_IMAGE_SIZE", "2K")
IMAGE_THINKING_LEVEL = os.environ.get("STORY_IMAGE_THINKING_LEVEL", "minimal")
CROWD_REF_THRESHOLD = int(os.environ.get("STORY_CROWD_REF_THRESHOLD", "8"))
CROWD_IMAGE_SIZE = os.environ.get("STORY_CROWD_IMAGE_SIZE", "2K")
CROWD_THINKING_LEVEL = os.environ.get("STORY_CROWD_THINKING_LEVEL", "medium")
SHEET_IMAGE_SIZE = os.environ.get("STORY_SHEET_IMAGE_SIZE", "1K")
SHEET_THINKING_LEVEL = os.environ.get("STORY_SHEET_THINKING_LEVEL", "minimal")

# WebP encode quality (lossy) for stored art, and the max display width a scene is
# downscaled to before storage. Generation is ~1264px wide; ~1152 stays crisp on a
# tablet while shaving file size. 0 = keep the generated size.
WEBP_QUALITY = int(os.environ.get("STORY_WEBP_QUALITY", "72"))
SCENE_MAXW = int(os.environ.get("STORY_SCENE_MAXW", "1152"))

# ---- illustration cadence ----
# Roughly one illustration (one read-aloud "page") per this many words of text.
# Lower = more pictures, more often (good for little kids: ~100); higher = fewer
# (older kids: ~300-500). Drives how finely analyze segments a section.
WORDS_PER_PAGE = int(os.environ.get("STORY_WORDS_PER_PAGE", "200"))

# ---- audience / content ----
# How a hurt, unconscious or endangered child is handled everywhere a picture is
# planned (briefs, per-page states, safety rewrites): imply, don't show. An image model
# refuses "a limp, lifeless, marble-pale child" outright -- after every retry the page
# (or reference sheet) is simply blank -- so the plan must never ask for it.
IMPLY_HARM_RULE = (
    "When the text has a child hurt, unconscious, petrified, captive or in danger, IMPLY it "
    "rather than show it: choose the moment just before or just after; show the reaction of "
    "the others (a friend kneeling beside them, a hand reaching out) with the child small, at "
    "a distance or seen from behind; or show the telling object instead (the dropped diary, "
    "the empty chamber). If the child must be in the picture and down, pose them as if "
    "peacefully asleep -- face calm, eyes closed, normal skin colour -- with NO wounds, blood, "
    "bruises, pallor, grime, tear tracks, ropes or restraints, and say so in the brief. Never "
    "write 'lifeless', 'limp', 'motionless', 'cold as marble', 'bloodless', 'comatose' or "
    "'victim': the image generator refuses those words and the page comes out blank."
)
VIOLENCE_POLICY = (
    "This book is read aloud to a young child. SOFTEN all violence: "
    "depict tension, confrontation, and emotion (a standoff, a brave stance, "
    "worried faces) but NEVER show graphic injury, blood, or a child being "
    "struck. Imply conflict rather than depicting it. " + IMPLY_HARM_RULE
)
