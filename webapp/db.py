"""SQLite storage for the storyteller web app.

Everything the app serves lives here -- book metadata, the uploaded book file,
the entity registry, roster reference sheets (image blobs), the per-page text,
and lazily-generated scene images (image blobs) -- so a single database file (a
mounted volume in Docker) is the whole persistent state.

Connections are opened per-call (WAL mode handles the server's threads + the
processing subprocess writing concurrently). Image bytes are stored as BLOBs.
"""
import json
import os
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("STORY_APP_DB", str(ROOT / "output" / "storyteller.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT,
    author        TEXT,
    filename      TEXT,
    style         TEXT,
    words_per_page INTEGER,
    age           TEXT,
    status        TEXT,        -- queued|extracting|registry|roster|segmenting|roster_check|ready|failed
    detail        TEXT,        -- human progress detail / error message
    num_pages     INTEGER DEFAULT 0,
    seg_ver       INTEGER DEFAULT 0,   -- bumps on re-segmentation (cache-busts image URLs)
    created_at    REAL
);
CREATE TABLE IF NOT EXISTS book_files (
    book_id  INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    mime     TEXT,
    data     BLOB
);
CREATE TABLE IF NOT EXISTS registries (
    book_id  INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    json     TEXT
);
CREATE TABLE IF NOT EXISTS chapters (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx        INTEGER,
    title      TEXT,
    first_page INTEGER,
    cast_json  TEXT,
    PRIMARY KEY (book_id, idx)
);
CREATE TABLE IF NOT EXISTS pages (
    book_id     INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx         INTEGER,
    chapter_idx INTEGER,
    title       TEXT,
    read_text   TEXT,
    setting     TEXT,
    brief       TEXT,
    cast_json   TEXT,
    image_anchor TEXT,
    PRIMARY KEY (book_id, idx)
);
CREATE TABLE IF NOT EXISTS sheets (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    entity_id  TEXT,
    variant_id TEXT,
    mime       TEXT,
    data       BLOB,
    PRIMARY KEY (book_id, entity_id, variant_id)
);
CREATE TABLE IF NOT EXISTS scenes (
    book_id  INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx      INTEGER,
    status   TEXT,            -- generating|done|failed
    mime     TEXT,
    data     BLOB,
    score    REAL,
    detail   TEXT,
    updated_at REAL,
    PRIMARY KEY (book_id, idx)
);
-- debug history: every generation run of a scene, and every attempt within it
-- (including rejected candidates), with the prompt and the critic's verdict.
CREATE TABLE IF NOT EXISTS scene_gens (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx        INTEGER,
    gen_id     INTEGER,         -- 1,2,3... each (re)generation of this page
    brief      TEXT,
    states     TEXT,            -- JSON {character: state}
    chosen     INTEGER,         -- attempt number that was kept
    final_score REAL,
    created_at REAL,
    PRIMARY KEY (book_id, idx, gen_id)
);
CREATE TABLE IF NOT EXISTS scene_attempts (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx        INTEGER,
    gen_id     INTEGER,
    attempt    INTEGER,
    mode       TEXT,            -- fresh|revise
    prompt     TEXT,            -- full image-generation prompt
    mime       TEXT,
    data       BLOB,            -- candidate image bytes (kept even if rejected)
    critique   TEXT,            -- full critic JSON (sub-scores, issues, fix_hint)
    min_score  REAL,
    avg_score  REAL,
    created_at REAL,
    PRIMARY KEY (book_id, idx, gen_id, attempt)
);
-- debug history for roster reference sheets (same idea as scene_gens/attempts,
-- keyed by entity+variant instead of page idx).
CREATE TABLE IF NOT EXISTS sheet_gens (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    entity_id  TEXT,
    variant_id TEXT,
    gen_id     INTEGER,
    descr      TEXT,
    chosen     INTEGER,
    final_score REAL,
    created_at REAL,
    PRIMARY KEY (book_id, entity_id, variant_id, gen_id)
);
CREATE TABLE IF NOT EXISTS sheet_attempts (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    entity_id  TEXT,
    variant_id TEXT,
    gen_id     INTEGER,
    attempt    INTEGER,
    prompt     TEXT,
    mime       TEXT,
    data       BLOB,
    critique   TEXT,
    min_score  REAL,
    avg_score  REAL,
    created_at REAL,
    PRIMARY KEY (book_id, entity_id, variant_id, gen_id, attempt)
);
CREATE TABLE IF NOT EXISTS style_samples (
    style_key  TEXT PRIMARY KEY,
    mime       TEXT,
    data       BLOB
);
-- One cover illustration per book (library card + EPUB cover), drawn from the
-- book's own roster sheets so its characters match the interior art.
CREATE TABLE IF NOT EXISTS covers (
    book_id    INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    mime       TEXT,
    data       BLOB,
    prompt     TEXT,
    cast_json  TEXT,        -- the roster members referenced, for debugging/redraw
    created_at REAL
);
-- ===== batch "illustrate the whole book" bake =====
-- One row per book bake: the overall state machine + progress for the hub/roster UI.
CREATE TABLE IF NOT EXISTS batch_bake (
    book_id     INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    status      TEXT,        -- roster_review|baking|done|failed|cancelled
    round       INTEGER DEFAULT 0,
    total_pages INTEGER DEFAULT 0,
    done_pages  INTEGER DEFAULT 0,
    detail      TEXT,
    created_at  REAL,
    updated_at  REAL
);
-- Live per-page state carried ACROSS async batch rounds (the persisted form of the
-- interactive loop's carry-forward). Image bytes: draft_blob = current img2img seed
-- for a revise (full display quality); best_blob = best candidate so far. Scalar
-- carry-forward (mode/pending_defect/escalate/edit_instr/ref_chars) rides in carry_json.
CREATE TABLE IF NOT EXISTS batch_page_state (
    book_id      INTEGER REFERENCES books(id) ON DELETE CASCADE,
    idx          INTEGER,
    status       TEXT,       -- pending|drafting|critiquing|verifying|revising|done|failed
    round        INTEGER DEFAULT 0,
    attempt      INTEGER DEFAULT 0,   -- attempts used so far (also the scene_attempts counter)
    gen_id       INTEGER,             -- the scene_gens gen_id for this bake
    done         INTEGER DEFAULT 0,
    best_score   REAL,
    best_attempt INTEGER,
    best_blob    BLOB,
    draft_blob   BLOB,
    carry_json   TEXT,
    updated_at   REAL,
    PRIMARY KEY (book_id, idx)
);
-- Submitted Batch API jobs, so a restarted bake reattaches instead of resubmitting.
CREATE TABLE IF NOT EXISTS batch_jobs (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    round      INTEGER,
    kind       TEXT,         -- generate|critique|verify|judge
    job_name   TEXT,
    state      TEXT,         -- last-seen JOB_STATE_*
    created_at REAL,
    updated_at REAL,
    PRIMARY KEY (book_id, round, kind)
);
-- one row per submitted Batch API job + its request count, so the cost page can show
-- how many batch requests are still outstanding (the API doesn't report per-request
-- progress mid-flight). Whether a job is still in flight is decided against the LIVE
-- Batch API job list, so there's no state column to keep in sync here.
CREATE TABLE IF NOT EXISTS batch_reqs (
    job_name   TEXT PRIMARY KEY,
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    kind       TEXT,         -- coarse: image|text
    n_reqs     INTEGER,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS progress (
    book_id    INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    position   INTEGER,
    updated_at REAL
);
-- one row per book EPUB build job (bake-if-needed -> build -> write file).
CREATE TABLE IF NOT EXISTS epub_jobs (
    book_id    INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    status     TEXT,        -- baking|building|ready|failed
    detail     TEXT,
    size       INTEGER,     -- bytes of the finished .epub
    updated_at REAL
);
-- reading history: one row per reading *session* (a stretch of reading with no
-- big gap). Progress reports arrive debounced every page turn; instead of a row
-- per report we coalesce consecutive reports on the same book into one session
-- (start/end position + first/last time + how many turns).
CREATE TABLE IF NOT EXISTS reading_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER REFERENCES books(id) ON DELETE CASCADE,
    started_at  REAL,
    updated_at  REAL,
    start_pos   INTEGER,
    end_pos     INTEGER,
    -- Furthest page reached during the session. end_pos is wherever the reader
    -- happened to stop, which moves *backwards* when they page back to re-read;
    -- keeping the high-water mark separately is what lets progress be reported
    -- without it regressing mid-session.
    max_pos     INTEGER,
    -- Position changes seen, so a row still on 1 is a book that was opened and
    -- never paged. Those stay out of the reported history (see reading_history).
    events      INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS reading_log_book ON reading_log(book_id, updated_at);
CREATE INDEX IF NOT EXISTS scenes_book_status ON scenes(book_id, status);
CREATE INDEX IF NOT EXISTS pages_book_chapter ON pages(book_id, chapter_idx, idx);
-- Durable record of local worker subprocesses. PID is diagnostic only; lifecycle
-- status, not a reused OS PID, is authoritative after a server restart.
CREATE TABLE IF NOT EXISTS jobs (
    book_id     INTEGER REFERENCES books(id) ON DELETE CASCADE,
    kind        TEXT,       -- process|bake|epub
    status      TEXT,       -- running|done|failed|cancelled|interrupted
    pid         INTEGER,
    execution_name TEXT,
    detail      TEXT,
    started_at  REAL,
    finished_at REAL,
    updated_at  REAL,
    PRIMARY KEY (book_id, kind)
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, updated_at);
-- Continuity review: a critic's verdict on a run of consecutive illustrated pages
-- (see webapp/continuity.py). One row per window; `json` is the full review
-- (issues, per-page edits, proposed new entities/variants), applied_at is set
-- once its recommendations were written into the registry/pages.
CREATE TABLE IF NOT EXISTS continuity_reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER REFERENCES books(id) ON DELETE CASCADE,
    start_idx   INTEGER,
    end_idx     INTEGER,
    json        TEXT,
    created_at  REAL,
    applied_at  REAL,
    applied_json TEXT
);
CREATE INDEX IF NOT EXISTS continuity_book ON continuity_reviews(book_id, created_at);
-- The children words are kept for. Each book can have a default kid
-- (books.kid_id); a book read to several kids has none and asks per word.
CREATE TABLE IF NOT EXISTS kids (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at REAL
);
-- Vocabulary words picked out while reading (long-press a word in the reader).
-- Each belongs to one kid (kid_id), or to nobody yet (NULL) when it came from a
-- shared book and hasn't been assigned. A kid has one row per word across all
-- their books -- one memory, one spaced-repetition card -- while unassigned
-- words are unique per book (the two partial indexes below). `book_id` and
-- `context`/`page` say where the word was first met. book_id is SET NULL on
-- book delete so a kid keeps the words (and progress) from a book that's gone.
-- `word` is the headword it's learned under ("devour"), picked by the text model
-- (webapp/lemma); `forms` is a JSON list of how it was printed ("devoured", ...),
-- NULL for words saved before headwords existed (lemma.backfill fixes those).
-- seen_count/last_seen_at record re-picks of a word already on the list.
-- Spaced repetition (FSRS, see webapp/srs.py): `srs` is the scheduler's card
-- state as JSON, `due_at` when it next wants the word (NULL = never reviewed,
-- which counts as due), `reviews` how many times it has been graded.
CREATE TABLE IF NOT EXISTS vocab (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id      INTEGER REFERENCES books(id) ON DELETE SET NULL,
    kid_id       INTEGER REFERENCES kids(id) ON DELETE CASCADE,
    word         TEXT NOT NULL,
    forms        TEXT,
    context      TEXT,
    page         INTEGER,
    created_at   REAL,
    last_seen_at REAL,
    seen_count   INTEGER DEFAULT 1,
    srs          TEXT,
    due_at       REAL,
    reviewed_at  REAL,
    reviews      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS vocab_created ON vocab(created_at);
CREATE UNIQUE INDEX IF NOT EXISTS vocab_kid_word ON vocab(kid_id, word) WHERE kid_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS vocab_unassigned_word ON vocab(book_id, word) WHERE kid_id IS NULL;
-- Every grade given to a vocab word ("knew it" = FSRS Good, "didn't know" =
-- Again), with the scheduler's review log. The card state in vocab.srs is
-- enough to schedule; this history is what an FSRS optimizer fits per-child
-- parameters from once there are enough reviews.
CREATE TABLE IF NOT EXISTS vocab_reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vocab_id    INTEGER REFERENCES vocab(id) ON DELETE CASCADE,
    book_id     INTEGER,
    rating      INTEGER,
    reviewed_at REAL,
    log         TEXT
);
CREATE INDEX IF NOT EXISTS vocab_reviews_vocab ON vocab_reviews(vocab_id, reviewed_at);
-- Local fallback cache for child-friendly vocab definitions, used only when
-- Firestore isn't configured (see webapp/define.py). Keyed by word + a hash of
-- the sentence it came from; `json` is the same record Firestore would hold.
CREATE TABLE IF NOT EXISTS definitions (
    key        TEXT PRIMARY KEY,
    json       TEXT NOT NULL,
    created_at REAL
);
-- Curated borderless, character-free medium specimens per style key (Wave 0 Style Lock).
CREATE TABLE IF NOT EXISTS style_medium_refs (
    style_key  TEXT PRIMARY KEY,
    mime       TEXT,
    data       BLOB,
    updated_at REAL
);
-- Resumable Antigravity SDK agent sessions (director / continuity triage / page chat).
CREATE TABLE IF NOT EXISTS agent_sessions (
    book_id    INTEGER REFERENCES books(id) ON DELETE CASCADE,
    scope      TEXT NOT NULL,
    session_id TEXT NOT NULL,
    state_json TEXT,
    updated_at REAL,
    PRIMARY KEY (book_id, scope)
);
"""


def conn() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB), timeout=60)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=60000")
    return c


_VOCAB_COLS = ("id", "book_id", "kid_id", "word", "forms", "context", "page", "created_at",
               "last_seen_at", "seen_count", "srs", "due_at", "reviewed_at", "reviews")


def _rebuild_vocab_for_kids():
    """Bring a vocab table from before kids existed into the current shape.

    The old table had UNIQUE(book_id, word) and books cascading their words away;
    SQLite can't drop a table constraint or change a foreign key in place, so the
    table is rebuilt (create new, copy, drop old, rename -- SQLite's documented
    recipe). Foreign keys are off for it: with them on, DROP TABLE vocab would
    cascade-delete every row of vocab_reviews. Existing words come over with no
    kid, which is what the "needs a kid" triage is for. Idempotent: does nothing
    once kid_id exists (or before the table does)."""
    c = sqlite3.connect(str(DB), timeout=60)
    c.isolation_level = None   # manage the transaction (and the PRAGMA) by hand
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(vocab)")}
        if not cols or "kid_id" in cols:
            return
        ddl = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS vocab ("):]
        ddl = ddl[:ddl.index(");") + 2].replace("EXISTS vocab (", "EXISTS vocab_new (", 1)
        keep = ",".join(x for x in _VOCAB_COLS if x in cols)
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DROP TABLE IF EXISTS vocab_new")
            c.execute(ddl)
            c.execute(f"INSERT INTO vocab_new({keep}) SELECT {keep} FROM vocab")
            c.execute("DROP TABLE vocab")
            c.execute("ALTER TABLE vocab_new RENAME TO vocab")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()


def init():
    """Initialize the current schema and apply idempotent legacy upgrades.

    `schema_version` records the latest migration for operators and tests; the
    column checks keep existing single-file installations upgrade-safe.
    """
    with conn() as c:
        # An earlier one-off experiment created a continuity_reviews table with a
        # different shape (status/report). Keep its rows aside rather than clobber
        # them; the table the app uses is the one in SCHEMA. Must run before the
        # schema script, whose index on created_at fails against the old shape.
        ccols = {r["name"] for r in c.execute("PRAGMA table_info(continuity_reviews)")}
        if ccols and "json" not in ccols:
            c.execute("DROP INDEX IF EXISTS continuity_book")
            c.execute("ALTER TABLE continuity_reviews RENAME TO continuity_reviews_old")
        _rebuild_vocab_for_kids()
        c.executescript(SCHEMA)
        c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        if not c.execute("SELECT 1 FROM schema_version").fetchone():
            c.execute("INSERT INTO schema_version(version) VALUES (1)")
        # migrate older DBs that predate columns added above
        cols = {r["name"] for r in c.execute("PRAGMA table_info(books)")}
        if "seg_ver" not in cols:
            c.execute("ALTER TABLE books ADD COLUMN seg_ver INTEGER DEFAULT 0")
        if "illustration_mode" not in cols:   # 'lazy' (default) | 'batch'
            c.execute("ALTER TABLE books ADD COLUMN illustration_mode TEXT DEFAULT 'lazy'")
        pcols = {r["name"] for r in c.execute("PRAGMA table_info(pages)")}
        if "image_anchor" not in pcols:
            c.execute("ALTER TABLE pages ADD COLUMN image_anchor TEXT")
        scols = {r["name"] for r in c.execute("PRAGMA table_info(scenes)")}
        if "trace" not in scols:   # per-attempt critique/revise log (JSON)
            c.execute("ALTER TABLE scenes ADD COLUMN trace TEXT")
        bcols = {r["name"] for r in c.execute("PRAGMA table_info(batch_bake)")}
        if "progress" not in bcols:   # live phase/step/ETA inputs (JSON), see bake_progress
            c.execute("ALTER TABLE batch_bake ADD COLUMN progress TEXT")
        lcols = {r["name"] for r in c.execute("PRAGMA table_info(reading_log)")}
        jcols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        if "execution_name" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN execution_name TEXT")
        vcols = {r["name"] for r in c.execute("PRAGMA table_info(vocab)")}
        if "forms" not in vcols:   # printed forms of a headword (webapp/lemma)
            c.execute("ALTER TABLE vocab ADD COLUMN forms TEXT")
        if "kid_id" not in cols:   # a book's default kid for vocab words
            c.execute("ALTER TABLE books ADD COLUMN kid_id INTEGER "
                      "REFERENCES kids(id) ON DELETE SET NULL")
        if "max_pos" not in lcols:
            c.execute("ALTER TABLE reading_log ADD COLUMN max_pos INTEGER")
            # Best available backfill: pre-existing rows only recorded where the
            # session began and ended, so the furthest known point is the later
            # of the two. Sessions that peaked mid-way and paged back are
            # under-counted, which is not recoverable from what was stored.
            c.execute("UPDATE reading_log SET max_pos=MAX(start_pos, end_pos) "
                      "WHERE max_pos IS NULL")
        # Uploads used to seed a page-0 progress row stamped with the upload time,
        # which now reads as "last read at upload". Drop the ones no reader ever
        # touched (position 0 and no reading session) so an unread book sorts by
        # upload time and shows no "read ... ago" on its card. Idempotent.
        c.execute("DELETE FROM progress WHERE position=0 AND book_id NOT IN "
                  "(SELECT book_id FROM reading_log)")
        c.execute("UPDATE schema_version SET version=1")


# ---------------- books ----------------

def create_book(title, author, filename, style, words_per_page, mime, data) -> int:
    # books.age is left NULL: the audience age used to be threaded into the prompts
    # but never mattered to the pictures (and was never kept up to date), so it was
    # dropped from the upload form; the column stays for old rows.
    with conn() as c:
        cur = c.execute(
            "INSERT INTO books(title,author,filename,style,words_per_page,"
            "status,detail,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (title, author, filename, style, words_per_page,
             "queued", "queued for processing", time.time()))
        bid = cur.lastrowid
        c.execute("INSERT INTO book_files(book_id,mime,data) VALUES (?,?,?)",
                  (bid, mime, data))
        # No progress row yet: one appears the first time a reader reports a
        # position, so "has a progress row" means "has been read" (the library
        # orders on it). Readers of a book with no row start at page 0 anyway.
    return bid


def set_status(book_id, status, detail=None):
    with conn() as c:
        c.execute("UPDATE books SET status=?, detail=? WHERE id=?",
                  (status, detail, book_id))


def set_num_pages(book_id, n):
    with conn() as c:
        c.execute("UPDATE books SET num_pages=? WHERE id=?", (n, book_id))


def fill_metadata(book_id, title=None, author=None, force=False) -> dict:
    """Fill in a book's title/author from extracted metadata. By default only
    fills fields left blank (so a title/author the user typed at upload is never
    overwritten); force=True overwrites even a non-blank field (used by the
    one-off backfill to re-clean auto-derived values). Returns what changed."""
    changed = {}
    with conn() as c:
        r = c.execute("SELECT title, author FROM books WHERE id=?",
                      (book_id,)).fetchone()
        if not r:
            return changed
        title = (title or "").strip()
        author = (author or "").strip()
        if title and (force or not (r["title"] or "").strip()) and title != r["title"]:
            changed["title"] = title
        if author and (force or not (r["author"] or "").strip()) and author != r["author"]:
            changed["author"] = author
        if changed:
            c.execute("UPDATE books SET title=COALESCE(?,title), "
                      "author=COALESCE(?,author) WHERE id=?",
                      (changed.get("title"), changed.get("author"), book_id))
    return changed


def get_book(book_id) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        return dict(r) if r else None


def list_books() -> list[dict]:
    """Every book, most recently read first. The order comes from the server-side
    progress row (written by every reader on every device), so the library looks
    the same on the phone and the tablet. A book nobody has opened yet sorts by
    its upload time instead, so a fresh import still lands at the top."""
    with conn() as c:
        rows = c.execute(
            "SELECT b.*, COALESCE(p.position,0) AS position, "
            "p.updated_at AS read_at "
            "FROM books b LEFT JOIN progress p ON p.book_id=b.id "
            "ORDER BY COALESCE(p.updated_at, b.created_at) DESC, b.id DESC").fetchall()
        return [dict(r) for r in rows]


# ---------------- durable worker jobs ----------------

def job_start(book_id, kind, pid=None, execution_name=None):
    now = time.time()
    with conn() as c:
        c.execute("INSERT INTO jobs(book_id,kind,status,pid,execution_name,detail,started_at,finished_at,updated_at) "
                  "VALUES (?,?, 'running', ?, ?, NULL, ?, NULL, ?) "
                  "ON CONFLICT(book_id,kind) DO UPDATE SET status='running', pid=excluded.pid, "
                  "execution_name=excluded.execution_name, "
                  "detail=NULL, started_at=excluded.started_at, finished_at=NULL, updated_at=excluded.updated_at",
                  (book_id, kind, pid, execution_name, now, now))


def job_finish(book_id, kind, status="done", detail=None):
    if status not in ("done", "failed", "cancelled", "interrupted"):
        raise ValueError(f"invalid job status: {status}")
    now = time.time()
    with conn() as c:
        c.execute("UPDATE jobs SET status=?, detail=?, finished_at=?, updated_at=? "
                  "WHERE book_id=? AND kind=?", (status, detail, now, now, book_id, kind))


def jobs_for_book(book_id) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM jobs WHERE book_id=? ORDER BY started_at DESC", (book_id,))]


def interrupt_running_jobs() -> int:
    """Mark jobs that died with the previous web-server process for diagnosis."""
    now = time.time()
    with conn() as c:
        return c.execute("UPDATE jobs SET status='interrupted', detail='server restarted', "
                         "finished_at=?, updated_at=? WHERE status='running'", (now, now)).rowcount


def delete_book(book_id):
    """Delete DB state and the regenerable EPUB artifact for one book."""
    with conn() as c:
        # a kid's words outlive the book (book_id goes NULL); unassigned ones
        # would be orphans nobody can triage, so they go with it
        c.execute("DELETE FROM vocab WHERE book_id=? AND kid_id IS NULL", (book_id,))
        c.execute("DELETE FROM books WHERE id=?", (book_id,))
    path = epub_path(book_id)
    try:
        path.unlink()
    except FileNotFoundError:
        pass


IN_PROGRESS = ("queued", "extracting", "registry", "roster", "segmenting",
               "roster_check", "processing", "warming")


def books_in_progress() -> list[int]:
    """Books whose processing was interrupted (non-terminal status) -- used to
    re-launch them after a restart."""
    qs = ",".join("?" * len(IN_PROGRESS))
    with conn() as c:
        rows = c.execute(f"SELECT id FROM books WHERE status IN ({qs})",
                         IN_PROGRESS).fetchall()
        return [r["id"] for r in rows]


def clear_segmentation(book_id):
    """Drop a book's chapters/pages so segmentation can be redone cleanly (global
    page numbering depends on every chapter, so a partial redo can't be stitched).
    Scenes are dropped too: re-segmentation can change a page's text, which would
    make any image keyed to that page index stale."""
    with conn() as c:
        c.execute("DELETE FROM pages WHERE book_id=?", (book_id,))
        c.execute("DELETE FROM chapters WHERE book_id=?", (book_id,))
        c.execute("DELETE FROM scenes WHERE book_id=?", (book_id,))
        # bump the segmentation version so cached image URLs (?v=) refresh
        c.execute("UPDATE books SET seg_ver = seg_ver + 1 WHERE id=?", (book_id,))


def get_book_file(book_id) -> tuple[str, bytes] | None:
    with conn() as c:
        r = c.execute("SELECT mime,data FROM book_files WHERE book_id=?",
                      (book_id,)).fetchone()
        return (r["mime"], r["data"]) if r else None


# ---------------- registry ----------------

def save_registry(book_id, registry: dict):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO registries(book_id,json) VALUES (?,?)",
                  (book_id, json.dumps(registry, ensure_ascii=False)))


def get_registry(book_id) -> dict:
    with conn() as c:
        r = c.execute("SELECT json FROM registries WHERE book_id=?",
                      (book_id,)).fetchone()
        return json.loads(r["json"]) if r else {"entities": []}


# ---------------- chapters + pages ----------------

def add_chapter(book_id, idx, title, first_page, cast):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO chapters(book_id,idx,title,first_page,"
                  "cast_json) VALUES (?,?,?,?,?)",
                  (book_id, idx, title, first_page,
                   json.dumps(cast, ensure_ascii=False)))


def get_chapters(book_id) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT idx,title,first_page FROM chapters "
                         "WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()
        return [dict(r) for r in rows]


def get_chapter_cast(book_id, chapter_idx) -> list[dict]:
    with conn() as c:
        r = c.execute("SELECT cast_json FROM chapters WHERE book_id=? AND idx=?",
                      (book_id, chapter_idx)).fetchone()
        return json.loads(r["cast_json"]) if r and r["cast_json"] else []


def add_page(book_id, idx, chapter_idx, title, read_text, setting, brief, cast,
             image_anchor=None):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO pages(book_id,idx,chapter_idx,title,"
                  "read_text,setting,brief,cast_json,image_anchor) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (book_id, idx, chapter_idx, title, read_text, setting, brief,
                   json.dumps(cast, ensure_ascii=False), image_anchor))


def update_page_text(book_id, idx, read_text):
    """Replace one page's text in place. Only the text changes -- page numbering,
    cast and any illustration already drawn for this page stay as they are (see
    webapp/reflow.py, which re-applies the source book's formatting)."""
    with conn() as c:
        c.execute("UPDATE pages SET read_text=? WHERE book_id=? AND idx=?",
                  (read_text, book_id, idx))


def get_pages(book_id) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT idx,chapter_idx,title,read_text,image_anchor FROM pages "
            "WHERE book_id=? ORDER BY idx", (book_id,)).fetchall()
        return [dict(r) for r in rows]


def page_casts(book_id) -> list[tuple[int, list[dict]]]:
    """(idx, parsed cast) for every page, in order -- the whole-book cast view the
    roster review needs without loading every page's text."""
    with conn() as c:
        rows = c.execute("SELECT idx,cast_json FROM pages WHERE book_id=? ORDER BY idx",
                         (book_id,)).fetchall()
        return [(r["idx"], json.loads(r["cast_json"]) if r["cast_json"] else []) for r in rows]


def page_briefs(book_id, limit: int = 6, skip_blank: bool = True) -> list[str]:
    """The first `limit` non-empty illustration briefs. get_pages() deliberately
    omits the heavy text columns, so anything wanting briefs needs this rather than
    a .get('brief') that silently returns None on every page."""
    with conn() as c:
        rows = c.execute("SELECT brief FROM pages WHERE book_id=? "
                         + ("AND brief IS NOT NULL AND brief != '' " if skip_blank else "")
                         + "ORDER BY idx LIMIT ?", (book_id, limit)).fetchall()
        return [r["brief"] for r in rows]


def variant_usage(book_id) -> dict:
    """{(entity_id, variant_id): {"pages": n, "first": earliest page idx}}.

    The only honest answer to "what does this character look like in THIS book" --
    the registry lists every variant with equal standing, so a one-scene infant
    variant is indistinguishable from the look 200 pages use without counting.
    `first` is what separates a look the reader meets early from an end-state one
    (King Caspian, marooned Jim) that would be a spoiler on a cover."""
    out: dict = {}
    with conn() as c:
        rows = c.execute("SELECT idx, cast_json FROM pages WHERE book_id=? ORDER BY idx",
                         (book_id,)).fetchall()
    for r in rows:
        for m in json.loads(r["cast_json"] or "[]"):
            eid = m.get("entity_id")
            if not eid:
                continue
            rec = out.setdefault((eid, m.get("variant_id") or "default"),
                                 {"pages": 0, "first": r["idx"]})
            rec["pages"] += 1
            rec["first"] = min(rec["first"], r["idx"])
    return out


def update_page_plan(book_id, idx, brief=None, setting=None, cast=None):
    """Rewrite what a page's illustration is planned FROM -- its brief, setting
    and/or cast -- leaving the text and any drawn image alone. None = keep. Used
    when a continuity review corrects a page's plan before it is redrawn."""
    sets, args = [], []
    if brief is not None:
        sets.append("brief=?"); args.append(brief)
    if setting is not None:
        sets.append("setting=?"); args.append(setting)
    if cast is not None:
        sets.append("cast_json=?"); args.append(json.dumps(cast, ensure_ascii=False))
    if not sets:
        return
    args += [book_id, idx]
    with conn() as c:
        c.execute(f"UPDATE pages SET {', '.join(sets)} WHERE book_id=? AND idx=?", args)


def get_page(book_id, idx) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM pages WHERE book_id=? AND idx=?",
                      (book_id, idx)).fetchone()
        return dict(r) if r else None


def set_page_cast(book_id, idx: int, cast: list[dict]):
    with conn() as c:
        c.execute("UPDATE pages SET cast_json=? WHERE book_id=? AND idx=?",
                  (json.dumps(cast), book_id, idx))


def swap_page_variant(book_id, entity_id: str, from_variant: str,
                      to_variant: str, pages: set[int] | None = None) -> list[int]:
    changed = []
    with conn() as c:
        rows = c.execute("SELECT idx, cast_json FROM pages WHERE book_id=? ORDER BY idx",
                         (book_id,)).fetchall()
        for r in rows:
            idx = r["idx"]
            if pages is not None and idx not in pages:
                continue
            raw = r["cast_json"]
            if not raw:
                continue
            cast = json.loads(raw)
            dirty = False
            for item in cast:
                if item.get("entity_id") == entity_id and item.get("variant_id") == from_variant:
                    item["variant_id"] = to_variant
                    dirty = True
            if dirty:
                c.execute("UPDATE pages SET cast_json=? WHERE book_id=? AND idx=?",
                          (json.dumps(cast), book_id, idx))
                changed.append(idx)
    return changed


# ---------------- sheets (roster reference images) ----------------

def save_sheet(book_id, entity_id, variant_id, data, mime="image/webp"):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO sheets(book_id,entity_id,variant_id,"
                  "mime,data) VALUES (?,?,?,?,?)",
                  (book_id, entity_id, variant_id, mime, data))


def get_sheet(book_id, entity_id, variant_id) -> bytes | None:
    with conn() as c:
        r = c.execute("SELECT data FROM sheets WHERE book_id=? AND entity_id=? "
                      "AND variant_id=?", (book_id, entity_id, variant_id)).fetchone()
        return r["data"] if r else None


def get_any_sheet(book_id, entity_id, exclude_variant_id=None) -> bytes | None:
    """Any already-drawn *real* variant sheet for this entity (optionally excluding
    one variant) -- used as an identity reference when drawing another of its
    variants. Synthetic aspect refs (variant ids starting with '__', e.g. the
    interior/aboard view) are excluded so they don't cross-contaminate."""
    with conn() as c:
        if exclude_variant_id is not None:
            r = c.execute("SELECT data FROM sheets WHERE book_id=? AND entity_id=? "
                          "AND variant_id != ? AND substr(variant_id,1,2) != '__' LIMIT 1",
                          (book_id, entity_id, exclude_variant_id)).fetchone()
        else:
            r = c.execute("SELECT data FROM sheets WHERE book_id=? AND entity_id=? "
                          "AND substr(variant_id,1,2) != '__' LIMIT 1",
                          (book_id, entity_id)).fetchone()
        return r["data"] if r else None


def list_sheets(book_id) -> list:
    """(entity_id, variant_id) for every already-drawn sheet of this book."""
    with conn() as c:
        return [(r["entity_id"], r["variant_id"]) for r in c.execute(
            "SELECT entity_id, variant_id FROM sheets WHERE book_id=? AND length(data)>0",
            (book_id,))]


def iter_scene_blobs(book_id) -> list:
    """(idx, data) for every stored scene image of this book."""
    with conn() as c:
        return [(r["idx"], r["data"]) for r in c.execute(
            "SELECT idx, data FROM scenes WHERE book_id=? AND length(data)>0", (book_id,))]


def update_scene_blob(book_id, idx, data, mime="image/webp"):
    with conn() as c:
        c.execute("UPDATE scenes SET data=?, mime=? WHERE book_id=? AND idx=?",
                  (data, mime, book_id, idx))


def has_sheet(book_id, entity_id, variant_id) -> bool:
    with conn() as c:
        r = c.execute("SELECT 1 FROM sheets WHERE book_id=? AND entity_id=? AND "
                      "variant_id=?", (book_id, entity_id, variant_id)).fetchone()
        return r is not None


# ---------------- scenes (lazily generated page images) ----------------

def scene_row(book_id, idx) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT status,score,detail FROM scenes WHERE book_id=? "
                      "AND idx=?", (book_id, idx)).fetchone()
        return dict(r) if r else None


