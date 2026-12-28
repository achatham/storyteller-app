"""FastAPI backend + reader UI for the storyteller.

  GET  /                          hub (upload / pick a book)
  GET  /read/{id}                 reader SPA
  GET  /api/styles                available art styles
  GET  /api/books                 list books (+ status + progress), most recently read first
  POST /api/books                 upload a book -> kicks off processing subprocess
  GET  /api/books/{id}            book detail (status, chapters, progress)
  GET  /api/books/{id}/cover      the book's cover illustration (404 if not drawn)
  POST /api/books/{id}/cover      draw / redraw the cover
  DELETE /api/books/{id}          remove a book
  GET  /api/books/{id}/pages      page text (no images)
  GET  /api/books/{id}/pages/{i}/image   scene image (generated lazily; prefetches ahead)
  GET  /api/books/{id}/pages/{i}/status  scene generation status
  PUT  /api/books/{id}/progress   save reading position (server-side) + log a session
  GET  /api/history               reading history (recent sessions across all books)
  GET  /api/history/export        reading history as JSON for export (?start=&end=)
  GET  /history                   reading-history viewer page
  GET  /api/kids                  the kids vocab words are kept for (POST/PATCH/DELETE /api/kids/{kid})
  PUT  /api/books/{id}/kid        a book's default kid ({kid_id: null} = ask per word)
  GET  /api/books/{id}/vocab      kids + default kid + words to highlight, for the reader
  POST /api/books/{id}/vocab      save a long-pressed word (to the default kid unless kid_id given)
  PATCH /api/vocab/{vid}          give a word to another kid (merges if they already have it)
  GET  /api/vocab                 vocab words, newest first (?since=&book_id=)
  GET  /api/vocab/{vid}/definition  child-friendly definition (LLM on demand, cached)
  POST /api/vocab/{vid}/review    grade a word {rating: again|hard|good|easy} -> FSRS reschedules
  DELETE /api/vocab/{vid}         drop a vocab word
  GET  /vocab                     vocab list page (today's new words / all)

Scene images are generated on demand and prefetched N pages ahead (PREFETCH).
Concurrent generations are capped by a semaphore; duplicate work is coalesced by
a per-(book,page) lock.
"""
import asyncio
import hashlib
import io
import mimetypes
import os
import re
import subprocess
import sys
import time
import zipfile
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from pipeline import costs
from pipeline.config import STYLES

from . import auth, bake_progress, continuity, cover, db, define, flow, jobs, lemma, perf, scene, srs, storage

mimetypes.add_type("application/manifest+json", ".webmanifest")

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"


def _compute_version() -> str:
    """A build id that changes whenever the user-visible front end changes, so the
    installed PWA can tell when a newer version is available. This covers the static
    files AND backend-defined UI surfaces that a static-only hash would miss -- e.g.
    the art-style list, which lives in pipeline/config.py, so adding a style still
    invalidates the cached app."""
    h = hashlib.md5()
    for p in sorted(STATIC.glob("*")):
        if p.is_file():
            h.update(p.read_bytes())
    h.update(repr(sorted(STYLES.items())).encode())
    return h.hexdigest()[:10]


APP_VERSION = _compute_version()
WORK = Path(os.environ.get("STORY_WORK", str(ROOT / "output" / "work")))
LOGS = Path(os.environ.get("STORY_LOGS", str(ROOT / "output" / "logs")))
PREFETCH = int(os.environ.get("STORY_PREFETCH", "2"))
GEN_CONCURRENCY = int(os.environ.get("STORY_GEN_CONCURRENCY", "3"))
_DEFAULT_MAX_BOOK_BYTES = (
    31457280
    if (db.is_firestore() or storage.is_gcs())
    else 50 * 1024 * 1024
)
MAX_BOOK_BYTES = int(os.environ.get("STORY_MAX_BOOK_BYTES", str(_DEFAULT_MAX_BOOK_BYTES)))
MAX_UPLOADS_PER_MINUTE = int(os.environ.get("STORY_MAX_UPLOADS_PER_MINUTE", "6"))

if MAX_BOOK_BYTES <= 0 or MAX_UPLOADS_PER_MINUTE <= 0:
    raise RuntimeError("STORY_MAX_BOOK_BYTES and STORY_MAX_UPLOADS_PER_MINUTE must be positive")

_sem = asyncio.Semaphore(GEN_CONCURRENCY)
_locks: dict[tuple[int, int], asyncio.Lock] = {}
_children: dict[tuple[str, int], subprocess.Popen] = {}
_upload_attempts: dict[str, deque[float]] = defaultdict(deque)


def _launch(kind: str, book_id: int, args: list[str], env: dict, log_name: str) -> bool:
    """Launch one durable job at a time per book/kind in this server process.

    The database remains the source of truth across restarts; this guard avoids
    accidental duplicate API clicks creating competing subprocesses meanwhile.
    """
    key = (kind, book_id)
    old = _children.get(key)
    if old and old.poll() is None:
        return False
    log_path = LOGS / log_name
    with open(log_path, "ab") as logf:
        _children[key] = subprocess.Popen(args, cwd=str(ROOT), env=env,
                                          stdout=logf, stderr=logf)
    db.job_start(book_id, kind, _children[key].pid)
    return True


def _cancel_local_jobs(book_id: int, kinds: set[str] | None = None) -> list[str]:
    """Terminate selected local workers (or cancel Cloud Run Job executions) and
    persist a cancellation result.

    Cancellation intentionally preserves uploaded source, registry, generated art,
    and any previously-built EPUB so the user can safely retry later.
    """
    if jobs.is_cloudrun():
        return jobs.get_dispatcher().cancel(book_id, kinds)
    cancelled = []
    for key, proc in list(_children.items()):
        kind, bid = key
        if bid != book_id or (kinds is not None and kind not in kinds):
            continue
        if proc.poll() is None:
            proc.terminate()
            db.job_finish(book_id, kind, "cancelled", "cancelled by user")
            cancelled.append(kind)
        _children.pop(key, None)
    return cancelled


def _cancel_batch_api_jobs(book_id: int):
    """Best-effort cancellation of provider jobs created by a bake/EPUB worker."""
    from pipeline import gem
    rows = db.bjobs_for_book(book_id)
    for row in rows:
        if row.get("job_name") and row.get("state") not in gem.BATCH_TERMINAL:
            try:
                gem._client.batches.cancel(name=row["job_name"])
            except Exception:  # noqa: BLE001 -- remote cancellation is best-effort
                pass


def _check_upload_rate(request: Request):
    client = request.client.host if request.client else "unknown"
    now = time.monotonic()
    attempts = _upload_attempts[client]
    while attempts and attempts[0] <= now - 60:
        attempts.popleft()
    if len(attempts) >= MAX_UPLOADS_PER_MINUTE:
        raise HTTPException(429, "too many uploads; try again in a minute")
    attempts.append(now)


