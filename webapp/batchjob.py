"""One image-generation batch, end to end, with resume bookkeeping.

Both batched drawers (webapp/batch_bake for pages, webapp/batch_roster for reference
sheets) need the same thing: submit a set of image requests to the Batch API -- or
reattach to the job a previous run of this same step already submitted -- wait for
it, and collect the images. `run_image_batch` is that step. Everything else about
a bake (critique, verify, judge) is interactive -- `run_text_parallel` -- because
text is cheap enough that queueing it would only add latency (a 114-minute critique
queue once saved six cents).

Resume: a batch job runs server-side, so a killed worker (restart, redeploy) doesn't
cancel it. Each step is keyed (book, round, kind) in the batch_jobs table; a rerun
finds the recorded job and reattaches instead of paying for the same batch twice. A
job that ended FAILED/CANCELLED/EXPIRED has no results to collect, so the only useful
move is a fresh submit.
"""
import os
from concurrent.futures import ThreadPoolExecutor

from pipeline import gem, costs

from . import db


def submit_image_batch(book_id: int, round: int, kind: str, reqs: list[dict], model: str,
                       display: str, log=print) -> str:
    """Submit `reqs` (see gem.batch_generate_images) as one image batch -- or reattach
    to the job a previous run of this same (round, kind) step already submitted -- and
    return the job name. Does not wait: a round with several image models submits them
    all first, then collects, so their queue time overlaps instead of adding up."""
    tag = f"r{round} {kind}" if round >= 0 else kind
    existing = db.bjob_get(book_id, round, kind)
    if existing and existing["job_name"] and existing["state"] in gem.BATCH_TERMINAL \
            and existing["state"] != gem.BATCH_DONE:
        log(f"{tag}: last job {existing['job_name']} ended {existing['state']} "
            "-- submitting a fresh one")
        existing = None
    if existing and existing["job_name"]:
        job = existing["job_name"]
        log(f"{tag}: reattaching {job} ({existing['state']})")
    else:
        # the whole batch is committed at submission, so cap it here, not per result
        tok_by_size = {"1K": 1120, "2K": 1680, "4K": 3780, "8K": 8192}
        upcoming = sum(
            costs.cost_for(
                model, 0, 0, batch=True,
                image_tokens=tok_by_size.get(
                    str(r.get("size") or r.get("image_size") or "2K").upper(), 1680
                ),
            )
            for r in reqs
        )
        costs.check_budget(f"book:{book_id}", upcoming=upcoming)
        job = gem.batch_generate_images(reqs, model=model, display_name=display)
        db.bjob_upsert(book_id, round, kind, job, "JOB_STATE_PENDING")
        log(f"{tag}: submitted {job} ({len(reqs)} reqs, model={model})")
    # recorded (or re-asserted on reattach) for the outstanding-requests indicator
    db.batch_req_add(book_id, job, len(reqs))
    return job


def collect_image_batch(book_id: int, round: int, kind: str, job: str, model: str,
                        log=print, size_hints: dict[str, str] | None = None,
                        preserve_alpha: bool = False,
                        preserve_alpha_keys: set[str] | None = None) -> dict | None:
    """Wait for a submitted image batch and return {key: bytes | gem.ImageRefused | None}
    (see gem.batch_image_results), or None if the job ended in a non-success state
    (the caller retries next step). Mirrors the job state into batch_jobs as it polls."""
    tag = f"r{round} {kind}" if round >= 0 else kind
    st = gem.batch_wait(job, on_state=lambda s: db.bjob_set_state(book_id, round, kind, s))
    if st != gem.BATCH_DONE:
        log(f"{tag}: {st}")
        return None
    return gem.batch_image_results(
        job, model, size_hints=size_hints,
        preserve_alpha=preserve_alpha, preserve_alpha_keys=preserve_alpha_keys,
    )


def run_image_batch(book_id: int, round: int, kind: str, reqs: list[dict], model: str,
                    display: str, log=print, preserve_alpha: bool = False) -> dict | None:
    """Submit (or reattach) one image batch and wait for its results -- the one-model
    case. See submit_image_batch / collect_image_batch."""
    job = submit_image_batch(book_id, round, kind, reqs, model, display, log)
    size_hints = {
        str(r["key"]): str(r.get("size") or r.get("image_size") or "")
        for r in reqs if r.get("size") or r.get("image_size")
    }
    return collect_image_batch(
        book_id, round, kind, job, model, log,
        size_hints=size_hints or None, preserve_alpha=preserve_alpha,
    )


# Interactive text calls (critique / verify / judge) issued by the batched drawers
# run in parallel: each is a few seconds, so a whole round scores in a minute or two.
TEXT_WORKERS = int(os.environ.get("STORY_TEXT_WORKERS", "8"))


def run_text_parallel(book_id: int, items: dict, fn, log=print, what: str = "critique",
                      on_progress=None) -> dict:
    """{key: fn(key, item)} over `items` in parallel interactive calls, each attributed
    to the book's cost run (costs.run_as is thread-local, so the pool re-enters it). A
    call that raises is logged and its key left out -- callers treat a missing verdict
    as "unscored", never as a failure of the whole step. `on_progress(done, total)` is
    called after each item completes (from the pool's threads), for a progress display."""
    if not items:
        return {}

    def one(kv):
        k, v = kv
        with costs.run_as(f"book:{book_id}"):
            try:
                return k, fn(k, v)
            except Exception as ex:  # noqa: BLE001 -- one unscorable item mustn't sink the step
                log(f"{what} failed for {k}: {str(ex)[:160]}")
                return k, None

    out = {}
    with ThreadPoolExecutor(max_workers=TEXT_WORKERS) as ex:
        for n, (k, res) in enumerate(ex.map(one, items.items()), 1):
            if res is not None:
                out[k] = res
            if on_progress:
                on_progress(n, len(items))
    return out