def scene_status(book_id, idx) -> str | None:
    r = scene_row(book_id, idx)
    return r["status"] if r else None


def scene_score(book_id, idx):
    r = scene_row(book_id, idx)
    return r["score"] if r else None


def scene_data(book_id, idx) -> bytes | None:
    """The finished image bytes, or None if not generated yet."""
    with conn() as c:
        r = c.execute("SELECT data FROM scenes WHERE book_id=? AND idx=? AND "
                      "status='done'", (book_id, idx)).fetchone()
        return r["data"] if r and r["data"] else None


def delete_scene(book_id, idx):
    """Drop one page's stored scene image so it regenerates on next request."""
    with conn() as c:
        c.execute("DELETE FROM scenes WHERE book_id=? AND idx=?", (book_id, idx))


def scene_set_status(book_id, idx, status, detail=None):
    with conn() as c:
        c.execute("INSERT INTO scenes(book_id,idx,status,detail,updated_at) "
                  "VALUES (?,?,?,?,?) ON CONFLICT(book_id,idx) DO UPDATE SET "
                  "status=excluded.status, detail=excluded.detail, "
                  "updated_at=excluded.updated_at",
                  (book_id, idx, status, detail, time.time()))


def scene_store(book_id, idx, data, score, mime="image/webp", trace=None):
    with conn() as c:
        c.execute("INSERT INTO scenes(book_id,idx,status,mime,data,score,trace,updated_at) "
                  "VALUES (?,?,'done',?,?,?,?,?) ON CONFLICT(book_id,idx) DO UPDATE SET "
                  "status='done', mime=excluded.mime, data=excluded.data, "
                  "score=excluded.score, trace=excluded.trace, detail=NULL, "
                  "updated_at=excluded.updated_at",
                  (book_id, idx, mime, data, score, trace, time.time()))