def _valid_upload(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf" and data.startswith(b"%PDF-"):
        return "application/pdf"
    if suffix == ".epub" and data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if "mimetype" in zf.namelist() and zf.read("mimetype") == b"application/epub+zip":
                    return "application/epub+zip"
        except (OSError, zipfile.BadZipFile):
            pass
    raise HTTPException(400, "upload must be a valid PDF or unencrypted EPUB file")


def _resume_interrupted_work():
    db.init()
    for d in (WORK, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    if jobs.is_cloudrun():
        # In Cloud Run, long-running jobs execute independently in Cloud Run Jobs
        # and outlive scale-to-zero API restarts. Only prune stale local renders.
        if db.is_firestore():
            from . import db_firestore
            n = db_firestore.get_store().reset_generating(max_age_s=300.0)
            if n:
                print(f"[server] reset {n} stale scene generation(s)", flush=True)
        return
    n_jobs = db.interrupt_running_jobs()
    if n_jobs:
        print(f"[server] marked {n_jobs} interrupted worker job(s)", flush=True)
    # a generation interrupted by a restart leaves a 'generating' row with no
    # image; clear those so the page can be drawn again (instead of being skipped)
    n = db.reset_generating()
    if n:
        print(f"[server] reset {n} interrupted scene generation(s)", flush=True)
    # resume any import that was interrupted by a restart/crash. start_processing
    # re-runs webapp.process, which reuses the saved registry + roster sheets and
    # only redoes the cheap remaining work.
    for bid in db.books_in_progress():
        db.set_status(bid, "queued", "resuming after restart…")
        start_processing(bid)
        print(f"[server] resumed interrupted processing for book {bid}", flush=True)
    # resume any whole-book batch bake interrupted by a restart. batch_bake reattaches
    # to in-flight Batch API jobs (batch_jobs table) instead of resubmitting.
    for bid in db.books_baking():
        start_bake(bid)
        print(f"[server] resumed interrupted bake for book {bid}", flush=True)
    # resume any EPUB build interrupted mid-way. make_epub reuses the (also-resumed)
    # bake if pages are still missing, else just rebuilds the file.
    for bid in db.epubs_pending():
        start_epub(bid)
        print(f"[server] resumed interrupted EPUB build for book {bid}", flush=True)


def _shutdown_local_jobs():
    """Stop child workers before the server exits and leave durable diagnostics.

    A restarted server's normal resume paths will pick eligible work up again;
    waiting briefly avoids orphaned workers competing with that new process.
    """
    for (kind, book_id), proc in list(_children.items()):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            db.job_finish(book_id, kind, "interrupted", "server shutting down")
        _children.pop((kind, book_id), None)
    _locks.clear()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _resume_interrupted_work()
    if db.is_firestore():
        from . import db_firestore
        perf.set_sink(db_firestore.get_store().write_perf_log)
    # words saved before headwords existed get one now (a model call each, so
    # off the startup path; a no-op once they all have one)
    asyncio.get_running_loop().run_in_executor(None, _safe_backfill)
    try:
        yield
    finally:
        await asyncio.to_thread(_shutdown_local_jobs)


app = FastAPI(title="Storyteller", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.middleware("http")
async def require_auth(request: Request, call_next):
    with perf.span("auth"):
        principal, err = auth.authenticate_request(request)
    if err is not None:
        return err
    request.state.user_email = (principal or {}).get("email")
    request.state.auth_kind = (principal or {}).get("kind")
    return await call_next(request)


def _should_log_perf(path: str) -> bool:
    if path == "/api/perf" or path.startswith("/static/"):
        return False
    return (
        path.startswith("/api/")
        or path == "/"
        or path.startswith("/book/")
        or path.startswith("/read/")
    )


@app.middleware("http")
async def measure_latency(request: Request, call_next):
    path = request.url.path
    if not _should_log_perf(path):
        return await call_next(request)
    timer = perf.RequestTimer(cold_start=perf.claim_cold_start())
    token = perf.bind(timer)
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        total_ms = timer.total_ms()
        perf.reset(token)
        if response is not None:
            response.headers["Server-Timing"] = timer.server_timing_header(total_ms)
        record = {
            "side": "server",
            "method": request.method,
            "path": path,
            "status": response.status_code if response is not None else 500,
            "total_ms": round(total_ms, 1),
            "cold_start": timer.cold_start,
        }
        if timer.spans:
            record["spans"] = timer.rounded_spans()
        if timer.counts:
            multi = {k: v for k, v in timer.counts.items() if v > 1}
            if multi:
                record["counts"] = multi
        if timer.meta:
            record["meta"] = timer.meta
        perf.emit(record)


# Security headers run outermost (FastAPI executes middlewares in reverse order
# of registration) so even 401/403 responses carry hardened headers.
@app.middleware("http")
async def harden_http(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


@app.get("/api/health")
def api_health():
    return {
        "ok": True,
        "backend": db.backend_name(),
        "storage": storage.storage_mode(),
        "auth_mode": auth.auth_mode(),
        "job_runner": jobs.job_runner_mode(),
        "version": APP_VERSION,
    }


@app.post("/api/perf")
def api_perf(body: dict | None = Body(None)):
    """Receive compact client-side latency measurements for app/book open flows."""
    if not isinstance(body, dict):
        return {"ok": True}
    flow = str(body.get("flow") or "")[:40]
    if not flow:
        return {"ok": True}
    record: dict = {
        "side": "client",
        "flow": flow,
    }
    if isinstance(body.get("book_id"), int):
        record["book_id"] = body["book_id"]
    if isinstance(body.get("total_ms"), (int, float)):
        record["total_ms"] = round(float(body["total_ms"]), 1)
    marks = body.get("marks")
    if isinstance(marks, dict):
        record["marks"] = {
            str(k)[:40]: round(float(v), 1)
            for k, v in list(marks.items())[:40]
            if isinstance(v, (int, float))
        }
    spans = body.get("spans")
    if isinstance(spans, dict):
        record["spans"] = {
            str(k)[:40]: round(float(v), 1)
            for k, v in list(spans.items())[:40]
            if isinstance(v, (int, float))
        }
    meta = body.get("meta")
    if isinstance(meta, dict):
        clean_meta = {}
        for k, v in list(meta.items())[:20]:
            ks = str(k)[:40]
            if isinstance(v, (bool, int, float)):
                clean_meta[ks] = round(v, 1) if isinstance(v, float) else v
            elif isinstance(v, str):
                clean_meta[ks] = v[:80]
        if clean_meta:
            record["meta"] = clean_meta
    perf.emit(record)
    return {"ok": True}


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    return {
        "ok": True,
        "email": getattr(request.state, "user_email", None),
        "auth_mode": auth.auth_mode(),
    }


@app.post("/api/auth/session")
async def api_auth_session(request: Request, body: dict | None = Body(None)):
    mode = auth.auth_mode()
    if mode == "none":
        return {"ok": True, "email": None, "auth_mode": "none"}
    token = ""
    if isinstance(body, dict):
        token = str(body.get("idToken") or body.get("id_token") or "").strip()
    if not token:
        token = auth.extract_bearer(request) or ""
    with perf.span("mint_session"):
        email, cookie, err = await asyncio.to_thread(auth.mint_session_from_id_token, token)
    if err is not None:
        return err
    resp = JSONResponse({"ok": True, "email": email, "auth_mode": mode})
    auth.set_session_cookie(resp, cookie or "")
    return resp


@app.delete("/api/auth/session")
def api_auth_session_delete():
    resp = JSONResponse({"ok": True})
    auth.clear_session_cookie(resp)
    return resp


@app.post("/api/auth/logout")
def api_auth_logout():
    resp = JSONResponse({"ok": True})
    auth.clear_session_cookie(resp)
    return resp


def _safe_backfill():
    try:
        lemma.backfill()
    except Exception as e:  # noqa: BLE001
        print(f"  [lemma] backfill failed: {type(e).__name__}: {str(e)[:160]}", flush=True)


@app.get("/sw.js")
def service_worker():
    # served from root so its scope covers the whole app (/read, /book, ...)
    return Response((STATIC / "sw.js").read_text(), media_type="application/javascript")


# ---------------- lazy scene generation ----------------

def _lock_for(book_id, idx) -> asyncio.Lock:
    key = (book_id, idx)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


async def ensure_scene(book_id: int, idx: int) -> bytes:
    """Return page `idx`'s image bytes, generating it once if needed. Concurrent
    callers for the same page share a single generation."""
    data = await asyncio.to_thread(db.scene_data, book_id, idx)
    if data:
        return data
    key = (book_id, idx)
    async with _lock_for(book_id, idx):
        data = await asyncio.to_thread(db.scene_data, book_id, idx)
        if data:
            return data
        await asyncio.to_thread(db.scene_set_status, book_id, idx, "generating")
        try:
            async with _sem:
                return await asyncio.to_thread(scene.generate_scene, book_id, idx)
        except Exception as ex:  # noqa: BLE001
            await asyncio.to_thread(db.scene_set_status, book_id, idx, "failed",
                                    f"{type(ex).__name__}: {str(ex)[:200]}")
            raise
        finally:
            _locks.pop(key, None)


async def _safe_ensure(book_id, idx):
    try:
        await ensure_scene(book_id, idx)
    except Exception:  # noqa: BLE001 -- prefetch is best-effort
        pass


def schedule_prefetch(book_id: int, start: int, n: int, total: int):
    """Fire-and-forget generation of the next `n` not-yet-started pages."""
    for i in range(start, min(start + n, total)):
        if db.scene_status(book_id, i) is None:
            asyncio.create_task(_safe_ensure(book_id, i))


async def _prefetch_async(book_id: int, start: int, n: int, total: int):
    """Run prefetch status checks in a background thread off the image response path."""
    try:
        for i in range(start, min(start + n, total)):
            if await asyncio.to_thread(db.scene_status, book_id, i) is None:
                asyncio.create_task(_safe_ensure(book_id, i))
    except Exception:  # noqa: BLE001 -- prefetch is best-effort
        pass


# ---------------- processing ----------------

def start_processing(book_id: int):
    if jobs.is_cloudrun():
        jobs.get_dispatcher().launch("process", book_id)
        return
    book = db.get_book(book_id)
    f = db.get_book_file(book_id)
    if not book or not f:
        return
    _mime, data = f
    workdir = WORK / str(book_id)
    workdir.mkdir(parents=True, exist_ok=True)
    suffix = Path(book["filename"] or "book.pdf").suffix or ".pdf"
    src = workdir / f"source{suffix}"
    src.write_bytes(data)

    env = dict(os.environ)
    env.update({
        "STORY_PDF": str(src),
        "STORY_BOOK": book["title"] or "",
        "STORY_AUTHOR": book["author"] or "",
        "STORY_LABEL": "",   # don't leak the Ender-era default section label
        "STORY_STYLE": book["style"],
        "STORY_WORDS_PER_PAGE": str(book["words_per_page"]),
        "STORY_BODY": "1,0",
        "STORY_OUT": str(workdir),
        "STORY_REGISTRY": str(workdir / "registry.json"),
        "STORY_ASSETS": str(workdir / "sheets"),
        "STORY_APP_DB": str(db.DB),
        "STORY_RUN": f"book:{book_id}",   # tag all processing usage to this book
    })
    _launch("process", book_id, [sys.executable, "-m", "webapp.process", str(book_id)],
            env, f"book_{book_id}.log")


def start_bake(book_id: int):
    """Launch the whole-book Batch-API bake as a detached subprocess (or Cloud Run
    Job in cloud mode)."""
    if jobs.is_cloudrun():
        jobs.get_dispatcher().launch("bake", book_id)
        return
    env = dict(os.environ)
    env["STORY_APP_DB"] = str(db.DB)
    env["STORY_RUN"] = f"book:{book_id}"
    _launch("bake", book_id, [sys.executable, "-m", "webapp.batch_bake", str(book_id)],
            env, f"bake_{book_id}.log")


def start_epub(book_id: int):
    """Launch the EPUB build as a detached subprocess (or Cloud Run Job in cloud
    mode)."""
    if jobs.is_cloudrun():
        jobs.get_dispatcher().launch("epub", book_id)
        return
    env = dict(os.environ)
    env["STORY_APP_DB"] = str(db.DB)
    env["STORY_RUN"] = f"book:{book_id}"
    _launch("epub", book_id, [sys.executable, "-m", "webapp.make_epub", str(book_id)],
            env, f"epub_{book_id}.log")


# ---------------- pages (UI) ----------------

@app.get("/", response_class=HTMLResponse)
def hub():
    # __BUILD__ so the library can tell it is running an older build than the server
    # and offer the update itself. It is the page you land on, and the one the
    # service worker is most likely to be serving stale.
    return (STATIC / "hub.html").read_text().replace("__BUILD__", APP_VERSION)


@app.get("/history", response_class=HTMLResponse)
def history_page():
    return (STATIC / "history.html").read_text()


@app.get("/vocab", response_class=HTMLResponse)
def vocab_page():
    return (STATIC / "vocab.html").read_text()


@app.get("/read/{book_id}", response_class=HTMLResponse)
def reader(book_id: int):
    html = (STATIC / "reader.html").read_text()
    return html.replace("__BOOK_ID__", str(book_id))


@app.get("/api/version")
def api_version():
    """Current front-end build id; the PWA polls this to offer an update."""
    return {"version": APP_VERSION}


@app.get("/book/{book_id}", response_class=HTMLResponse)
def book_reader(book_id: int):
    html = (STATIC / "book.html").read_text()
    return html.replace("__BOOK_ID__", str(book_id)).replace("__BUILD__", APP_VERSION)


@app.get("/settings/{book_id}", response_class=HTMLResponse)
def book_settings(book_id: int):
    html = (STATIC / "settings.html").read_text()
    return html.replace("__BOOK_ID__", str(book_id))


@app.get("/roster/{book_id}", response_class=HTMLResponse)
def book_roster(book_id: int):
    html = (STATIC / "roster.html").read_text()
    return html.replace("__BOOK_ID__", str(book_id))


@app.get("/debug/{book_id}", response_class=HTMLResponse)
def book_debug(book_id: int, page: int = -1):
    html = (STATIC / "debug.html").read_text()
    return html.replace("__BOOK_ID__", str(book_id)).replace("__PAGE__", str(page))


# ---------------- API ----------------

def _image_response(data: bytes, request: Request) -> Response:
    """Serve regenerable image bytes cache-resiliently: a content ETag plus
    no-cache, so the URL can stay stable while the bytes change. The browser (and
    the network-first service worker) revalidate on every view -- a regenerated
    scene/sheet is picked up immediately, and the unchanged case is a cheap 304.
    Far safer than immutable max-age, which froze old images in place for a year."""
    etag = '"' + hashlib.md5(data).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type="image/webp", headers=headers)

@app.get("/api/styles")
def api_styles():
    with perf.span("styles_with_samples"):
        have = db.styles_with_samples()
    return [{"key": k, "label": k.replace("_", " "), "sample_ready": k in have}
            for k in STYLES]


@app.get("/api/styles/{key}/sample")
async def api_style_sample(key: str, request: Request):
    if key not in STYLES:
        raise HTTPException(404, "unknown style")
    data = await asyncio.to_thread(db.get_style_sample, key)
    if not data:
        try:
            async with _sem:
                data = await asyncio.to_thread(scene.generate_style_sample, key)
        except Exception as ex:  # noqa: BLE001
            raise HTTPException(503, f"sample generation failed: {str(ex)[:160]}")
    if not data:
        raise HTTPException(404, "no sample")
    etag = '"' + hashlib.md5(data).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=31536000"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type="image/webp", headers=headers)


@app.get("/api/books")
def api_books():
    out = []
    use_fs = db.is_firestore()
    if use_fs:
        covered = set()
    else:
        with perf.span("covers"):
            covered = db.books_with_covers()
    with perf.span("list_books"):
        books = db.list_books()
    perf.set_meta("books", len(books))
    for b in books:
        scenes_done = b.get("scenes_done")
        if scenes_done is None:
            with perf.span("scene_progress"):
                scenes_done = db.scene_progress(b["id"]).get("done", 0)
        has_cover = bool(b["has_cover"]) if "has_cover" in b else (b["id"] in covered)
        row = {
            "id": b["id"], "title": b["title"] or b["filename"] or "Untitled",
            "author": b["author"], "style": b["style"], "status": b["status"],
            "detail": b["detail"], "num_pages": b["num_pages"],
            "position": b["position"], "read_at": b["read_at"],
            "scenes_done": scenes_done,
            "has_cover": has_cover,
        }
        if b["status"] == "baking":   # what the bake is doing + a rough time left
            with perf.span("bake_status"):
                st = bake_progress.status(b["id"])
            row["bake"] = {"headline": st.get("headline"), "eta": st.get("eta"),
                           "done_pages": st.get("done_pages"), "total_pages": st.get("total_pages")}
        out.append(row)
    return out


@app.post("/api/books")
async def api_upload(request: Request, file: UploadFile = File(...), title: str = Form(""),
                     author: str = Form(""), style: str = Form("watercolor"),
                     words_per_page: int = Form(200), illustration_mode: str = Form("lazy")):
    if style not in STYLES:
        raise HTTPException(400, f"unknown style {style!r}")
    if words_per_page < 50 or words_per_page > 2_000:
        raise HTTPException(400, "words_per_page must be between 50 and 2000")
    if illustration_mode not in ("lazy", "batch"):
        raise HTTPException(400, f"unknown illustration_mode {illustration_mode!r}")
    _check_upload_rate(request)
    if not file.filename:
        raise HTTPException(400, "file name is required")
    if len(title) > 300 or len(author) > 300:
        raise HTTPException(400, "metadata field is too long")
    chunks, total = [], 0
    while chunk := await file.read(1024 * 1024):
        total += len(chunk)
        if total > MAX_BOOK_BYTES:
            raise HTTPException(413, f"book exceeds the {MAX_BOOK_BYTES // (1024 * 1024)} MiB upload limit")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(400, "empty file")
    mime = _valid_upload(file.filename, data)
    book_id = db.create_book(title.strip(), author.strip(), Path(file.filename).name, style,
                             words_per_page, mime, data)
    if illustration_mode != "lazy":
        db.set_illustration_mode(book_id, illustration_mode)
    await asyncio.to_thread(start_processing, book_id)
    return {"id": book_id}


def _timed_call(timer: perf.RequestTimer | None, name: str, fn, *args):
    if timer is None:
        return fn(*args)
    t0 = time.perf_counter()
    try:
        return fn(*args)
    finally:
        timer.add_span(name, (time.perf_counter() - t0) * 1000.0)


@app.get("/api/books/{book_id}")
def api_book(book_id: int):
    import concurrent.futures

    timer = perf.current()
    perf.set_meta("book_id", book_id)
    with perf.span("get_book"):
        b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")

    def _load_bake():
        bk = db.bake_get(book_id)
        if not bk:
            return None
        done_pages = (
            db.bps_counts(book_id).get("done", 0)
            if bk.get("status") == "baking"
            else int(bk.get("done_pages") or 0)
        )
        return {
            "status": bk["status"],
            "round": bk["round"],
            "total_pages": bk["total_pages"],
            "done_pages": done_pages,
        }

    need_progress = "position" not in b or "position_at" not in b
    need_scenes = b.get("scenes_done") is None
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        f_chapters = ex.submit(_timed_call, timer, "chapters", db.get_chapters, book_id)
        f_jobs = ex.submit(_timed_call, timer, "jobs", db.jobs_for_book, book_id)
        f_bake = ex.submit(_timed_call, timer, "bake", _load_bake)
        f_progress = (
            ex.submit(
                _timed_call, timer, "progress",
                lambda: (db.get_progress(book_id), db.get_progress_at(book_id)),
            )
            if need_progress else None
        )
        f_scenes = (
            ex.submit(
                _timed_call, timer, "scene_progress",
                lambda: db.scene_progress(book_id).get("done", 0),
            )
            if need_scenes else None
        )
        chapters = f_chapters.result()
        book_jobs = f_jobs.result()
        bake_info = f_bake.result()
        if f_progress is not None:
            position, position_at = f_progress.result()
        else:
            position, position_at = b["position"], b["position_at"]
        if f_scenes is not None:
            scenes_done = f_scenes.result()
        else:
            scenes_done = b["scenes_done"]

    perf.set_meta("chapters", len(chapters))
    return {
        "id": b["id"], "title": b["title"] or b["filename"] or "Untitled",
        "author": b["author"], "style": b["style"], "status": b["status"],
        "detail": b["detail"], "num_pages": b["num_pages"],
        "seg_ver": b["seg_ver"] if "seg_ver" in b.keys() else 0,
        "words_per_page": b["words_per_page"],
        "position": position,
        "position_at": position_at,
        "chapters": chapters,
        "scenes_done": scenes_done,
        "illustration_mode": b["illustration_mode"] if "illustration_mode" in b.keys() else "lazy",
        "kid_id": b.get("kid_id"),
        "jobs": book_jobs,
        "bake": bake_info,
    }


@app.delete("/api/books/{book_id}")
def api_delete(book_id: int):
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    _cancel_local_jobs(book_id)
    db.delete_book(book_id)
    return {"ok": True}


@app.post("/api/books/{book_id}/process/cancel")
async def api_process_cancel(book_id: int):
    """Cancel an import/reprocess without deleting its reusable source or work."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    cancelled = await asyncio.to_thread(_cancel_local_jobs, book_id, {"process"})
    if not cancelled:
        raise HTTPException(409, "no processing job is running")
    await asyncio.to_thread(db.set_status, book_id, "cancelled", "processing cancelled — safe to reprocess")
    return {"ok": True, "cancelled": cancelled}


@app.post("/api/books/{book_id}/reprocess")
async def api_reprocess(book_id: int, fresh: bool = False):
    """Re-run processing for an existing book. Default reuses the saved registry
    (re-segments + re-warms) -- fast, for testing segmentation/scene changes.
    ?fresh=1 also rebuilds the registry from scratch (discover -> repair -> expand)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    if fresh:
        await asyncio.to_thread(db.save_registry, book_id, {"entities": []})
    db.set_status(book_id, "queued", "reprocessing…" + (" (fresh)" if fresh else ""))
    await asyncio.to_thread(start_processing, book_id)
    return {"ok": True, "fresh": fresh}


@app.post("/api/books/{book_id}/bake")
async def api_bake(book_id: int, fresh: bool = False, retry_failed: bool = False):
    """Illustrate the whole book via the Batch API (~50% cheaper). Kicks off the
    background bake subprocess, which draws only the pages that don't have an image yet
    -- pages already illustrated (lazily as-read, or by a prior bake) are left untouched.
    Valid once the roster is ready (roster_review) or on a ready book you want to bake.
    ?fresh=1 discards prior bake bookkeeping (a clean re-scan); ?retry_failed=1
    regenerates ONLY the pages that ended failed -- cheap way to mop up stragglers."""
    b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")
    if b["num_pages"] < 1:
        raise HTTPException(409, "book not segmented yet")
    if retry_failed:
        n = await asyncio.to_thread(db.bake_retry_failed, book_id)
        if not n:
            return {"ok": True, "reopened": 0, "detail": "no failed pages to retry"}
    else:
        # A user-initiated start (fresh or not) re-scans from a clean slate: drop any
        # prior bake bookkeeping so prepare() re-seeds and re-detects which pages still
        # need an image. (Skips this only for a retry-failed mop-up, handled above.)
        prev = await asyncio.to_thread(db.bake_get, book_id)
        if prev and prev["status"] != "baking":
            await asyncio.to_thread(db.bake_clear, book_id)
    await _launch_bake(book_id, b)
    return {"ok": True}


async def _launch_bake(book_id: int, b: dict):
    """Mark the book baking and start the bake worker. round=0: a user-initiated
    (re)start runs the round loop from the top. Crash resume (server startup ->
    start_bake) leaves the pointer untouched instead."""
    await asyncio.to_thread(db.set_illustration_mode, book_id, "batch")
    await asyncio.to_thread(db.bake_upsert, book_id, "baking", round=0,
                            total_pages=b["num_pages"])
    await asyncio.to_thread(db.set_status, book_id, "baking", "illustrating the whole book…")
    await asyncio.to_thread(start_bake, book_id)


@app.post("/api/books/{book_id}/bake/cancel")
async def api_bake_cancel(book_id: int):
    """Ask a running bake to stop. The orchestrator checks this flag between steps;
    in-flight Batch API jobs are also cancelled best-effort."""
    if not db.bake_get(book_id):
        raise HTTPException(404, "no bake for this book")
    await asyncio.to_thread(db.bake_upsert, book_id, "cancelled")
    _cancel_local_jobs(book_id)
    # best-effort: cancel any still-open Batch API jobs so we stop paying for them
    await asyncio.to_thread(_cancel_batch_api_jobs, book_id)
    return {"ok": True}


@app.get("/api/books/{book_id}/bake")
def api_bake_status(book_id: int):
    """Bake progress for the settings/hub UI: overall state, per-status page counts,
    and -- while baking -- the live phase/step, the round's batch jobs, a headline
    and a rough time-left range (see webapp/bake_progress)."""
    return bake_progress.status(book_id)


@app.get("/api/books/{book_id}/bake/log")
def api_bake_log(book_id: int, lines: int = 40):
    """The tail of the bake worker's log, for the settings page's details panel."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    lines = max(1, min(lines, 400))
    if storage.is_gcs():
        tail = storage.get_storage().read_log_tail(
            storage.log_key("bake", book_id), lines=lines
        )
        return {"lines": tail}
    path = LOGS / f"bake_{book_id}.log"
    if not path.exists():
        return {"lines": []}
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 64 * 1024))
        tail = f.read().decode("utf-8", "replace").splitlines()
    return {"lines": tail[-lines:]}


def _epub_status(book_id: int) -> dict:
    job = db.epub_get(book_id)
    # A cancelled rebuild deliberately keeps an older completed file downloadable.
    ready = bool(job and job["status"] in ("ready", "cancelled") and db.epub_exists(book_id))
    have = {idx for idx, data in db.iter_scene_blobs(book_id) if data}
    total = db.get_book(book_id)["num_pages"] or 0
    return {
        "status": job["status"] if job else None,
        "detail": job["detail"] if job else None,
        "size": job["size"] if job else None,
        "ready": ready,
        "illustrated": len(have), "total_pages": total,
        "download_url": f"/api/books/{book_id}/epub/file" if ready else None,
    }


@app.get("/api/books/{book_id}/epub")
def api_epub_status(book_id: int):
    """EPUB build progress: job state + how many of the book's pages are illustrated
    (the build must illustrate any that aren't before it can assemble the file)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return _epub_status(book_id)


@app.post("/api/books/{book_id}/epub")
async def api_epub_build(book_id: int):
    """(Re)build the book's illustrated EPUB. If any pages lack an image, this first
    runs the whole-book batch bake to fill them, then assembles the file -- all in a
    background subprocess. Poll GET .../epub for progress; download when ready."""
    b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")
    if (b["num_pages"] or 0) < 1:
        raise HTTPException(409, "book not segmented yet")
    job = db.epub_get(book_id)
    if job and job["status"] in ("baking", "building"):
        return {"ok": True, "already_running": True, **_epub_status(book_id)}
    await asyncio.to_thread(db.epub_upsert, book_id, "building", detail="starting…")
    await asyncio.to_thread(start_epub, book_id)
    return {"ok": True, **_epub_status(book_id)}


@app.post("/api/books/{book_id}/epub/cancel")
async def api_epub_cancel(book_id: int):
    """Cancel the local EPUB worker, preserving source art and an old EPUB file."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    cancelled = await asyncio.to_thread(_cancel_local_jobs, book_id, {"epub"})
    if not cancelled:
        raise HTTPException(409, "no EPUB build is running")
    # An EPUB worker may be waiting on or running a Batch API gap-fill bake.
    await asyncio.to_thread(_cancel_batch_api_jobs, book_id)
    await asyncio.to_thread(db.epub_upsert, book_id, "cancelled", detail="EPUB build cancelled")
    return {"ok": True, "cancelled": cancelled}


@app.get("/api/books/{book_id}/epub/file")
def api_epub_file(book_id: int):
    """Download the finished .epub."""
    book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    fname = re.sub(r"[^A-Za-z0-9]+", "-", (book["title"] or f"book{book_id}")).strip("-") or f"book{book_id}"
    if storage.is_gcs():
        store = storage.get_storage()
        key = storage.epub_key(book_id)
        if not store.exists(key):
            raise HTTPException(404, "no epub built yet")
        signed = store.signed_download_url(
            key, filename=f"{fname}.epub", content_type="application/epub+zip"
        )
        if signed:
            return RedirectResponse(signed, status_code=302, headers={"Cache-Control": "no-store"})
        # Fallback when IAM SignBlob (roles/iam.serviceAccountTokenCreator) is not configured:
        # stream directly if <= 30 MiB (safely under Firebase Hosting's 32 MiB cap).
        size = store.size(key)
        if size is not None and size > 30 * 1024 * 1024:
            raise HTTPException(
                503,
                "EPUB exceeds 30 MiB direct response limit and signed URLs are unavailable "
                "(grant roles/iam.serviceAccountTokenCreator on storyteller-api)",
            )
        data = store.get_bytes(key)
        if not data:
            raise HTTPException(404, "no epub built yet")
        return Response(
            content=data,
            media_type="application/epub+zip",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}.epub"',
                "Cache-Control": "no-store",
            },
        )
    path = db.epub_path(book_id)
    if not path.exists():
        raise HTTPException(404, "no epub built yet")
    return FileResponse(str(path), media_type="application/epub+zip",
                        filename=f"{fname}.epub")


@app.post("/api/books/{book_id}/recompress")
async def api_recompress(book_id: int):
    """Re-encode existing art to the current compression settings (no regeneration)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"ok": True, **await asyncio.to_thread(scene.recompress_book, book_id)}


@app.post("/api/books/{book_id}/redraw")
def api_redraw(book_id: int):
    """Clear the book's roster sheets + scene images so they redraw with the
    current pipeline (single-figure sheets, style anchor, aspect refs). Text and
    registry are kept; art regenerates lazily as you read."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"ok": True, **db.clear_art(book_id)}


@app.get("/api/books/{book_id}/cover")
def api_cover(book_id: int, request: Request):
    """The book's cover illustration. 404 when it hasn't been drawn -- never
    generates: a cover needs roster sheets and the pro model, which is far too
    slow/expensive to do inside a library-grid image request. The library shows a
    placeholder for a book without one; POST to this URL to draw it."""
    perf.set_meta("book_id", book_id)
    with perf.span("get_cover"):
        data = db.get_cover(book_id)
    if not data:
        raise HTTPException(404, "no cover")
    perf.set_meta("bytes", len(data))
    resp = _image_response(data, request)
    perf.set_meta("not_modified", resp.status_code == 304)
    return resp


@app.post("/api/books/{book_id}/cover")
async def api_cover_draw(book_id: int, fresh: bool = False):
    """Draw the cover (?fresh=1 redraws an existing one). Ensures the cover cast's
    roster sheets exist first, so the cover's characters match the interior art."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    async with _sem:
        data = await asyncio.to_thread(cover.ensure_cover, book_id, fresh)
    if not data:
        raise HTTPException(503, "cover not drawn (roster not ready, or generation failed)")
    return {"ok": True, "bytes": len(data), **(db.cover_meta(book_id) or {})}


@app.get("/api/books/{book_id}/roster")
def api_roster(book_id: int):
    """The book's character/setting/prop roster: each entity's variants with a
    flag for whether its reference sheet has been drawn yet (no generation)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    reg = db.get_registry(book_id)
    drawn = {}
    for eid, vid in db.list_sheets(book_id):
        drawn.setdefault(eid, set()).add(vid)
    out = []
    for e in reg.get("entities", []):
        eid = e["id"]
        variants, seen = [], set()
        for v in e.get("variants", []):
            vid = v["id"]
            seen.add(vid)
            variants.append({"variant_id": vid, "label": v.get("label") or vid.replace("_", " "),
                             "when": v.get("when", ""), "drawn": vid in drawn.get(eid, set())})
        for vid in sorted(drawn.get(eid, set())):   # drawn-but-not-in-registry (default, __aboard)
            if vid in seen:
                continue
            label = "aboard / interior" if vid == "__aboard" else vid.replace("_", " ").strip()
            variants.append({"variant_id": vid, "label": label or "default", "when": "", "drawn": True})
        out.append({"entity_id": eid, "name": e.get("name", eid), "type": e.get("type", "character"),
                    "importance": e.get("importance", 0), "variants": variants})
    out.sort(key=lambda x: (-x["importance"], x["name"]))
    return out


@app.get("/api/books/{book_id}/sheet/{entity_id}/{variant_id}")
def api_sheet(book_id: int, entity_id: str, variant_id: str, request: Request):
    """Serve an already-drawn roster sheet. 404 if not drawn -- never generates."""
    data = db.get_sheet(book_id, entity_id, variant_id)
    if not data:
        raise HTTPException(404, "not drawn yet")
    return _image_response(data, request)


@app.get("/api/books/{book_id}/batch")
async def api_batch_outstanding(book_id: int):
    """How many Batch API image requests are still in flight for this book, for the
    cost page's outstanding-requests indicator. Decided against the LIVE batch
    job list; returns {"known": false} if the API can't be reached so the UI stays quiet
    instead of showing a false zero."""
    from pipeline import gem
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    active = await asyncio.to_thread(gem.active_batch_jobs)
    if active is None:
        return {"known": False}
    out = await asyncio.to_thread(db.outstanding_batch, book_id, active)
    return {"known": True, **out}


@app.get("/api/books/{book_id}/cost")
def api_book_cost(book_id: int):
    from pipeline import costs
    from pipeline.run import PASS_THRESHOLD
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    report = costs.book_report(book_id)
    raw_budget = os.environ.get("STORY_BOOK_BUDGET_USD", "").strip()
    try:
        budget = float(raw_budget) if raw_budget else None
    except ValueError:
        budget = None
    if budget is not None and budget > 0:
        report["budget_usd"] = round(budget, 2)
        report["budget_remaining_usd"] = round(max(0, budget - report["total_usd"]), 4)
        report["budget_exceeded"] = report["total_usd"] >= budget

    # How many of each page's current illustration succeeded on the Nth try, plus
    # the resulting images-per-page multiplier. Pages that never cleared the quality
    # bar used the full try budget and fell back to the best-of judge -- those are
    # the ones that push the multiplier up.
    rows = db.page_attempt_rows(book_id)
    if rows:
        total = sum(r["n"] for r in rows)
        passed = [r for r in rows if (r["score"] or 0) >= PASS_THRESHOLD]
        fellback = [r for r in rows if (r["score"] or 0) < PASS_THRESHOLD]
        max_try = max(r["n"] for r in rows)
        buckets = [{"tries": n, "pages": sum(1 for r in passed if r["n"] == n)}
                   for n in range(1, max_try + 1)]
        report["attempts"] = {
            "pages": len(rows),
            "total": total,
            "multiplier": round(total / len(rows), 2),
            "buckets": [b for b in buckets if b["pages"]],
            "fellback": len(fellback),
            "fellback_tries": max_try,
        }
    return report


@app.get("/api/books/{book_id}/pages")
def api_pages(book_id: int):
    perf.set_meta("book_id", book_id)
    with perf.span("get_book"):
        b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")
    with perf.span("get_pages"):
        pages = db.get_pages(book_id)
    perf.set_meta("pages", len(pages))
    return [{"idx": p["idx"], "chapter": p["chapter_idx"], "title": p["title"],
             "text": p["read_text"]} for p in pages]




@app.get("/api/books/{book_id}/chapter/{idx}")
def api_chapter_flow(book_id: int, idx: int):
    """A chapter as an ordered stream of nodes (text runs + image placeholders at
    their in-text anchors) for the flowed/paginated reader."""
    perf.set_meta("book_id", book_id)
    perf.set_meta("chapter", idx)
    with perf.span("get_book"):
        book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    with perf.span("chapters"):
        chapters = db.get_chapters(book_id)
    ch = next((c for c in chapters if c["idx"] == idx), None)
    if not ch:
        raise HTTPException(404, "no such chapter")
    seg = book["seg_ver"] if "seg_ver" in book.keys() else 0
    with perf.span("chapter_nodes"):
        nodes = flow.chapter_nodes(
            book_id, idx,
            src_for=lambda p: f"/api/books/{book_id}/pages/{p['idx']}/image?v={seg}")
    perf.set_meta("nodes", len(nodes))
    return {"book_id": book_id, "idx": idx, "title": ch["title"],
            "num_chapters": len(chapters), "nodes": nodes}


@app.get("/api/books/{book_id}/pages/{idx}/status")
def api_scene_status(book_id: int, idx: int):
    return {"status": db.scene_status(book_id, idx) or "none"}


@app.get("/api/books/{book_id}/debug/pages")
def api_debug_pages(book_id: int):
    """Pages that have generation history (for the debug UI page list)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"book_id": book_id, "pages": db.debug_pages(book_id)}


@app.get("/api/books/{book_id}/debug/sheets")
def api_debug_sheets(book_id: int):
    """Roster sheets that have generation history (for the debug UI sheet list)."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"book_id": book_id, "sheets": db.debug_sheets(book_id)}


@app.get("/api/books/{book_id}/debug/flagged")
def api_debug_flagged(book_id: int, threshold: float = 4.0):
    """Pages and roster sheets whose best score never reached the critic's pass
    threshold -- the images that consistently failed and were kept anyway."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"book_id": book_id, "threshold": threshold,
            "pages": db.flagged_scenes(book_id, threshold),
            "sheets": db.flagged_sheets(book_id, threshold)}


@app.get("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/history")
def api_sheet_history(book_id: int, entity_id: str, variant_id: str):
    """Full generation history for one roster sheet (every run + attempt)."""
    return {"book_id": book_id, "entity_id": entity_id, "variant_id": variant_id,
            "history": db.sheet_history(book_id, entity_id, variant_id)}


@app.get("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/gen/{gen_id}/attempt/{attempt}/image")
def api_sheet_attempt_image(book_id: int, entity_id: str, variant_id: str,
                            gen_id: int, attempt: int, request: Request):
    """One candidate roster-sheet image from history -- including rejected attempts."""
    mime, data = db.sheet_attempt_image(book_id, entity_id, variant_id, gen_id, attempt)
    if not data:
        raise HTTPException(404, "no such attempt image")
    return _image_response(data, request)


@app.post("/api/books/{book_id}/pages/{idx}/redraw")
async def api_page_redraw(book_id: int, idx: int):
    """Clear one page's scene and kick off a fresh render (non-blocking)."""
    if not db.get_book(book_id) or not db.get_page(book_id, idx):
        raise HTTPException(404, "no such page")
    await asyncio.to_thread(db.delete_scene, book_id, idx)
    asyncio.create_task(_safe_ensure(book_id, idx))
    return {"ok": True}


@app.post("/api/books/{book_id}/pages/{idx}/chat")
async def api_page_chat(book_id: int, idx: int, body: dict = Body(...)):
    """Interactive 'Direct the Illustrator' agent turn for one page."""
    if not db.get_book(book_id) or not db.get_page(book_id, idx):
        raise HTTPException(404, "no such page")
    msg = str((body or {}).get("message") or "").strip()
    if not msg:
        raise HTTPException(400, "message required")
    from .agent import directors
    res = await asyncio.to_thread(directors.chat_direct_illustrator, book_id, idx, msg)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "agent chat unavailable")
    return res


@app.post("/api/books/{book_id}/debug/redraw-flagged")
async def api_redraw_flagged(book_id: int, threshold: float = 4.0):
    """Redraw every page whose best score is below the pass threshold."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    flagged = await asyncio.to_thread(db.flagged_scenes, book_id, threshold)
    for p in flagged:
        await asyncio.to_thread(db.delete_scene, book_id, p["idx"])
        asyncio.create_task(_safe_ensure(book_id, p["idx"]))
    return {"ok": True, "redrawing": [p["idx"] for p in flagged]}


# ---------------- continuity review ----------------
# A critic reads a run of consecutive pages (pictures + text) and recommends plan
# edits: new settings/props/variants, corrected briefs/casts, image revisions.
# Reviews run in a background thread per book; each window lands in the DB as it
# finishes. Applying is a separate, explicit step (it can trigger paid redraws).

_reviewing: set[int] = set()


async def _run_review(book_id: int, start: int, end: int, window: int):
    try:
        await asyncio.to_thread(continuity.review_range, book_id, start, end, window)
    except Exception as ex:  # noqa: BLE001 -- surfaced via the list endpoint's log
        print(f"[continuity] review of book {book_id} {start}-{end} failed: "
              f"{type(ex).__name__}: {ex}", flush=True)
    finally:
        _reviewing.discard(book_id)


@app.post("/api/books/{book_id}/continuity/review")
async def api_continuity_review(book_id: int, body: dict = Body(...)):
    """Start a continuity review of pages start..end (inclusive) in the background.
    Body: {start, end, window?}. One review at a time per book."""
    book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    try:
        start, end = int(body.get("start")), int(body.get("end"))
        window = int(body.get("window") or continuity.WINDOW)
    except (TypeError, ValueError):
        raise HTTPException(400, "start and end page numbers required")
    if start > end or window < 2:
        raise HTTPException(400, "bad range")
    if book_id in _reviewing:
        return {"ok": False, "error": "a review is already running for this book"}
    _reviewing.add(book_id)
    asyncio.create_task(_run_review(book_id, start, end, window))
    return {"ok": True, "start": start, "end": end, "window": window}


@app.get("/api/books/{book_id}/continuity")
def api_continuity_list(book_id: int):
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    return {"book_id": book_id, "running": book_id in _reviewing,
            "reviews": db.reviews_for_book(book_id)}


@app.get("/api/books/{book_id}/continuity/{review_id}")
def api_continuity_get(book_id: int, review_id: int):
    r = db.review_get(book_id, review_id)
    if not r:
        raise HTTPException(404, "no such review")
    return r


@app.delete("/api/books/{book_id}/continuity/{review_id}")
def api_continuity_delete(book_id: int, review_id: int):
    if not db.review_get(book_id, review_id):
        raise HTTPException(404, "no such review")
    db.review_delete(book_id, review_id)
    return {"ok": True}


async def _revise_scene(book_id: int, idx: int, seed: dict):
    """Seeded img2img revision of an existing page picture (a continuity review's
    'revise' recommendation), under the same per-page lock + concurrency cap as a
    fresh draw. If the page has no picture after all, it is drawn fresh."""
    try:
        async with _lock_for(book_id, idx):
            cur = await asyncio.to_thread(db.scene_data, book_id, idx)
            await asyncio.to_thread(db.scene_set_status, book_id, idx, "generating")
            try:
                async with _sem:
                    await asyncio.to_thread(scene.generate_scene, book_id, idx,
                                            seed=dict(seed, draft=cur) if cur else None)
            except Exception as ex:  # noqa: BLE001
                await asyncio.to_thread(db.scene_set_status, book_id, idx, "failed",
                                        f"{type(ex).__name__}: {str(ex)[:200]}")
            finally:
                _locks.pop((book_id, idx), None)
    except Exception:  # noqa: BLE001 -- background work is best-effort
        pass


@app.post("/api/books/{book_id}/continuity/{review_id}/apply")
async def api_continuity_apply(book_id: int, review_id: int, body: dict | None = Body(None)):
    """Write a review's recommendations into the registry + pages, then redraw the
    affected pages in the background (revise = seeded edit of the current picture,
    regenerate = fresh draw). Body {draw: false} applies the plan changes only;
    {serious_only: true} redraws only pages with a severity-3 or plan-rooted issue;
    {batch: true} runs the redraws through the batch bake (half the image price)."""
    r = db.review_get(book_id, review_id)
    if not r:
        raise HTTPException(404, "no such review")
    draw = (body or {}).get("draw", True)
    serious_only = bool((body or {}).get("serious_only", False))
    batch = bool((body or {}).get("batch", False))
    if batch and draw and (b := db.bake_get(book_id)) and b["status"] == "baking":
        raise HTTPException(409, "a bake is already running; wait for it or cancel it first")
    rep = await asyncio.to_thread(continuity.apply_review, book_id, r["review"],
                                  print, serious_only)
    rep["drawn"] = []
    if draw and batch and rep["redraws"]:
        # half-price path: stage the edits into the bake's per-page state and run it
        await asyncio.to_thread(db.bake_stage_redraws, book_id, rep["redraws"])
        await _launch_bake(book_id, db.get_book(book_id))
        rep["drawn"] = [rd["idx"] for rd in rep["redraws"]]
    elif draw:
        for rd in rep["redraws"]:
            if rd["mode"] == "revise":
                asyncio.create_task(_revise_scene(book_id, rd["idx"], rd["seed"]))
            else:
                await asyncio.to_thread(db.delete_scene, book_id, rd["idx"])
                asyncio.create_task(_safe_ensure(book_id, rd["idx"]))
            rep["drawn"].append(rd["idx"])
    await asyncio.to_thread(db.review_mark_applied, book_id, review_id, rep)
    return {"ok": True, **rep}


@app.get("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/prompt")
def api_sheet_prompt(book_id: int, entity_id: str, variant_id: str):
    """The editable roster prompt (sheet_prompt + appearance) behind this sheet, so the
    roster UI can show it for a from-scratch regeneration."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    res = scene.get_sheet_prompt(book_id, entity_id, variant_id)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error", "no prompt"))
    return res