def scene_trace(book_id, idx):
    """The per-attempt critique/revise log (JSON dict) for a drawn scene, or None."""
    with conn() as c:
        r = c.execute("SELECT trace FROM scenes WHERE book_id=? AND idx=?",
                      (book_id, idx)).fetchone()
    if not r or not r["trace"]:
        return None
    try:
        return json.loads(r["trace"])
    except (ValueError, TypeError):
        return None


# ---- debug generation history (scene_gens / scene_attempts) ----

def next_gen_id(book_id, idx) -> int:
    with conn() as c:
        r = c.execute("SELECT COALESCE(MAX(gen_id),0)+1 AS g FROM scene_gens "
                      "WHERE book_id=? AND idx=?", (book_id, idx)).fetchone()
    return r["g"]


def scene_attempt_add(book_id, idx, gen_id, attempt, mode, prompt, data,
                      critique, min_score, avg_score, mime="image/webp"):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO scene_attempts(book_id,idx,gen_id,attempt,mode,"
                  "prompt,mime,data,critique,min_score,avg_score,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (book_id, idx, gen_id, attempt, mode, prompt, mime, data,
                   critique, min_score, avg_score, time.time()))


def scene_gen_add(book_id, idx, gen_id, brief, states, chosen, final_score):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO scene_gens(book_id,idx,gen_id,brief,states,"
                  "chosen,final_score,created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (book_id, idx, gen_id, brief, states, chosen, final_score, time.time()))


def debug_pages(book_id) -> list[dict]:
    """Pages that have generation history: idx, title, #gens, #attempts, best score."""
    with conn() as c:
        rows = c.execute(
            "SELECT g.idx AS idx, COUNT(DISTINCT g.gen_id) AS gens, "
            "COUNT(a.attempt) AS attempts, MAX(g.final_score) AS score "
            "FROM scene_gens g LEFT JOIN scene_attempts a "
            "ON a.book_id=g.book_id AND a.idx=g.idx AND a.gen_id=g.gen_id "
            "WHERE g.book_id=? GROUP BY g.idx ORDER BY g.idx", (book_id,)).fetchall()
        pages = {p["idx"]: p["title"] for p in
                 c.execute("SELECT idx,title FROM pages WHERE book_id=?", (book_id,))}
    return [{"idx": r["idx"], "title": pages.get(r["idx"], ""), "gens": r["gens"],
             "attempts": r["attempts"], "score": r["score"]} for r in rows]


def page_attempt_rows(book_id) -> list[dict]:
    """For each page's current (latest) scene generation: how many image attempts
    it took (n), which attempt was kept (chosen), and the kept image's score.
    Feeds the settings page's 'succeeded on the Nth try' breakdown."""
    with conn() as c:
        rows = c.execute(
            "SELECT g.idx AS idx, g.chosen AS chosen, g.final_score AS score, "
            "  (SELECT COUNT(*) FROM scene_attempts a "
            "     WHERE a.book_id=g.book_id AND a.idx=g.idx AND a.gen_id=g.gen_id) AS n "
            "FROM scene_gens g "
            "JOIN (SELECT idx, MAX(gen_id) AS mg FROM scene_gens "
            "        WHERE book_id=? GROUP BY idx) m ON m.idx=g.idx AND m.mg=g.gen_id "
            "WHERE g.book_id=? ORDER BY g.idx", (book_id, book_id)).fetchall()
    return [{"idx": r["idx"], "chosen": r["chosen"], "score": r["score"], "n": r["n"]}
            for r in rows]


def scene_history(book_id, idx) -> list[dict]:
    """Full history for one page: a list of generations (newest first), each with
    its attempts (prompt + critique + metadata, no image blobs)."""
    with conn() as c:
        gens = c.execute("SELECT * FROM scene_gens WHERE book_id=? AND idx=? "
                         "ORDER BY gen_id DESC", (book_id, idx)).fetchall()
        atts = c.execute("SELECT book_id,idx,gen_id,attempt,mode,prompt,critique,"
                         "min_score,avg_score,created_at FROM scene_attempts "
                         "WHERE book_id=? AND idx=? ORDER BY gen_id DESC, attempt",
                         (book_id, idx)).fetchall()
    by_gen = {}
    for a in atts:
        by_gen.setdefault(a["gen_id"], []).append({
            "attempt": a["attempt"], "mode": a["mode"], "prompt": a["prompt"],
            "critique": json.loads(a["critique"]) if a["critique"] else None,
            "min": a["min_score"], "avg": a["avg_score"], "created_at": a["created_at"],
        })
    out = []
    for g in gens:
        out.append({
            "gen_id": g["gen_id"], "brief": g["brief"],
            "states": json.loads(g["states"]) if g["states"] else {},
            "chosen": g["chosen"], "final_score": g["final_score"],
            "created_at": g["created_at"], "attempts": by_gen.get(g["gen_id"], []),
        })
    return out


def scene_attempt_image(book_id, idx, gen_id, attempt):
    with conn() as c:
        r = c.execute("SELECT mime,data FROM scene_attempts WHERE book_id=? AND idx=? "
                      "AND gen_id=? AND attempt=?", (book_id, idx, gen_id, attempt)).fetchone()
    return (r["mime"], r["data"]) if r else (None, None)


# ---- debug generation history for roster sheets ----

def delete_sheet(book_id, entity_id, variant_id):
    with conn() as c:
        c.execute("DELETE FROM sheets WHERE book_id=? AND entity_id=? AND variant_id=?",
                  (book_id, entity_id, variant_id))


def next_sheet_gen_id(book_id, entity_id, variant_id) -> int:
    with conn() as c:
        r = c.execute("SELECT COALESCE(MAX(gen_id),0)+1 AS g FROM sheet_gens "
                      "WHERE book_id=? AND entity_id=? AND variant_id=?",
                      (book_id, entity_id, variant_id)).fetchone()
    return r["g"]


def sheet_attempt_add(book_id, entity_id, variant_id, gen_id, attempt, prompt, data,
                      critique, min_score, avg_score, mime="image/webp"):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO sheet_attempts(book_id,entity_id,variant_id,gen_id,"
                  "attempt,prompt,mime,data,critique,min_score,avg_score,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (book_id, entity_id, variant_id, gen_id, attempt, prompt, mime, data,
                   critique, min_score, avg_score, time.time()))