@app.post("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/redraw")
async def api_sheet_redraw(book_id: int, entity_id: str, variant_id: str,
                           body: dict | None = Body(None)):
    """Force-redraw one roster sheet. With a body of {sheet_prompt, appearance} it
    redraws FROM SCRATCH using that user-edited prompt (and saves it back to the
    registry); with no body it just regenerates from the existing registry prompt."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    if body and (body.get("sheet_prompt") or body.get("appearance")):
        async with _sem:
            res = await asyncio.to_thread(
                scene.redraw_sheet_from_prompt, book_id, entity_id, variant_id,
                body.get("sheet_prompt", ""), body.get("appearance", ""))
        if not res.get("ok"):
            raise HTTPException(400, res.get("error", "redraw failed"))
        return res
    async with _sem:
        res = await asyncio.to_thread(scene.regenerate_sheet, book_id, entity_id, variant_id)
    return res


@app.post("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/edit")
async def api_sheet_edit(book_id: int, entity_id: str, variant_id: str, body: dict):
    """Apply a written correction to one roster sheet (img2img with the lite model)
    and replace the cached sheet. Body: {instruction}."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    instruction = (body.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(400, "instruction required")
    async with _sem:
        res = await asyncio.to_thread(scene.edit_sheet, book_id, entity_id, variant_id,
                                      instruction)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "edit failed"))
    return res


@app.get("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/pages")
async def api_sheet_pages(book_id: int, entity_id: str, variant_id: str):
    """Which pages are drawn against this reference sheet, and how many of them are
    already illustrated -- so a sheet fix can offer to redraw exactly those pages."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    pages = await asyncio.to_thread(scene.pages_using_sheet, book_id, entity_id, variant_id)
    illustrated = [i for i in pages if db.scene_status(book_id, i) == "done"]
    bake = db.bake_get(book_id)
    return {"pages": pages, "illustrated": illustrated,
            "baking": bool(bake and bake["status"] == "baking")}


@app.post("/api/books/{book_id}/sheet/{entity_id}/{variant_id}/redraw-pages")
async def api_sheet_redraw_pages(book_id: int, entity_id: str, variant_id: str):
    """Redraw ONLY the illustrated pages that use this sheet (after the sheet was
    fixed), through the whole-book bake's incremental path so the images are batched.
    Pages that don't use the sheet are untouched. 409 while a bake is running -- its
    in-memory page contexts would race the reopen."""
    b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")
    bake = db.bake_get(book_id)
    if bake and bake["status"] == "baking":
        raise HTTPException(409, "a bake is already running; wait for it or cancel it first")
    pages = await asyncio.to_thread(scene.pages_using_sheet, book_id, entity_id, variant_id)
    targets = [i for i in pages if db.scene_status(book_id, i) == "done"]
    if not targets:
        return {"ok": True, "pages": 0, "detail": "no illustrated page uses this sheet"}
    n = await asyncio.to_thread(db.bake_reopen_pages, book_id, targets)
    await _launch_bake(book_id, b)
    return {"ok": True, "pages": n}


@app.post("/api/books/{book_id}/roster/{entity_id}/variants")
async def api_roster_add_variant(book_id: int, entity_id: str, body: dict = Body(...)):
    """Add a new variant to an entity in the book's registry.
    Body: {id, label, kind?, when?, delta?, appearance?, sheet_prompt?, generate_sheet?}."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    vid = str(body.get("id") or "").strip()
    label = str(body.get("label") or "").strip()
    if not vid or not label:
        raise HTTPException(400, "id and label are required")
    reg = await asyncio.to_thread(db.get_registry, book_id)
    ent = next((e for e in (reg.get("entities") or []) if e.get("id") == entity_id), None)
    if not ent:
        raise HTTPException(404, f"no such entity: {entity_id}")
    variants = ent.setdefault("variants", [])
    if any(v.get("id") == vid for v in variants):
        raise HTTPException(409, f"variant already exists: {vid}")
    new_v = {
        "id": vid,
        "kind": str(body.get("kind") or "outfit"),
        "label": label,
        "when": str(body.get("when") or ""),
        "delta": str(body.get("delta") or ""),
        "appearance": str(body.get("appearance") or ent.get("base_appearance") or ""),
        "sheet_prompt": str(body.get("sheet_prompt") or ""),
    }
    variants.append(new_v)
    await asyncio.to_thread(db.save_registry, book_id, reg)
    sheet_res = None
    if body.get("generate_sheet"):
        async with _sem:
            sheet_res = await asyncio.to_thread(scene.regenerate_sheet, book_id, entity_id, vid)
    return {"ok": True, "entity_id": entity_id, "variant": new_v, "sheet": sheet_res}