def sheet_gen_add(book_id, entity_id, variant_id, gen_id, descr, chosen, final_score):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO sheet_gens(book_id,entity_id,variant_id,gen_id,"
                  "descr,chosen,final_score,created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (book_id, entity_id, variant_id, gen_id, descr, chosen, final_score, time.time()))


def debug_sheets(book_id) -> list[dict]:
    """Roster sheets that have generation history: entity/variant, #gens, best score."""
    with conn() as c:
        rows = c.execute(
            "SELECT g.entity_id AS eid, g.variant_id AS vid, COUNT(DISTINCT g.gen_id) AS gens, "
            "COUNT(a.attempt) AS attempts, MAX(g.final_score) AS score "
            "FROM sheet_gens g LEFT JOIN sheet_attempts a ON a.book_id=g.book_id "
            "AND a.entity_id=g.entity_id AND a.variant_id=g.variant_id AND a.gen_id=g.gen_id "
            "WHERE g.book_id=? GROUP BY g.entity_id, g.variant_id ORDER BY g.entity_id, g.variant_id",
            (book_id,)).fetchall()
    return [{"entity_id": r["eid"], "variant_id": r["vid"], "gens": r["gens"],
             "attempts": r["attempts"], "score": r["score"]} for r in rows]


def sheet_history(book_id, entity_id, variant_id) -> list[dict]:
    """Full history for one sheet: generations (newest first), each with its attempts."""
    with conn() as c:
        gens = c.execute("SELECT * FROM sheet_gens WHERE book_id=? AND entity_id=? AND "
                         "variant_id=? ORDER BY gen_id DESC", (book_id, entity_id, variant_id)).fetchall()
        atts = c.execute("SELECT gen_id,attempt,prompt,critique,min_score,avg_score,created_at "
                         "FROM sheet_attempts WHERE book_id=? AND entity_id=? AND variant_id=? "
                         "ORDER BY gen_id DESC, attempt", (book_id, entity_id, variant_id)).fetchall()
    by_gen = {}
    for a in atts:
        by_gen.setdefault(a["gen_id"], []).append({
            "attempt": a["attempt"], "prompt": a["prompt"],
            "critique": json.loads(a["critique"]) if a["critique"] else None,
            "min": a["min_score"], "avg": a["avg_score"], "created_at": a["created_at"],
        })
    return [{"gen_id": g["gen_id"], "descr": g["descr"], "chosen": g["chosen"],
             "final_score": g["final_score"], "created_at": g["created_at"],
             "attempts": by_gen.get(g["gen_id"], [])} for g in gens]


def sheet_attempt_image(book_id, entity_id, variant_id, gen_id, attempt):
    with conn() as c:
        r = c.execute("SELECT mime,data FROM sheet_attempts WHERE book_id=? AND entity_id=? "
                      "AND variant_id=? AND gen_id=? AND attempt=?",
                      (book_id, entity_id, variant_id, gen_id, attempt)).fetchone()
    return (r["mime"], r["data"]) if r else (None, None)


def _critique_issues(blob) -> list:
    if not blob:
        return []
    try:
        return json.loads(blob).get("issues", []) or []
    except (ValueError, TypeError):
        return []


def flagged_scenes(book_id, threshold: float = 4.0) -> list[dict]:
    """Pages whose best kept score stayed BELOW the critic's pass threshold -- i.e.
    no attempt ever passed. Includes the latest run's critic issues when recorded."""
    with conn() as c:
        rows = c.execute(
            "SELECT s.idx AS idx, s.score AS score, p.title AS title FROM scenes s "
            "LEFT JOIN pages p ON p.book_id=s.book_id AND p.idx=s.idx "
            "WHERE s.book_id=? AND s.score IS NOT NULL AND s.score < ? "
            "ORDER BY s.score, s.idx", (book_id, threshold)).fetchall()
        out = []
        for r in rows:
            g = c.execute("SELECT gen_id,chosen FROM scene_gens WHERE book_id=? AND idx=? "
                          "ORDER BY gen_id DESC LIMIT 1", (book_id, r["idx"])).fetchone()
            issues = []
            if g:
                a = c.execute("SELECT critique FROM scene_attempts WHERE book_id=? AND idx=? "
                              "AND gen_id=? AND attempt=?", (book_id, r["idx"], g["gen_id"],
                                                            g["chosen"])).fetchone()
                issues = _critique_issues(a["critique"] if a else None)
            out.append({"idx": r["idx"], "title": r["title"] or "", "score": r["score"],
                        "issues": issues})
    return out


def flagged_sheets(book_id, threshold: float = 4.0) -> list[dict]:
    """Roster sheets whose latest generation's best score stayed below the pass
    threshold (only sheets with recorded history -- drawn since debug logging)."""
    with conn() as c:
        rows = c.execute(
            "SELECT g.entity_id AS eid, g.variant_id AS vid, g.final_score AS score, "
            "g.gen_id AS gen, g.chosen AS chosen FROM sheet_gens g WHERE g.book_id=? "
            "AND g.gen_id=(SELECT MAX(gen_id) FROM sheet_gens WHERE book_id=g.book_id "
            "AND entity_id=g.entity_id AND variant_id=g.variant_id) "
            "AND g.final_score IS NOT NULL AND g.final_score < ? "
            "ORDER BY g.final_score", (book_id, threshold)).fetchall()
        out = []
        for r in rows:
            a = c.execute("SELECT critique FROM sheet_attempts WHERE book_id=? AND entity_id=? "
                          "AND variant_id=? AND gen_id=? AND attempt=?",
                          (book_id, r["eid"], r["vid"], r["gen"], r["chosen"])).fetchone()
            out.append({"entity_id": r["eid"], "variant_id": r["vid"], "score": r["score"],
                        "issues": _critique_issues(a["critique"] if a else None)})
    return out


def clear_art(book_id) -> dict:
    """Drop a book's roster sheets, scene images and cover so they redraw (lazily)
    with the current prompts/style. Bumps seg_ver to bust cached scene image URLs.
    Keeps registry + pages (text) intact. The cover goes too: it is drawn FROM the
    sheets, so keeping it would leave a cover in the old style/likeness."""
    with conn() as c:
        sheets = c.execute("DELETE FROM sheets WHERE book_id=?", (book_id,)).rowcount
        scenes = c.execute("DELETE FROM scenes WHERE book_id=?", (book_id,)).rowcount
        cover = c.execute("DELETE FROM covers WHERE book_id=?", (book_id,)).rowcount
        c.execute("UPDATE books SET seg_ver = seg_ver + 1 WHERE id=?", (book_id,))
    return {"sheets": sheets, "scenes": scenes, "cover": cover}


def reset_generating():
    """Drop scene rows stuck in 'generating' (a generation killed by a restart
    never committed an image). Removing them makes those pages eligible for
    prefetch/regeneration again instead of being skipped forever."""
    with conn() as c:
        n = c.execute("DELETE FROM scenes WHERE status='generating'").rowcount
    return n


def scene_progress(book_id) -> dict:
    """How many scenes are done / generating, for the hub's progress display."""
    with conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM scenes WHERE book_id=? "
                         "GROUP BY status", (book_id,)).fetchall()
        return {r["status"]: r["n"] for r in rows}


# ---------------- style samples (gallery thumbnails) ----------------

def get_style_sample(style_key) -> bytes | None:
    with conn() as c:
        r = c.execute("SELECT data FROM style_samples WHERE style_key=?",
                      (style_key,)).fetchone()
        return r["data"] if r else None


def save_style_sample(style_key, data, mime="image/webp"):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO style_samples(style_key,mime,data) "
                  "VALUES (?,?,?)", (style_key, mime, data))


def styles_with_samples() -> set:
    with conn() as c:
        return {r["style_key"] for r in c.execute("SELECT style_key FROM style_samples")}


def get_style_medium_ref(style_key: str) -> bytes | None:
    with conn() as c:
        r = c.execute("SELECT data FROM style_medium_refs WHERE style_key=?",
                      (style_key,)).fetchone()
        return r["data"] if r else None


def save_style_medium_ref(style_key: str, data: bytes, mime: str = "image/webp"):
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO style_medium_refs(style_key,mime,data,updated_at) "
            "VALUES (?,?,?,?)",
            (style_key, mime, data, time.time()),
        )


def styles_with_medium_refs() -> set[str]:
    with conn() as c:
        return {r["style_key"] for r in c.execute("SELECT style_key FROM style_medium_refs")}


def update_page_brief(book_id: int, idx: int, brief: str):
    """Convenience helper to update a single page's illustration brief."""
    update_page_plan(book_id, idx, brief=brief)


def agent_session_get(book_id: int, scope: str) -> dict | None:
    with conn() as c:
        r = c.execute(
            "SELECT book_id, scope, session_id, state_json, updated_at "
            "FROM agent_sessions WHERE book_id=? AND scope=?",
            (book_id, scope),
        ).fetchone()
    if not r:
        return None
    out = dict(r)
    out["state"] = json.loads(out.pop("state_json") or "{}")
    return out


def agent_session_upsert(book_id: int, scope: str, session_id: str,
                         state: dict | None = None):
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO agent_sessions(book_id,scope,session_id,state_json,updated_at) "
            "VALUES (?,?,?,?,?)",
            (book_id, scope, session_id, json.dumps(state or {}), time.time()),
        )


# ---------------- covers ----------------

def get_cover(book_id) -> bytes | None:
    with conn() as c:
        r = c.execute("SELECT data FROM covers WHERE book_id=?", (book_id,)).fetchone()
        return r["data"] if r else None


def cover_meta(book_id) -> dict | None:
    """The cover's prompt + referenced cast (no blob), for the settings/debug view."""
    with conn() as c:
        r = c.execute("SELECT prompt, cast_json, created_at, LENGTH(data) AS bytes "
                      "FROM covers WHERE book_id=?", (book_id,)).fetchone()
        return dict(r) if r else None


def save_cover(book_id, data, prompt="", cast=None, mime="image/webp"):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO covers(book_id,mime,data,prompt,cast_json,created_at) "
                  "VALUES (?,?,?,?,?,?)",
                  (book_id, mime, data, prompt, json.dumps(cast or []), time.time()))


def delete_cover(book_id) -> int:
    with conn() as c:
        return c.execute("DELETE FROM covers WHERE book_id=?", (book_id,)).rowcount


def books_with_covers() -> set:
    with conn() as c:
        return {r["book_id"] for r in c.execute("SELECT book_id FROM covers")}


# ---------------- batch bake ----------------

def set_illustration_mode(book_id, mode):
    with conn() as c:
        c.execute("UPDATE books SET illustration_mode=? WHERE id=?", (mode, book_id))


def bake_upsert(book_id, status, round=None, total_pages=None, done_pages=None, detail=None):
    """Create/update a book's bake row. Only the fields passed (non-None) are changed."""
    now = time.time()
    with conn() as c:
        c.execute("INSERT INTO batch_bake(book_id,status,round,total_pages,done_pages,"
                  "detail,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?) "
                  "ON CONFLICT(book_id) DO UPDATE SET status=excluded.status, "
                  "round=COALESCE(?,batch_bake.round), "
                  "total_pages=COALESCE(?,batch_bake.total_pages), "
                  "done_pages=COALESCE(?,batch_bake.done_pages), "
                  "detail=COALESCE(?,batch_bake.detail), updated_at=excluded.updated_at",
                  (book_id, status, round or 0, total_pages or 0, done_pages or 0, detail,
                   now, now, round, total_pages, done_pages, detail))


def bake_get(book_id) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM batch_bake WHERE book_id=?", (book_id,)).fetchone()
    if not r:
        return None
    out = dict(r)
    out["progress"] = json.loads(out.get("progress") or "{}")
    return out


def bake_progress(book_id, **fields) -> dict:
    """Merge `fields` into the bake's live progress JSON (the phase/step/timing the
    bake worker reports for the UI; see webapp/bake_progress). A value of None
    removes the key. Returns the merged dict. One read-modify-write per call inside
    a single transaction, so the bake's threads (roster, scoring pool) can each
    report their own keys without clobbering the others'."""
    with conn() as c:
        r = c.execute("SELECT progress FROM batch_bake WHERE book_id=?", (book_id,)).fetchone()
        cur = json.loads((r["progress"] if r else None) or "{}")
        for k, v in fields.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = v
        c.execute("UPDATE batch_bake SET progress=?, updated_at=? WHERE book_id=?",
                  (json.dumps(cur), time.time(), book_id))
    return cur


def bake_progress_reset(book_id):
    with conn() as c:
        c.execute("UPDATE batch_bake SET progress=NULL WHERE book_id=?", (book_id,))


def bjobs_for_round(book_id, round) -> list[dict]:
    """The batch jobs of one round with their request counts (batch_reqs) -- what is
    in flight right now, for the progress display."""
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT j.kind, j.job_name, j.state, j.created_at, j.updated_at, r.n_reqs "
            "FROM batch_jobs j LEFT JOIN batch_reqs r ON r.job_name=j.job_name "
            "WHERE j.book_id=? AND j.round=? ORDER BY j.created_at", (book_id, round))]


def batch_job_durations(book_id=None, limit=20) -> list[float]:
    """Wall-clock seconds of the most recent SUCCEEDED batch jobs (submit -> last
    poll that saw it finished), newest first -- the empirical basis for a bake's
    ETA, since a job's queue time varies far more with time of day than with its
    size. `book_id` limits it to one book's jobs (a bake's own history)."""
    q = ("SELECT updated_at-created_at d FROM batch_jobs WHERE state='JOB_STATE_SUCCEEDED' "
         "AND updated_at>created_at")
    args: tuple = ()
    if book_id is not None:
        q += " AND book_id=?"
        args = (book_id,)
    q += " ORDER BY updated_at DESC LIMIT ?"
    with conn() as c:
        return [r["d"] for r in c.execute(q, (*args, limit))]