@app.patch("/api/books/{book_id}/pages/{idx}/cast")
async def api_page_patch_cast(book_id: int, idx: int, body: dict = Body(...)):
    """Update a page's cast_json in place: either pass `cast` (full replacement list)
    or `swaps` ({entity_id: new_variant_id}). Optional `redraw: true` queues a redraw."""
    page = await asyncio.to_thread(db.get_page, book_id, idx)
    if not page:
        raise HTTPException(404, "no such page")
    import json as _json
    raw = page.get("cast_json") or "[]"
    cast = _json.loads(raw) if isinstance(raw, str) else list(raw)
    if isinstance(body.get("cast"), list):
        cast = body["cast"]
    elif isinstance(body.get("swaps"), dict):
        swaps = body["swaps"]
        for item in cast:
            eid = item.get("entity_id")
            if eid in swaps:
                item["variant_id"] = swaps[eid]
    else:
        raise HTTPException(400, "provide either `cast` or `swaps`")
    await asyncio.to_thread(db.set_page_cast, book_id, idx, cast)
    if body.get("redraw"):
        await asyncio.to_thread(db.delete_scene, book_id, idx)
        asyncio.create_task(_safe_ensure(book_id, idx))
    return {"ok": True, "idx": idx, "cast": cast, "redrawing": bool(body.get("redraw"))}