def books_baking() -> list[int]:
    """Books whose bake was interrupted (status 'baking') -- relaunched on restart."""
    with conn() as c:
        return [r["book_id"] for r in
                c.execute("SELECT book_id FROM batch_bake WHERE status='baking'")]


def bps_init(book_id, idxs: list[int]):
    """Seed per-page bake state for every page (idempotent: keeps existing rows so a
    resume doesn't wipe progress)."""
    now = time.time()
    with conn() as c:
        for idx in idxs:
            c.execute("INSERT OR IGNORE INTO batch_page_state(book_id,idx,status,round,"
                      "attempt,done,updated_at) VALUES (?,?,'pending',0,0,0,?)",
                      (book_id, idx, now))


def bps_skip_illustrated(book_id) -> int:
    """Mark bake pages that already have a stored illustration as done, so the bake
    only draws pages that don't have an image yet (a page drawn lazily as you read, or
    by a prior bake, is left untouched -- never redrawn). They still count toward
    done_pages. Pages the current bake just finished are already done=1, so the
    done=0 guard leaves them alone. Returns how many pages were skipped."""
    # carry_json IS NULL: a page STAGED for a revise (bake_stage_redraws) keeps its
    # current picture on show until the edit lands, so it has a scene AND must be drawn.
    with conn() as c:
        return c.execute(
            "UPDATE batch_page_state SET status='done', done=1, updated_at=? "
            "WHERE book_id=? AND done=0 AND carry_json IS NULL AND idx IN "
            "(SELECT idx FROM scenes WHERE book_id=? AND status='done' AND length(data)>0)",
            (time.time(), book_id, book_id)).rowcount


def bps_get(book_id, idx) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM batch_page_state WHERE book_id=? AND idx=?",
                      (book_id, idx)).fetchone()
        return dict(r) if r else None


def bps_all(book_id) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM batch_page_state WHERE book_id=? ORDER BY idx", (book_id,))]


def bps_actionable(book_id) -> list[int]:
    """Page indices still needing work (not done and not permanently failed)."""
    with conn() as c:
        return [r["idx"] for r in c.execute(
            "SELECT idx FROM batch_page_state WHERE book_id=? AND done=0 AND status!='failed' "
            "ORDER BY idx", (book_id,))]


def bps_counts(book_id) -> dict:
    with conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM batch_page_state WHERE book_id=? "
                         "GROUP BY status", (book_id,)).fetchall()
        done = c.execute("SELECT COUNT(*) n FROM batch_page_state WHERE book_id=? AND done=1",
                         (book_id,)).fetchone()["n"]
    out = {r["status"]: r["n"] for r in rows}
    out["done"] = done
    return out


def bps_save(book_id, idx, **f):
    """Update per-page bake state. Accepts any of: status, round, attempt, gen_id,
    done, best_score, best_attempt, best_blob, draft_blob, carry_json."""
    cols = ("status", "round", "attempt", "gen_id", "done", "best_score",
            "best_attempt", "best_blob", "draft_blob", "carry_json")
    sets, vals = [], []
    for k in cols:
        if k in f:
            sets.append(f"{k}=?")
            vals.append(f[k])
    if not sets:
        return
    sets.append("updated_at=?")
    vals.append(time.time())
    vals += [book_id, idx]
    with conn() as c:
        c.execute(f"UPDATE batch_page_state SET {', '.join(sets)} WHERE book_id=? AND idx=?", vals)


def bjob_upsert(book_id, round, kind, job_name, state):
    now = time.time()
    with conn() as c:
        c.execute("INSERT INTO batch_jobs(book_id,round,kind,job_name,state,created_at,"
                  "updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(book_id,round,kind) "
                  "DO UPDATE SET job_name=excluded.job_name, state=excluded.state, "
                  "updated_at=excluded.updated_at",
                  (book_id, round, kind, job_name, state, now, now))


def bjob_get(book_id, round, kind) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM batch_jobs WHERE book_id=? AND round=? AND kind=?",
                      (book_id, round, kind)).fetchone()
        return dict(r) if r else None


def bjob_set_state(book_id, round, kind, state):
    with conn() as c:
        c.execute("UPDATE batch_jobs SET state=?, updated_at=? WHERE book_id=? AND round=? "
                  "AND kind=?", (state, time.time(), book_id, round, kind))


def batch_req_add(book_id, job_name, n_reqs):
    """Record a submitted Batch API job + how many image requests it carries, for the
    outstanding-requests indicator. Idempotent per job (a resume that reattaches the
    same job just re-asserts the count). Only images are ever batched, so `kind` is
    always 'image' (the column predates that)."""
    with conn() as c:
        c.execute("INSERT INTO batch_reqs(job_name,book_id,kind,n_reqs,created_at) "
                  "VALUES (?,?,'image',?,?) ON CONFLICT(job_name) DO UPDATE SET "
                  "n_reqs=excluded.n_reqs",
                  (job_name, book_id, n_reqs, time.time()))


def outstanding_batch(book_id, active_names) -> dict:
    """How many Batch API image requests are still in flight for this book: sum n_reqs
    over recorded jobs whose name is in `active_names` (the live non-terminal set from
    the Batch API). Empty active set -> all zero."""
    out = {"total": 0, "jobs": 0}
    names = list(active_names or [])
    if not names:
        return out
    qs = ",".join("?" * len(names))
    with conn() as c:
        r = c.execute(
            f"SELECT COUNT(*) jobs, COALESCE(SUM(n_reqs),0) n FROM batch_reqs "
            f"WHERE book_id=? AND job_name IN ({qs})", (book_id, *names)).fetchone()
    out["total"], out["jobs"] = r["n"], r["jobs"]
    return out


def bake_clear(book_id):
    """Drop all bake bookkeeping for a book (e.g. before a fresh re-bake)."""
    with conn() as c:
        c.execute("DELETE FROM batch_page_state WHERE book_id=?", (book_id,))
        c.execute("DELETE FROM batch_jobs WHERE book_id=?", (book_id,))
        c.execute("DELETE FROM batch_bake WHERE book_id=?", (book_id,))
        c.execute("DELETE FROM batch_reqs WHERE book_id=?", (book_id,))


def bake_retry_failed(book_id) -> int:
    """Reopen every page that ended 'failed' so a relaunched bake regenerates ONLY
    those pages -- the pages that finished stay done and are never redrawn. Their
    per-page state is reset to a clean pending slate, and the batch_jobs bookkeeping
    is dropped so the retry submits FRESH jobs instead of reattaching the old ones
    (which produced the failure). Returns how many pages were reopened."""
    with conn() as c:
        n = c.execute(
            "UPDATE batch_page_state SET status='pending', done=0, round=0, attempt=0, "
            "gen_id=NULL, best_blob=NULL, best_score=NULL, best_attempt=NULL, "
            "draft_blob=NULL, carry_json=NULL, updated_at=? "
            "WHERE book_id=? AND status='failed'", (time.time(), book_id)).rowcount
        c.execute("DELETE FROM batch_jobs WHERE book_id=?", (book_id,))
    return n


def bake_reopen_pages(book_id, idxs: list[int]) -> int:
    """Reopen specific pages for a relaunched bake -- e.g. every page drawn against a
    reference sheet the user has since fixed -- so the bake redraws ONLY those. Their
    stored scene is dropped (so the bake's skip-already-illustrated pass doesn't
    re-skip them, and the reader shows a placeholder until the new picture lands) and
    their per-page state reset to a clean slate; every other page stays done. The
    batch_jobs bookkeeping is dropped so the relaunch submits fresh jobs rather than
    reattaching a finished round's. Returns how many pages were reopened."""
    if not idxs:
        return 0
    now = time.time()
    with conn() as c:
        for idx in idxs:
            c.execute("INSERT OR IGNORE INTO batch_page_state(book_id,idx,status,round,"
                      "attempt,done,updated_at) VALUES (?,?,'pending',0,0,0,?)",
                      (book_id, idx, now))
        qs = ",".join("?" * len(idxs))
        n = c.execute(
            f"UPDATE batch_page_state SET status='pending', done=0, round=0, attempt=0, "
            f"gen_id=NULL, best_blob=NULL, best_score=NULL, best_attempt=NULL, "
            f"draft_blob=NULL, carry_json=NULL, updated_at=? "
            f"WHERE book_id=? AND idx IN ({qs})", (now, book_id, *idxs)).rowcount
        c.execute(f"DELETE FROM scenes WHERE book_id=? AND idx IN ({qs})", (book_id, *idxs))
        c.execute("DELETE FROM batch_jobs WHERE book_id=?", (book_id,))
    return n


def bake_stage_redraws(book_id, redraws: list) -> int:
    """Queue a redraw plan (continuity.apply_review's "redraws": [{idx, mode, seed?}])
    for the BATCH bake instead of drawing it page by page at interactive price. A
    "regenerate" page is reopened like bake_reopen_pages (scene dropped, clean slate).
    A "revise" page keeps its current picture on show and is reopened in the bake's
    revise mode: the picture becomes the round's draft (draft_blob) and the critic's
    instruction / reference names / defect ride in carry_json -- the same fields
    PageRun.restore reads, so build_round_request produces the identical img2img edit
    the interactive seeded path would. Returns how many pages were staged."""
    if not redraws:
        return 0
    now = time.time()
    n = 0
    with conn() as c:
        for r in redraws:
            idx = r["idx"]
            c.execute("INSERT OR IGNORE INTO batch_page_state(book_id,idx,status,round,"
                      "attempt,done,updated_at) VALUES (?,?,'pending',0,0,0,?)",
                      (book_id, idx, now))
            draft = carry = None
            if r.get("mode") == "revise":
                seed = r.get("seed") or {}
                cur = c.execute("SELECT data FROM scenes WHERE book_id=? AND idx=? AND "
                                "status='done'", (book_id, idx)).fetchone()
                draft = cur["data"] if cur and cur["data"] else None
                if draft is not None and (seed.get("instruction") or "").strip():
                    carry = json.dumps({
                        "mode": "revise", "edit_instr": seed["instruction"].strip(),
                        "ref_chars": [x for x in seed.get("ref_chars", []) if isinstance(x, str)],
                        "pending_defect": (seed.get("defect") or "").strip()
                                          or seed["instruction"].strip(),
                        "escalate": False, "safe_prompt": "", "safety_tries": 0,
                        "seed_source": seed.get("source", "continuity review")})
                else:
                    draft = None              # nothing to edit -> draw it fresh instead
            if carry is None:
                c.execute("DELETE FROM scenes WHERE book_id=? AND idx=?", (book_id, idx))
            c.execute("UPDATE batch_page_state SET status=?, done=0, round=0, attempt=0, "
                      "gen_id=NULL, best_blob=NULL, best_score=NULL, best_attempt=NULL, "
                      "draft_blob=?, carry_json=?, updated_at=? WHERE book_id=? AND idx=?",
                      ("revising" if carry else "pending", draft, carry, now, book_id, idx))
            n += 1
        c.execute("DELETE FROM batch_jobs WHERE book_id=?", (book_id,))
    return n


# ---------------- epub build jobs ----------------

# Finished .epub files live on disk next to the DB (they're large + regenerable).
EPUB_DIR = DB.parent / "epubs"


def epub_path(book_id) -> Path:
    return EPUB_DIR / f"book{book_id}.epub"


def epub_upsert(book_id, status, detail=None, size=None):
    """Create/update a book's EPUB-build row. Only non-None fields change."""
    now = time.time()
    with conn() as c:
        c.execute("INSERT INTO epub_jobs(book_id,status,detail,size,updated_at) "
                  "VALUES (?,?,?,?,?) ON CONFLICT(book_id) DO UPDATE SET "
                  "status=excluded.status, "
                  "detail=COALESCE(?,epub_jobs.detail), "
                  "size=COALESCE(?,epub_jobs.size), updated_at=excluded.updated_at",
                  (book_id, status, detail, size, now, detail, size))


def epub_get(book_id) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM epub_jobs WHERE book_id=?", (book_id,)).fetchone()
        return dict(r) if r else None


def epubs_pending() -> list[int]:
    """Books whose EPUB build was interrupted (still baking/building) -- relaunched
    on restart."""
    with conn() as c:
        return [r["book_id"] for r in c.execute(
            "SELECT book_id FROM epub_jobs WHERE status IN ('baking','building')")]


# ---------------- progress ----------------

def database_stats() -> dict:
    """Small operational view for the API/UI without exposing database contents."""
    files = [DB, DB.with_name(DB.name + "-wal"), DB.with_name(DB.name + "-shm")]
    return {"path": str(DB), "bytes": sum(p.stat().st_size for p in files if p.exists())}


def set_progress(book_id, position):
    with conn() as c:
        c.execute("INSERT INTO progress(book_id,position,updated_at) VALUES (?,?,?) "
                  "ON CONFLICT(book_id) DO UPDATE SET position=excluded.position, "
                  "updated_at=excluded.updated_at",
                  (book_id, position, time.time()))


def get_progress(book_id) -> int:
    with conn() as c:
        r = c.execute("SELECT position FROM progress WHERE book_id=?",
                      (book_id,)).fetchone()
        return r["position"] if r else 0


def get_progress_at(book_id) -> float:
    """When the server-side position was last written (epoch seconds), or 0.
    Lets a reader decide whether the server copy is newer than its local one and
    resume from wherever the book was most recently read, on any device."""
    with conn() as c:
        r = c.execute("SELECT updated_at FROM progress WHERE book_id=?",
                      (book_id,)).fetchone()
        return (r["updated_at"] or 0.0) if r else 0.0


# ---------------- reading history ----------------

# A gap longer than this between reports starts a new reading session.
SESSION_GAP = 30 * 60


def log_reading(book_id, position):
    """Record a reading report into the history log, coalescing it into the most
    recent session for this book if that session is still recent (< SESSION_GAP).

    The first report of a session only opens it -- it says where the sitting began,
    not that anyone read anything. Until the position actually moves the session
    stays provisional and reading_history() leaves it out; see there."""
    now = time.time()
    with conn() as c:
        r = c.execute("SELECT id, updated_at, end_pos FROM reading_log "
                      "WHERE book_id=? ORDER BY updated_at DESC LIMIT 1",
                      (book_id,)).fetchone()
        if r and now - r["updated_at"] <= SESSION_GAP:
            # same session: advance its end position and last-seen time
            if position == r["end_pos"]:
                c.execute("UPDATE reading_log SET updated_at=? WHERE id=?",
                          (now, r["id"]))
            else:
                # max_pos only ever climbs, so paging back to re-read a passage
                # doesn't erase how far the session actually got
                c.execute("UPDATE reading_log SET end_pos=?, updated_at=?, "
                          "max_pos=MAX(COALESCE(max_pos, start_pos), ?), "
                          "events=events+1 WHERE id=?",
                          (position, now, position, r["id"]))
        else:
            c.execute("INSERT INTO reading_log(book_id,started_at,updated_at,"
                      "start_pos,end_pos,max_pos,events) VALUES (?,?,?,?,?,?,1)",
                      (book_id, now, now, position, position, position))


def reading_history(limit=200, start=None, end=None) -> list[dict]:
    """Recent reading sessions across all books, newest first, with book title +
    page count for display. Sessions whose book was deleted are dropped (JOIN).

    Only sessions that turned a page are reported. Opening a book still writes a
    row -- it is the anchor a later turn gets timed from, so the sitting starts
    when the reader sat down rather than at their second page -- but on its own
    it is someone glancing at the library, not reading. events counts position
    changes, so `events > 1` is exactly "the page moved at least once"; a
    provisional row appears in the history the moment it does.

    start/end are optional epoch-second bounds. A session is a stretch of time,
    not an instant, so the window selects sessions that *overlap* it: one that
    begins before `start` but runs past it still counts. `end` is exclusive."""
    where, params = ["l.events > 1"], []
    if start is not None:
        where.append("l.updated_at >= ?")
        params.append(start)
    if end is not None:
        where.append("l.started_at < ?")
        params.append(end)
    params.append(limit)
    with conn() as c:
        rows = c.execute(
            "SELECT l.book_id, l.started_at, l.updated_at, l.start_pos, l.end_pos, "
            "COALESCE(l.max_pos, MAX(l.start_pos, l.end_pos)) AS max_pos, "
            "l.events, b.title AS title, b.author AS author, b.num_pages AS num_pages "
            "FROM reading_log l JOIN books b ON b.id=l.book_id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY l.updated_at DESC LIMIT ?", params).fetchall()
        return [dict(r) for r in rows]


# ---------------- vocabulary ----------------

# ---- kids ----

def kids_list() -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT id, name FROM kids ORDER BY id")]


def kid_add(name) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO kids(name, created_at) VALUES (?,?)", (name, time.time()))
        return {"id": cur.lastrowid, "name": name}


def kid_rename(kid_id, name) -> bool:
    with conn() as c:
        return c.execute("UPDATE kids SET name=? WHERE id=?", (name, kid_id)).rowcount == 1


def kid_delete(kid_id) -> bool:
    """Remove a kid and, by cascade, their words and review history. Books that
    defaulted to them go back to asking per word (SET NULL)."""
    with conn() as c:
        return c.execute("DELETE FROM kids WHERE id=?", (kid_id,)).rowcount == 1


def book_set_kid(book_id, kid_id) -> int:
    """Set (or clear, with None) a book's default kid. The book's unassigned
    words go to the new default too -- that's how words saved before the book had
    a kid get sorted -- while words already assigned to someone stay put.
    Returns how many words were assigned."""
    with conn() as c:
        c.execute("UPDATE books SET kid_id=? WHERE id=?", (kid_id, book_id))
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM vocab WHERE book_id=? AND kid_id IS NULL", (book_id,))] \
            if kid_id is not None else []
    for vid in ids:
        vocab_assign(vid, kid_id)
    return len(ids)


# ---- vocabulary ----

_VOCAB_SELECT = ("SELECT v.*, b.title AS title, k.name AS kid_name FROM vocab v "
                 "LEFT JOIN books b ON b.id=v.book_id LEFT JOIN kids k ON k.id=v.kid_id ")


def _vrow(r) -> dict:
    d = dict(r)
    d["forms"] = json.loads(d.get("forms") or "null") or [d["word"]]
    return d


def _add_forms(have, more) -> str:
    """forms JSON: the old list plus any new forms, first-seen order kept."""
    out = list(json.loads(have or "null") or [])
    for f in more:
        if f and f not in out:
            out.append(f)
    return json.dumps(out, ensure_ascii=False)


def _vocab_find(c, kid_id, book_id, word):
    """The row a word would collide with: the kid's own copy, or (unassigned)
    this book's."""
    if kid_id is not None:
        return c.execute("SELECT * FROM vocab WHERE kid_id=? AND word=?", (kid_id, word)).fetchone()
    return c.execute("SELECT * FROM vocab WHERE kid_id IS NULL AND book_id=? AND word=?",
                     (book_id, word)).fetchone()


def _vocab_merge(c, src, dst) -> int:
    """Fold row `src` into `dst` (the same word on the same list): dst keeps its
    own card and first-met sentence, adds src's re-picks and forms, takes over
    src's review history, and inherits src's card if it had never been graded.
    Returns dst's id."""
    keep = dst["id"]
    c.execute("UPDATE vocab SET seen_count=seen_count+?, last_seen_at=MAX(last_seen_at,?), "
              "context=COALESCE(context,?), page=COALESCE(page,?), forms=? WHERE id=?",
              (src["seen_count"] or 1, src["last_seen_at"] or 0, src["context"], src["page"],
               _add_forms(dst["forms"] or json.dumps([dst["word"]]),
                          json.loads(src["forms"] or "null") or [src["word"]]), keep))
    if not dst["srs"] and src["srs"]:
        c.execute("UPDATE vocab SET srs=?, due_at=?, reviewed_at=?, reviews=? WHERE id=?",
                  (src["srs"], src["due_at"], src["reviewed_at"], src["reviews"], keep))
    c.execute("UPDATE vocab_reviews SET vocab_id=? WHERE vocab_id=?", (keep, src["id"]))
    c.execute("DELETE FROM vocab WHERE id=?", (src["id"],))
    return keep


def vocab_add(book_id, word, context=None, page=None, kid_id=None, form=None) -> dict:
    """Add a word to a kid's list (or the book's unassigned pile when kid_id is
    None), or note that it was picked again. `word` is the headword it's learned
    under (webapp/lemma) and `form` how it was printed, if different.

    Returns the row plus `new`: False when the word was already on that list, in
    which case its original sentence and date are kept (that's when it was
    *new*); the re-pick is counted and a new form remembered."""
    now = time.time()
    forms = [form or word]
    with conn() as c:
        r = _vocab_find(c, kid_id, book_id, word)
        new = r is None
        if new:
            try:
                c.execute("INSERT INTO vocab(book_id,kid_id,word,forms,context,page,created_at,"
                          "last_seen_at) VALUES (?,?,?,?,?,?,?,?)",
                          (book_id, kid_id, word, json.dumps(forms, ensure_ascii=False),
                           context, page, now, now))
            except sqlite3.IntegrityError:   # a concurrent save of the same word won
                new = False
        if not new:
            r = _vocab_find(c, kid_id, book_id, word)
            c.execute("UPDATE vocab SET seen_count=seen_count+1, last_seen_at=?, forms=? WHERE id=?",
                      (now, _add_forms(r["forms"] or json.dumps([r["word"]]), forms), r["id"]))
        rid = _vocab_find(c, kid_id, book_id, word)["id"]
        row = c.execute(_VOCAB_SELECT + "WHERE v.id=?", (rid,)).fetchone()
    return {**_vrow(row), "new": new}


def vocab_assign(vocab_id, kid_id) -> dict | None:
    """Move a word to another kid (or back to unassigned with None). If that kid
    already has the word, the two merge into the existing row (see _vocab_merge).
    Returns the surviving row, or None if there is no such word."""
    with conn() as c:
        src = c.execute("SELECT * FROM vocab WHERE id=?", (vocab_id,)).fetchone()
        if not src:
            return None
        dst = _vocab_find(c, kid_id, src["book_id"], src["word"])
        if dst is None:
            c.execute("UPDATE vocab SET kid_id=? WHERE id=?", (kid_id, vocab_id))
            keep = vocab_id
        elif dst["id"] == vocab_id:
            keep = vocab_id
        else:
            keep = _vocab_merge(c, src, dst)
        row = c.execute(_VOCAB_SELECT + "WHERE v.id=?", (keep,)).fetchone()
    return {**_vrow(row), "merged": keep != vocab_id}