@app.post("/api/books/{book_id}/roster/{entity_id}/swap-variant")
async def api_roster_swap_variant(book_id: int, entity_id: str, body: dict = Body(...)):
    """Bulk-swap an entity's variant across specified `pages` (or all matching pages).
    Body: {from_variant, to_variant, pages?: [int], redraw?: bool}."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    from_v = str(body.get("from_variant") or "").strip()
    to_v = str(body.get("to_variant") or "").strip()
    if not from_v or not to_v:
        raise HTTPException(400, "from_variant and to_variant are required")
    target_pages = set(int(p) for p in body["pages"]) if isinstance(body.get("pages"), list) else None
    changed = await asyncio.to_thread(db.swap_page_variant, book_id, entity_id, from_v, to_v, target_pages)
    if body.get("redraw") and changed:
        for p in changed:
            await asyncio.to_thread(db.delete_scene, book_id, p)
            asyncio.create_task(_safe_ensure(book_id, p))
    return {"ok": True, "entity_id": entity_id, "from_variant": from_v, "to_variant": to_v,
            "changed_pages": changed, "redrawing": bool(body.get("redraw"))}


@app.get("/api/books/{book_id}/pages/{idx}/history")
def api_scene_history(book_id: int, idx: int):
    """Full generation history for one page: every run, every attempt (prompt +
    critique + scores), newest first. Image blobs are fetched separately."""
    page = db.get_page(book_id, idx)
    return {"book_id": book_id, "idx": idx, "title": page["title"] if page else None,
            "history": db.scene_history(book_id, idx)}


@app.get("/api/books/{book_id}/pages/{idx}/gen/{gen_id}/attempt/{attempt}/image")
def api_attempt_image(book_id: int, idx: int, gen_id: int, attempt: int, request: Request):
    """One candidate image from history -- including rejected attempts."""
    mime, data = db.scene_attempt_image(book_id, idx, gen_id, attempt)
    if not data:
        raise HTTPException(404, "no such attempt image")
    return _image_response(data, request)


@app.get("/api/books/{book_id}/pages/{idx}/trace")
def api_scene_trace(book_id: int, idx: int):
    """The generation log for a drawn scene: each attempt's mode (fresh/revise),
    the four critic sub-scores, issues, fix-hint, the per-character states, and
    which attempt was kept. Null until the scene has been drawn at least once."""
    page = db.get_page(book_id, idx)
    return {"book_id": book_id, "idx": idx, "title": page["title"] if page else None,
            "brief": page["brief"] if page else None,
            "score": db.scene_score(book_id, idx), "trace": db.scene_trace(book_id, idx)}


@app.get("/api/books/{book_id}/pages/{idx}/image")
async def api_scene_image(book_id: int, idx: int, request: Request):
    perf.set_meta("book_id", book_id)
    perf.set_meta("page", idx)
    with perf.span("get_book"):
        book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    # A whole-book bake ('baking') is readable: pages already illustrated serve
    # normally; the still-baking ones show a placeholder (below). Only genuinely
    # unready states (uploading/segmenting) block.
    if book["status"] not in ("ready", "baking"):
        raise HTTPException(409, f"book not ready ({book['status']})")
    with perf.span("get_page"):
        page = db.get_page(book_id, idx)
    if not page:
        raise HTTPException(404, "no such page")
    with perf.span("scene_data"):
        data = await asyncio.to_thread(db.scene_data, book_id, idx)
    asyncio.create_task(_prefetch_async(book_id, idx + 1, PREFETCH, book["num_pages"]))
    if data:
        perf.set_meta("hit", True)
        perf.set_meta("bytes", len(data))
        resp = _image_response(data, request)
        perf.set_meta("not_modified", resp.status_code == 304)
        return resp
    perf.set_meta("hit", False)
    # Not drawn yet: a scene takes ~30-40s (sheets + critic + revise). Don't hold the
    # connection that long (it trips reverse-proxy timeouts and stalls reading-ahead).
    # Tell the client to poll; it shows a placeholder meanwhile. During a bake the
    # batch subprocess owns this page, so DON'T start a competing interactive render --
    # just let the reader poll until the bake stores it.
    if book["status"] != "baking":
        with perf.span("scene_status"):
            st = await asyncio.to_thread(db.scene_status, book_id, idx)
        if st != "generating":
            asyncio.create_task(_safe_ensure(book_id, idx))
    return Response(status_code=202, headers={"Retry-After": "2", "Cache-Control": "no-store"})


@app.put("/api/books/{book_id}/progress")
async def api_set_progress(book_id: int, body: dict):
    book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    try:
        pos = int(body.get("position", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "position must be an integer")
    pos = max(0, min(pos, max(0, (book["num_pages"] or 1) - 1)))
    db.set_progress(book_id, pos)
    db.log_reading(book_id, pos)
    return {"ok": True}


# Edges of a picked word that aren't part of it: quotes, dashes, punctuation.
_WORD_EDGES = re.compile(r"^[\W_]+|[\W_]+$")
_POSSESSIVE = re.compile(r"['’]s$")


def _vocab_word(raw) -> str:
    """The form a picked word is stored and deduplicated on: no surrounding
    punctuation, no possessive 's, lowercase. Raises 400 if nothing word-like is
    left (a long-press that landed on a dash or a stray quote)."""
    w = _WORD_EDGES.sub("", str(raw or "").strip())
    w = _POSSESSIVE.sub("", w).lower()
    if not w or len(w) > 64 or not any(ch.isalpha() for ch in w):
        raise HTTPException(400, "not a word")
    return w


def _kid_ref(value):
    """A kid id from a request body: an existing kid's id, or None for nobody."""
    if value is None:
        return None
    try:
        kid_id = int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "kid_id must be a kid's id or null")
    if not any(k["id"] == kid_id for k in db.kids_list()):
        raise HTTPException(404, "no such kid")
    return kid_id


def _kid_name(body) -> str:
    name = " ".join(str(body.get("name") or "").split())[:40]
    if not name:
        raise HTTPException(400, "name is required")
    return name


@app.get("/api/kids")
def api_kids():
    return db.kids_list()


@app.post("/api/kids")
def api_kid_add(body: dict = Body(...)):
    return db.kid_add(_kid_name(body))


@app.patch("/api/kids/{kid_id}")
def api_kid_rename(kid_id: int, body: dict = Body(...)):
    if not db.kid_rename(kid_id, _kid_name(body)):
        raise HTTPException(404, "no such kid")
    return {"ok": True}


@app.delete("/api/kids/{kid_id}")
def api_kid_delete(kid_id: int):
    """Remove a kid together with their words and review history."""
    if not db.kid_delete(kid_id):
        raise HTTPException(404, "no such kid")
    return {"ok": True}


@app.put("/api/books/{book_id}/kid")
def api_book_kid(book_id: int, body: dict = Body(...)):
    """Set the kid a book's words go to by default ({"kid_id": null} = ask per
    word, for books read together). The book's unassigned words go to the new
    default as well."""
    if not db.get_book(book_id):
        raise HTTPException(404, "no such book")
    kid_id = _kid_ref(body.get("kid_id"))
    return {"kid_id": kid_id, "assigned": db.book_set_kid(book_id, kid_id)}