def vocab_without_forms() -> list[dict]:
    """Words saved before headwords existed (see lemma.backfill)."""
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT id, word, context FROM vocab WHERE forms IS NULL")]


def vocab_set_headword(vocab_id, word) -> int | None:
    """Re-file a word under headword `word`, keeping its current word as a form;
    merges into the list's existing row for that headword if there is one.
    Returns the surviving id."""
    with conn() as c:
        src = c.execute("SELECT * FROM vocab WHERE id=?", (vocab_id,)).fetchone()
        if not src:
            return None
        forms = _add_forms(src["forms"], [src["word"]])
        dst = _vocab_find(c, src["kid_id"], src["book_id"], word)
        if dst is None or dst["id"] == vocab_id:
            c.execute("UPDATE vocab SET word=?, forms=? WHERE id=?", (word, forms, vocab_id))
            return vocab_id
        c.execute("UPDATE vocab SET forms=? WHERE id=?", (forms, vocab_id))
        src = c.execute("SELECT * FROM vocab WHERE id=?", (vocab_id,)).fetchone()
        return _vocab_merge(c, src, dst)


def vocab_list(book_id=None, since=None) -> list[dict]:
    """Vocabulary words newest first, with their book's title and kid's name.
    `since` (epoch seconds) keeps only words first added at or after it -- the
    "today's new words" view passes the reader's local midnight."""
    where, params = [], []
    if book_id is not None:
        where.append("v.book_id=?")
        params.append(book_id)
    if since is not None:
        where.append("v.created_at>=?")
        params.append(since)
    sql = (_VOCAB_SELECT + (f"WHERE {' AND '.join(where)} " if where else "")
           + "ORDER BY v.created_at DESC")
    with conn() as c:
        return [_vrow(r) for r in c.execute(sql, params)]


def vocab_words_for_reader(book_id) -> list[str]:
    """The words to highlight while reading a book: when the book has a default
    kid, all of that kid's words across every book (plus any unassigned words on
    this book, never another kid's); when it is a shared book (no default kid),
    every saved word across all kids. Headwords and every printed form."""
    out = set()
    with conn() as c:
        b = c.execute("SELECT kid_id FROM books WHERE id=?", (book_id,)).fetchone()
        kid_id = b["kid_id"] if b else None
        if kid_id is not None:
            rows = c.execute("SELECT word, forms FROM vocab WHERE kid_id=? OR (book_id=? AND kid_id IS NULL)",
                             (kid_id, book_id))
        else:
            rows = c.execute("SELECT word, forms FROM vocab")
        for r in rows:
            out.add(r["word"])
            out.update(json.loads(r["forms"] or "null") or [])
    return sorted(out)


def vocab_get(vocab_id) -> dict | None:
    with conn() as c:
        r = c.execute(_VOCAB_SELECT + "WHERE v.id=?", (vocab_id,)).fetchone()
    return _vrow(r) if r else None


def vocab_record_review(vocab_id, book_id, srs_json, due_at, rating, log_json, now):
    """Store a graded review: the new card state on the word, plus a history row."""
    with conn() as c:
        c.execute("UPDATE vocab SET srs=?, due_at=?, reviewed_at=?, reviews=reviews+1 "
                  "WHERE id=?", (srs_json, due_at, now, vocab_id))
        c.execute("INSERT INTO vocab_reviews(vocab_id,book_id,rating,reviewed_at,log) "
                  "VALUES (?,?,?,?,?)", (vocab_id, book_id, rating, now, log_json))


def definition_get(key) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT json FROM definitions WHERE key=?", (key,)).fetchone()
    return json.loads(r["json"]) if r else None


def definition_put(key, record: dict):
    with conn() as c:
        c.execute("INSERT INTO definitions(key,json,created_at) VALUES (?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET json=excluded.json, created_at=excluded.created_at",
                  (key, json.dumps(record, ensure_ascii=False), time.time()))


def vocab_delete(vocab_id) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM vocab WHERE id=?", (vocab_id,)).rowcount == 1


# ---------------- continuity reviews ----------------

def review_add(book_id, start_idx, end_idx, review: dict) -> int:
    with conn() as c:
        cur = c.execute("INSERT INTO continuity_reviews(book_id,start_idx,end_idx,json,"
                        "created_at) VALUES (?,?,?,?,?)",
                        (book_id, start_idx, end_idx,
                         json.dumps(review, ensure_ascii=False), time.time()))
        return cur.lastrowid


def review_get(book_id, review_id) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM continuity_reviews WHERE book_id=? AND id=?",
                      (book_id, review_id)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["review"] = json.loads(d.pop("json") or "{}")
    d["applied"] = json.loads(d.pop("applied_json") or "null")
    return d


def reviews_for_book(book_id) -> list[dict]:
    """Every review for a book, newest first, with a light summary (no page bodies)
    for a list view."""
    with conn() as c:
        rows = c.execute("SELECT id,start_idx,end_idx,json,created_at,applied_at FROM "
                         "continuity_reviews WHERE book_id=? ORDER BY start_idx, created_at DESC",
                         (book_id,)).fetchall()
    out = []
    for r in rows:
        rv = json.loads(r["json"] or "{}")
        out.append({"id": r["id"], "start_idx": r["start_idx"], "end_idx": r["end_idx"],
                    "created_at": r["created_at"], "applied_at": r["applied_at"],
                    "kind": rv.get("kind", "picture"), "summary": rv.get("summary", ""),
                    "n_issues": len(rv.get("continuity_issues", [])),
                    "n_edits": sum(1 for e in rv.get("page_edits", [])
                                   if e.get("action") in ("revise", "regenerate")),
                    "n_new_entities": len(rv.get("new_entities", [])),
                    "n_new_variants": len(rv.get("new_variants", []))})
    return out


def review_mark_applied(book_id, review_id, result: dict):
    with conn() as c:
        c.execute("UPDATE continuity_reviews SET applied_at=?, applied_json=? "
                  "WHERE book_id=? AND id=?",
                  (time.time(), json.dumps(result, ensure_ascii=False), book_id, review_id))


def review_delete(book_id, review_id):
    with conn() as c:
        c.execute("DELETE FROM continuity_reviews WHERE book_id=? AND id=?",
                  (book_id, review_id))


# ---------------- cross-backend helpers & dual-backend dispatch ----------------

def backend_name() -> str:
    return "firestore" if os.environ.get("STORY_BACKEND", "sqlite").strip().lower() == "firestore" else "sqlite"


def is_firestore() -> bool:
    return backend_name() == "firestore"


def epub_exists(book_id) -> bool:
    return epub_path(book_id).exists()


def epub_save(book_id, data: bytes):
    EPUB_DIR.mkdir(parents=True, exist_ok=True)
    epub_path(book_id).write_bytes(data)


def epub_read(book_id) -> bytes | None:
    p = epub_path(book_id)
    return p.read_bytes() if p.is_file() else None


def bjobs_for_book(book_id) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM batch_jobs WHERE book_id=?", (book_id,))]


def search_pages_raw(book_id) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT idx, chapter_idx, title, setting, brief, cast_json, read_text "
            "FROM pages WHERE book_id=? ORDER BY idx", (book_id,))]


def scene_attempts_for_book(book_id) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT idx, gen_id, attempt, mode, min_score, critique "
            "FROM scene_attempts WHERE book_id=? ORDER BY idx, gen_id, attempt", (book_id,))]


def rebuild_pages_bundle(book_id) -> list[dict]:
    return get_pages(book_id)


_FIRESTORE_DISPATCH_NAMES = (
    "init", "database_stats",
    "create_book", "set_status", "set_num_pages", "fill_metadata", "get_book", "list_books",
    "job_start", "job_finish", "jobs_for_book", "interrupt_running_jobs",
    "delete_book", "books_in_progress", "clear_segmentation", "get_book_file",
    "save_registry", "get_registry",
    "add_chapter", "get_chapters", "get_chapter_cast",
    "add_page", "update_page_text", "get_pages", "rebuild_pages_bundle", "search_pages_raw",
    "page_casts", "page_briefs", "variant_usage", "update_page_plan", "update_page_brief",
    "get_page", "set_page_cast", "swap_page_variant",
    "save_sheet", "get_sheet", "get_any_sheet", "list_sheets", "has_sheet", "delete_sheet",
    "iter_scene_blobs", "update_scene_blob", "scene_row", "scene_status", "scene_score",
    "scene_data", "delete_scene", "scene_set_status", "scene_store", "scene_trace",
    "next_gen_id", "scene_attempt_add", "scene_gen_add", "debug_pages", "page_attempt_rows",
    "scene_history", "scene_attempt_image", "scene_attempts_for_book",
    "next_sheet_gen_id", "sheet_attempt_add", "sheet_gen_add", "debug_sheets",
    "sheet_history", "sheet_attempt_image", "flagged_scenes", "flagged_sheets",
    "clear_art", "reset_generating", "scene_progress",
    "get_style_sample", "save_style_sample", "styles_with_samples",
    "get_style_medium_ref", "save_style_medium_ref", "styles_with_medium_refs",
    "agent_session_get", "agent_session_upsert",
    "get_cover", "cover_meta", "save_cover", "delete_cover", "books_with_covers",
    "set_illustration_mode", "bake_upsert", "bake_get", "bake_progress", "bake_progress_reset",
    "bjobs_for_book", "bjobs_for_round", "batch_job_durations", "books_baking",
    "bps_init", "bps_skip_illustrated", "bps_get", "bps_all", "bps_actionable",
    "bps_counts", "bps_save", "bjob_upsert", "bjob_get", "bjob_set_state",
    "batch_req_add", "outstanding_batch", "bake_clear", "bake_retry_failed",
    "bake_reopen_pages", "bake_stage_redraws",
    "epub_exists", "epub_save", "epub_read", "epub_upsert", "epub_get", "epubs_pending",
    "set_progress", "get_progress", "get_progress_at", "log_reading", "reading_history",
    "kids_list", "kid_add", "kid_rename", "kid_delete", "book_set_kid",
    "vocab_add", "vocab_assign", "vocab_without_forms", "vocab_set_headword",
    "vocab_list", "vocab_words_for_reader", "vocab_get", "vocab_record_review",
    "definition_get", "definition_put", "vocab_delete",
    "review_add", "review_get", "reviews_for_book", "review_mark_applied", "review_delete",
)


def _wrap_dual(name: str, sqlite_fn):
    def _wrapped(*args, **kwargs):
        if is_firestore():
            from . import db_firestore
            return getattr(db_firestore.get_store(), name)(*args, **kwargs)
        return sqlite_fn(*args, **kwargs)

    _wrapped.__name__ = sqlite_fn.__name__
    _wrapped.__doc__ = sqlite_fn.__doc__
    return _wrapped


for _fn_name in _FIRESTORE_DISPATCH_NAMES:
    globals()[_fn_name] = _wrap_dual(_fn_name, globals()[_fn_name])