@app.get("/api/books/{book_id}/vocab")
def api_book_vocab(book_id: int):
    """What the reader needs for vocab: the kids, this book's default kid, and
    the words to highlight (the default kid's words across all books, or all
    saved words for a shared book)."""
    perf.set_meta("book_id", book_id)
    with perf.span("get_book"):
        b = db.get_book(book_id)
    if not b:
        raise HTTPException(404, "no such book")
    with perf.span("kids_list"):
        kids = db.kids_list()
    with perf.span("vocab_words"):
        words = db.vocab_words_for_reader(book_id)
    perf.set_meta("words", len(words))
    return {"kids": kids, "kid_id": b.get("kid_id"), "words": words}


@app.post("/api/books/{book_id}/vocab")
def api_vocab_add(book_id: int, body: dict = Body(...)):
    """Save a word from this book (the reader's long-press), under its headword
    (webapp/lemma: the model reads the sentence; takes a couple of seconds). It goes to
    `kid_id` if the body names one (null = unassigned), else to the book's
    default kid. Re-picking a word already on that list is not an error; the
    response says `new: false`."""
    book = db.get_book(book_id)
    if not book:
        raise HTTPException(404, "no such book")
    word = _vocab_word(body.get("word"))
    context = (str(body.get("context") or "").strip() or None)
    if context:
        context = context[:400]
    try:
        page = int(body["page"]) if body.get("page") is not None else None
    except (TypeError, ValueError):
        page = None
    kid_id = _kid_ref(body["kid_id"]) if "kid_id" in body else book.get("kid_id")
    # filed under its headword ("devoured" -> "devour"), so tenses and plurals
    # don't become separate cards; the printed form is kept alongside
    head = lemma.headword(word, context)
    return db.vocab_add(book_id, head, context, page, kid_id, form=word)


@app.patch("/api/vocab/{vocab_id}")
def api_vocab_assign(vocab_id: int, body: dict = Body(...)):
    """Give a word to another kid ({"kid_id": n}, or null to unassign). If that
    kid already has the word the two merge, so the returned row's id can differ
    from the one asked about (`merged: true`)."""
    if "kid_id" not in body:
        raise HTTPException(400, "kid_id is required")
    row = db.vocab_assign(vocab_id, _kid_ref(body["kid_id"]))
    if row is None:
        raise HTTPException(404, "no such word")
    row.pop("srs", None)
    return row


@app.get("/api/vocab")
def api_vocab_list(book_id: int | None = None, since: float | None = None):
    """Vocabulary words, newest first. ?since= is epoch seconds (the client sends
    its local midnight for "today"); ?book_id= narrows to one book."""
    # the FSRS card JSON is the scheduler's business; due_at/reviews are enough here
    return [{k: v for k, v in w.items() if k != "srs"}
            for w in db.vocab_list(book_id=book_id, since=since)]


@app.get("/api/vocab/{vocab_id}/definition")
def api_vocab_definition(vocab_id: int):
    """A child-friendly definition of a saved word, for the sense it had in the
    sentence it was saved from. Generated by the text model on first request and
    cached (Firestore, or the local DB until that's configured; see define.py)."""
    w = db.vocab_get(vocab_id)
    if not w:
        raise HTTPException(404, "no such word")
    try:
        d = define.define(w["word"], w["context"], w["title"], form=w["forms"][0])
    except costs.BudgetExceeded as e:
        raise HTTPException(402, str(e))
    except Exception as e:  # noqa: BLE001
        print(f"  [define] {w['word']!r} failed: {type(e).__name__}: {str(e)[:160]}", flush=True)
        raise HTTPException(502, "couldn't get a definition right now")
    return {"id": vocab_id, "word": d["word"], "definition": d["definition"],
            "part_of_speech": d["part_of_speech"], "example": d["example"],
            "cached": d["cached"]}


@app.post("/api/vocab/{vocab_id}/review")
def api_vocab_review(vocab_id: int, body: dict = Body(...)):
    """Grade a word after revealing its definition: {"rating": "again" | "hard" |
    "good" | "easy"} (the older {"knew": bool} still means good/again). Feeds the
    FSRS scheduler (webapp/srs.py) and returns when the word is next due."""
    rating = body.get("rating")
    if rating is None and isinstance(body.get("knew"), bool):
        rating = "good" if body["knew"] else "again"
    if rating not in srs.RATINGS:
        raise HTTPException(400, "rating must be again, hard, good or easy")
    out = srs.review(vocab_id, rating)
    if out is None:
        raise HTTPException(404, "no such word")
    return out


@app.delete("/api/vocab/{vocab_id}")
def api_vocab_delete(vocab_id: int):
    if not db.vocab_delete(vocab_id):
        raise HTTPException(404, "no such word")
    return {"ok": True}


@app.get("/api/history")
def api_history():
    """Reading history: recent sessions (which book, which pages) across the
    library, newest first."""
    return db.reading_history()


# Accepted `start`/`end` spellings, loosest useful set: a bare date, a local
# datetime, or raw epoch seconds. Bare dates are interpreted in the server's
# local timezone, which is the one the reading actually happened in.
_DATE_FORMATS = ("%Y-%m-%d", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S",
                 "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")

# Pages per report above which a session is reporting a position jump rather than
# reading. Measured against real history, sittings run about 0.65 pages/turn and
# the one jump in it runs 11.5, so this sits well clear of both. Reported as a
# flag rather than filtered here: whether a jump counts as reading is the
# consumer's call, and dropping rows silently would hide them from every caller.
JUMP_PAGES_PER_TURN = 3.0


def _parse_when(value: str | None, name: str, end_of_day: bool = False) -> float | None:
    """Parse one bound of the export window into epoch seconds, or None if unset.
    A bare date used as `end` means the *whole* of that day, so ?start=2026-08-01
    &end=2026-08-09 reads the way a person means it: inclusive at both ends."""
    if value is None or value == "":
        return None
    try:                                    # raw epoch seconds pass straight through
        return float(value)
    except ValueError:
        pass
    text = value.strip().replace("Z", "+00:00")
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if end_of_day and fmt == "%Y-%m-%d":
            dt += timedelta(days=1)         # exclusive upper bound = next midnight
        return dt.timestamp()
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise HTTPException(
            400, f"{name} must be YYYY-MM-DD, an ISO-8601 datetime, or epoch seconds")


@app.get("/api/history/export")
def api_history_export(start: str | None = None, end: str | None = None,
                       limit: int = 5000):
    """Reading history as self-contained JSON, for export into an external log.

    ?start= and ?end= bound the window (YYYY-MM-DD, ISO-8601 datetime, or epoch
    seconds); either may be omitted for an open end. Sessions overlapping the
    window are included. Times are reported both as epoch seconds and as local
    ISO-8601 (offset included), and the response names the zone it used, so the
    consumer never has to guess one.

    Every session is returned; `looks_like_jump` marks the ones whose position
    moved faster than reading can account for, so a caller can drop them without
    this endpoint deciding on its behalf."""
    lo = _parse_when(start, "start")
    hi = _parse_when(end, "end", end_of_day=True)
    if lo is not None and hi is not None and hi < lo:
        raise HTTPException(400, "end must not be before start")
    limit = max(1, min(limit, 50000))

    sessions = []
    for s in db.reading_history(limit=limit, start=lo, end=hi):
        pages = s["num_pages"] or 0
        covered = s["max_pos"] - min(s["start_pos"], s["end_pos"]) + 1
        per_turn = covered / max(1, s["events"])
        sessions.append({
            "book_id": s["book_id"],
            "title": s["title"],
            "author": s["author"],
            "started_at": s["started_at"],
            "ended_at": s["updated_at"],
            "started_at_iso": _iso(s["started_at"]),
            "ended_at_iso": _iso(s["updated_at"]),
            "duration_seconds": round(max(0.0, s["updated_at"] - s["started_at"]), 3),
            # positions are 0-based internally; export them as human page numbers
            "start_page": s["start_pos"] + 1,
            "end_page": s["end_pos"] + 1,
            # Where the session got to, which is not the same as where it stopped:
            # paging back to re-read leaves end_page behind furthest_page.
            "furthest_page": s["max_pos"] + 1,
            # Span of the book touched in this sitting. Measured from the lowest
            # to the highest page seen, so reading that doubles back still counts
            # the ground it covered instead of collapsing to a single page.
            "pages_read": covered,
            "book_pages": pages,
            "percent_complete": round((s["max_pos"] + 1) / pages * 100, 1) if pages else None,
            "page_turns": s["events"],
            # How far the position moved per report. Real reading sits near one
            # page per turn; a big number means the position jumped rather than
            # advanced -- opening to a restored spot, or the two-column view
            # mapping a chapter change onto a page index. See JUMP_PAGES_PER_TURN.
            "pages_per_turn": round(per_turn, 2),
            "looks_like_jump": per_turn > JUMP_PAGES_PER_TURN,
        })
    return {
        "start": _iso(lo), "end": _iso(hi),
        # Bare dates are resolved in this zone, so name it rather than making the
        # caller infer it from an offset that shifts with daylight saving.
        "timezone": os.environ.get("TZ") or time.strftime("%Z"),
        "count": len(sessions), "truncated": len(sessions) == limit,
        "sessions": sessions,
    }


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts).astimezone().isoformat()
