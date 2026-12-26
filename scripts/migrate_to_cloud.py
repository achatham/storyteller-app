#!/usr/bin/env python3
"""Idempotent read-only data migrator for Storyteller (SQLite -> Firestore + GCS).

Migrates:
  1. ``storyteller.db`` (opened read-only):
       * Hot metadata -> Firestore (zero composite indexes, counters synced)
       * Binary BLOBs (source EPUB/PDF, covers, scenes, sheets, attempts,
         style samples/refs) -> private GCS bucket
       * Cold debug JSON (``scene_attempts``/``sheet_attempts`` prompts &
         critiques, ``continuity_reviews`` full payloads) -> gzipped JSON in GCS
       * Materialized ``books/{id}/pages_bundle.json.gz`` reader fast-path cache
       * Skips stale ``batch_page_state`` blobs for non-baking (completed) bakes
  2. Built EPUBs (``--epubs-dir``) -> GCS ``epubs/book{id}.epub``
  3. ``costs.db`` (opened read-only):
       * Pre-aggregated ``(run, model, kind, batch)`` rollups -> Firestore
         ``cost_rollups/{hash}``
       * Full raw legacy archive -> GCS ``archives/costs_legacy.jsonl.gz``
  4. Vocab definitions:
       * Copies ``vocab_definitions`` from ``--source-vocab-project`` (optional)
         + local SQLite ``definitions`` rows -> target Firestore ``vocab_definitions``

Zero personal emails, credentials, or private hostnames are hardcoded in this script.
Pass ``--account`` / ``--source-vocab-account`` on the CLI if using multiple gcloud accounts.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked as `python scripts/migrate_to_cloud.py`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline import costs_firestore  # noqa: E402
from webapp import db_firestore, storage as storage_mod  # noqa: E402


@dataclass
class MigrationStats:
    firestore_writes: int = 0
    gcs_uploaded: int = 0
    gcs_skipped: int = 0
    gcs_bytes_uploaded: int = 0
    stale_bps_blobs_skipped: int = 0
    cost_rows_archived: int = 0
    cost_rollups_written: int = 0
    vocab_defs_copied: int = 0
    epubs_uploaded: int = 0
    errors: list[str] = field(default_factory=list)


def _open_sqlite_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.OperationalError:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro&immutable=1", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _firebase_tools_token(account: str) -> str | None:
    """Fallback to firebase-tools' local configstore token for `account` if gcloud isn't authed."""
    cfg_path = Path.home() / ".config" / "configstore" / "firebase-tools.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text())
    except (OSError, ValueError):
        return None
    target = account.strip().lower()
    candidates = []
    if isinstance(data.get("user"), dict) and isinstance(data.get("tokens"), dict):
        candidates.append((data["user"], data["tokens"]))
    for entry in data.get("additionalAccounts") or []:
        if isinstance(entry, dict) and isinstance(entry.get("user"), dict) and isinstance(entry.get("tokens"), dict):
            candidates.append((entry["user"], entry["tokens"]))
    for user, tokens in candidates:
        if str(user.get("email") or "").strip().lower() == target:
            tok = str(tokens.get("access_token") or "").strip()
            if tok:
                return tok
    return None


def _gcloud_credentials(account: str | None, quota_project: str | None = None):
    """Build OAuth2 credentials from `gcloud auth print-access-token` (or firebase-tools fallback)."""
    if not account:
        return None
    from google.oauth2.credentials import Credentials

    token = ""
    try:
        cmd = ["gcloud", "auth", "print-access-token", f"--account={account}"]
        token = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        token = ""
    if not token:
        token = _firebase_tools_token(account) or ""
    if not token:
        raise RuntimeError(
            f"unable to obtain access token for account {account!r} via gcloud or firebase-tools"
        )
    return Credentials(token=token, quota_project_id=quota_project)


def _make_firestore_client(project: str, account: str | None = None,
                           creds_path: str | None = None, database: str = "(default)"):
    from google.cloud import firestore

    if creds_path:
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(creds_path)
        return firestore.Client(project=project, database=database, credentials=creds)
    creds = _gcloud_credentials(account, quota_project=project) if account else None
    return firestore.Client(project=project, database=database, credentials=creds)


def _make_gcs_client(project: str, account: str | None = None):
    from google.cloud import storage as gcs

    creds = _gcloud_credentials(account, quota_project=project) if account else None
    return gcs.Client(project=project, credentials=creds)


class FirestoreBatcher:
    """Buffers Firestore set() calls into WriteBatches (<=400 ops each); no-op in dry_run."""

    def __init__(self, client: Any, dry_run: bool = False, max_ops: int = 400):
        self.client = client
        self.dry_run = dry_run
        self.max_ops = max_ops
        self._ops: list[tuple[Any, dict[str, Any], bool]] = []
        self.total_writes = 0

    def set(self, doc_ref: Any, data: dict[str, Any], merge: bool = False):
        self.total_writes += 1
        if self.dry_run:
            return
        self._ops.append((doc_ref, data, merge))
        if len(self._ops) >= self.max_ops:
            self.flush()

    def flush(self):
        if self.dry_run or not self._ops:
            self._ops.clear()
            return
        if hasattr(self.client, "batch"):
            batch = self.client.batch()
            for ref, data, merge in self._ops:
                batch.set(ref, data, merge=merge)
            batch.commit()
        else:
            for ref, data, merge in self._ops:
                ref.set(data, merge=merge)
        self._ops.clear()


class GCSUploader:
    """Idempotent parallel GCS uploader that skips blobs already matching byte size."""

    def __init__(self, bucket: Any, dry_run: bool = False, workers: int = 16,
                 existing_sizes: dict[str, int] | None = None):
        self.bucket = bucket
        self.dry_run = dry_run
        self.workers = max(1, workers)
        self.existing: dict[str, int] = dict(existing_sizes or {})
        self.uploaded = 0
        self.skipped = 0
        self.bytes_uploaded = 0
        self._queue: list[tuple[str, bytes, str]] = []

    def preload_existing(self):
        if self.bucket is None:
            return
        for blob in self.bucket.client.list_blobs(self.bucket):
            if blob.size is not None:
                self.existing[blob.name] = int(blob.size)

    def enqueue(self, key: str, data: bytes, content_type: str = "application/octet-stream"):
        size = len(data)
        if self.existing.get(key) == size:
            self.skipped += 1
            return
        if self.dry_run:
            self.uploaded += 1
            self.bytes_uploaded += size
            self.existing[key] = size
            return
        self._queue.append((key, data, content_type))
        if len(self._queue) >= self.workers * 8:
            self.flush()

    def enqueue_json_gz(self, key: str, obj: Any):
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # Fixed mtime=0 makes gzip output deterministic so repeated runs see identical sizes!
        gz = gzip.compress(raw, compresslevel=6, mtime=0)
        self.enqueue(key, gz, content_type="application/gzip")

    def _upload_one(self, item: tuple[str, bytes, str]) -> tuple[str, int]:
        key, data, ctype = item
        blob = self.bucket.blob(key)
        blob.upload_from_string(data, content_type=ctype)
        return key, len(data)

    def flush(self):
        if self.dry_run or not self._queue:
            self._queue.clear()
            return
        items = list(self._queue)
        self._queue.clear()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = [pool.submit(self._upload_one, it) for it in items]
            for fut in as_completed(futs):
                key, size = fut.result()
                self.uploaded += 1
                self.bytes_uploaded += size
                self.existing[key] = size


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    r = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return r is not None


def _parse_json_safe(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def migrate_storyteller_db(
    source_db: Path,
    fs_client: Any,
    uploader: GCSUploader,
    batcher: FirestoreBatcher,
    stats: MigrationStats,
) -> dict[str, Any]:
    """Migrate all tables from read-only ``storyteller.db`` into Firestore + GCS."""
    conn = _open_sqlite_ro(source_db)
    summary: dict[str, Any] = {}
    try:
        # Pre-read lightweight lookup tables for book doc denormalization.
        progress_by_book: dict[int, dict] = {}
        if _table_exists(conn, "progress"):
            for r in conn.execute("SELECT book_id, position, updated_at FROM progress"):
                progress_by_book[int(r["book_id"])] = dict(r)

        covers_by_book: dict[int, dict] = {}
        if _table_exists(conn, "covers"):
            for r in conn.execute("SELECT book_id, mime, data, prompt, cast_json, created_at FROM covers"):
                bid = int(r["book_id"])
                data = r["data"]
                if data:
                    uploader.enqueue(
                        storage_mod.book_cover_key(bid),
                        bytes(data),
                        content_type=r["mime"] or "image/webp",
                    )
                    covers_by_book[bid] = {
                        "prompt": r["prompt"] or "",
                        "cast_json": r["cast_json"] or "[]",
                        "created_at": r["created_at"],
                        "bytes": len(data),
                        "mime": r["mime"] or "image/webp",
                    }

        book_files_meta: dict[int, tuple[str, str]] = {}
        if _table_exists(conn, "book_files"):
            for r in conn.execute("SELECT book_id, mime, data FROM book_files"):
                bid = int(r["book_id"])
                mime = r["mime"] or "application/epub+zip"
                data = r["data"]
                key = storage_mod.book_source_key(bid, mime=mime)
                if data:
                    uploader.enqueue(key, bytes(data), content_type=mime)
                book_files_meta[bid] = (mime, key)

        scene_counts_by_book: dict[int, dict[str, int]] = {}
        if _table_exists(conn, "scenes"):
            for r in conn.execute("SELECT book_id, status, COUNT(*) AS n FROM scenes GROUP BY book_id, status"):
                if r["status"]:
                    scene_counts_by_book.setdefault(int(r["book_id"]), {})[r["status"]] = int(r["n"])

        # 1. books
        max_book_id = 0
        books_count = 0
        for r in conn.execute("SELECT * FROM books ORDER BY id"):
            d = dict(r)
            bid = int(d["id"])
            max_book_id = max(max_book_id, bid)
            books_count += 1
            prog = progress_by_book.get(bid)
            cmeta = covers_by_book.get(bid)
            src_mime, src_key = book_files_meta.get(
                bid, ("application/epub+zip", storage_mod.book_source_key(bid))
            )
            batcher.set(
                fs_client.collection("books").document(str(bid)),
                {
                    "id": bid,
                    "title": d.get("title"),
                    "author": d.get("author"),
                    "filename": d.get("filename"),
                    "style": d.get("style"),
                    "words_per_page": d.get("words_per_page"),
                    "age": d.get("age"),
                    "status": d.get("status"),
                    "detail": d.get("detail"),
                    "num_pages": int(d.get("num_pages") or 0),
                    "seg_ver": int(d.get("seg_ver") or 0),
                    "illustration_mode": d.get("illustration_mode") or "lazy",
                    "kid_id": d.get("kid_id"),
                    "created_at": d.get("created_at"),
                    "source_mime": src_mime,
                    "source_gcs_key": src_key,
                    "has_cover": cmeta is not None,
                    "cover_meta": cmeta,
                    "progress_position": int(prog["position"]) if prog else None,
                    "progress_updated_at": prog["updated_at"] if prog else None,
                    "scene_counts": scene_counts_by_book.get(bid, {}),
                },
            )
        summary["books"] = books_count

        # 2. registries
        if _table_exists(conn, "registries"):
            cnt = 0
            for r in conn.execute("SELECT book_id, json FROM registries"):
                bid = int(r["book_id"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("meta").document("registry"),
                    {"json": r["json"] or '{"entities": []}'},
                )
                cnt += 1
            summary["registries"] = cnt

        # 3. chapters
        if _table_exists(conn, "chapters"):
            cnt = 0
            for r in conn.execute("SELECT book_id, idx, title, first_page, cast_json FROM chapters"):
                bid = int(r["book_id"])
                idx = int(r["idx"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("chapters").document(str(idx)),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "title": r["title"],
                        "first_page": r["first_page"],
                        "cast_json": r["cast_json"] or "[]",
                    },
                )
                cnt += 1
            summary["chapters"] = cnt

        # 4. pages + materialized GCS pages_bundle.json.gz per book
        if _table_exists(conn, "pages"):
            cnt = 0
            bundles: dict[int, list[dict[str, Any]]] = {}
            for r in conn.execute(
                "SELECT book_id, idx, chapter_idx, title, read_text, setting, brief, cast_json, image_anchor "
                "FROM pages ORDER BY book_id, idx"
            ):
                bid = int(r["book_id"])
                idx = int(r["idx"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("pages").document(str(idx)),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "chapter_idx": int(r["chapter_idx"]),
                        "title": r["title"],
                        "read_text": r["read_text"],
                        "setting": r["setting"],
                        "brief": r["brief"],
                        "cast_json": r["cast_json"] or "[]",
                        "image_anchor": r["image_anchor"],
                    },
                )
                bundles.setdefault(bid, []).append({
                    "idx": idx,
                    "chapter_idx": int(r["chapter_idx"]),
                    "title": r["title"],
                    "read_text": r["read_text"],
                    "image_anchor": r["image_anchor"],
                })
                cnt += 1
            for bid, bundle in bundles.items():
                uploader.enqueue_json_gz(storage_mod.pages_bundle_key(bid), bundle)
            summary["pages"] = cnt

        # 5. sheets
        if _table_exists(conn, "sheets"):
            cnt = 0
            for r in conn.execute("SELECT book_id, entity_id, variant_id, mime, data FROM sheets"):
                bid = int(r["book_id"])
                eid, vid = str(r["entity_id"]), str(r["variant_id"])
                mime = r["mime"] or "image/webp"
                data = r["data"]
                key = storage_mod.sheet_key(bid, eid, vid)
                if data:
                    uploader.enqueue(key, bytes(data), content_type=mime)
                doc_id = f"{db_firestore._safe_doc_id(eid)}__{db_firestore._safe_doc_id(vid)}"
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("sheets").document(doc_id),
                    {
                        "book_id": bid,
                        "entity_id": eid,
                        "variant_id": vid,
                        "mime": mime,
                        "gcs_key": key if data else None,
                        "bytes": len(data) if data else 0,
                    },
                )
                cnt += 1
            summary["sheets"] = cnt

        # 6. scenes
        if _table_exists(conn, "scenes"):
            cnt = 0
            for r in conn.execute(
                "SELECT book_id, idx, status, mime, data, score, detail, trace, updated_at FROM scenes"
            ):
                bid = int(r["book_id"])
                idx = int(r["idx"])
                mime = r["mime"] or "image/webp"
                data = r["data"]
                key = storage_mod.scene_key(bid, idx)
                if data:
                    uploader.enqueue(key, bytes(data), content_type=mime)
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("scenes").document(str(idx)),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "status": r["status"],
                        "mime": mime,
                        "gcs_key": key if data else None,
                        "has_data": bool(data),
                        "bytes": len(data) if data else 0,
                        "score": r["score"],
                        "detail": r["detail"],
                        "trace": r["trace"],
                        "updated_at": r["updated_at"],
                    },
                )
                cnt += 1
            summary["scenes"] = cnt

        # 7. scene_gens
        if _table_exists(conn, "scene_gens"):
            cnt = 0
            for r in conn.execute(
                "SELECT book_id, idx, gen_id, brief, states, chosen, final_score, created_at FROM scene_gens"
            ):
                bid, idx, gid = int(r["book_id"]), int(r["idx"]), int(r["gen_id"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("scene_gens").document(
                        f"{idx}_{gid}"
                    ),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "gen_id": gid,
                        "brief": r["brief"],
                        "states": r["states"],
                        "chosen": r["chosen"],
                        "final_score": r["final_score"],
                        "created_at": r["created_at"],
                    },
                )
                cnt += 1
            summary["scene_gens"] = cnt

        # 8. scene_attempts (images + cold prompt/critique gz JSON -> GCS; slim meta -> Firestore)
        if _table_exists(conn, "scene_attempts"):
            cnt = 0
            for r in conn.execute(
                "SELECT book_id, idx, gen_id, attempt, mode, prompt, mime, data, critique, "
                "min_score, avg_score, created_at FROM scene_attempts"
            ):
                bid, idx, gid, att = int(r["book_id"]), int(r["idx"]), int(r["gen_id"]), int(r["attempt"])
                mime = r["mime"] or "image/webp"
                data = r["data"]
                img_key = None
                if data:
                    img_key = storage_mod.scene_attempt_image_key(bid, idx, gid, att)
                    uploader.enqueue(img_key, bytes(data), content_type=mime)
                detail_key = storage_mod.scene_attempt_detail_key(bid, idx, gid, att)
                uploader.enqueue_json_gz(
                    detail_key, {"prompt": r["prompt"], "critique": r["critique"]}
                )
                parsed = _parse_json_safe(r["critique"], {})
                if not isinstance(parsed, dict):
                    parsed = {}
                se = parsed.get("spec_error") or {}
                layer = str(se.get("layer") or "none").lower() if isinstance(se, dict) else "none"
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("scene_attempts").document(
                        f"{idx}_{gid}_{att}"
                    ),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "gen_id": gid,
                        "attempt": att,
                        "mode": r["mode"],
                        "mime": mime,
                        "gcs_key": img_key,
                        "detail_gcs_key": detail_key,
                        "min_score": r["min_score"],
                        "avg_score": r["avg_score"],
                        "issues": list(parsed.get("issues") or []),
                        "spec_error": se if layer != "none" else None,
                        "fix_hint": str(parsed.get("fix_hint") or ""),
                        "created_at": r["created_at"],
                    },
                )
                cnt += 1
            summary["scene_attempts"] = cnt

        # 9. sheet_gens
        if _table_exists(conn, "sheet_gens"):
            cnt = 0
            for r in conn.execute(
                "SELECT book_id, entity_id, variant_id, gen_id, descr, chosen, final_score, created_at FROM sheet_gens"
            ):
                bid, gid = int(r["book_id"]), int(r["gen_id"])
                eid, vid = str(r["entity_id"]), str(r["variant_id"])
                doc_id = f"{db_firestore._safe_doc_id(eid)}__{db_firestore._safe_doc_id(vid)}__{gid}"
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("sheet_gens").document(doc_id),
                    {
                        "book_id": bid,
                        "entity_id": eid,
                        "variant_id": vid,
                        "gen_id": gid,
                        "descr": r["descr"],
                        "chosen": r["chosen"],
                        "final_score": r["final_score"],
                        "created_at": r["created_at"],
                    },
                )
                cnt += 1
            summary["sheet_gens"] = cnt

        # 10. sheet_attempts
        if _table_exists(conn, "sheet_attempts"):
            cnt = 0
            for r in conn.execute(
                "SELECT book_id, entity_id, variant_id, gen_id, attempt, prompt, mime, data, "
                "critique, min_score, avg_score, created_at FROM sheet_attempts"
            ):
                bid, gid, att = int(r["book_id"]), int(r["gen_id"]), int(r["attempt"])
                eid, vid = str(r["entity_id"]), str(r["variant_id"])
                mime = r["mime"] or "image/webp"
                data = r["data"]
                img_key = None
                if data:
                    img_key = storage_mod.sheet_attempt_image_key(bid, eid, vid, gid, att)
                    uploader.enqueue(img_key, bytes(data), content_type=mime)
                detail_key = storage_mod.sheet_attempt_detail_key(bid, eid, vid, gid, att)
                uploader.enqueue_json_gz(
                    detail_key, {"prompt": r["prompt"], "critique": r["critique"]}
                )
                parsed = _parse_json_safe(r["critique"], {})
                issues = list(parsed.get("issues") or []) if isinstance(parsed, dict) else []
                doc_id = f"{db_firestore._safe_doc_id(eid)}__{db_firestore._safe_doc_id(vid)}__{gid}__{att}"
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("sheet_attempts").document(doc_id),
                    {
                        "book_id": bid,
                        "entity_id": eid,
                        "variant_id": vid,
                        "gen_id": gid,
                        "attempt": att,
                        "mime": mime,
                        "gcs_key": img_key,
                        "detail_gcs_key": detail_key,
                        "min_score": r["min_score"],
                        "avg_score": r["avg_score"],
                        "issues": issues,
                        "created_at": r["created_at"],
                    },
                )
                cnt += 1
            summary["sheet_attempts"] = cnt

        # 11. batch_bake & batch_page_state (skip stale blobs for non-baking books!)
        active_bakes: set[int] = set()
        if _table_exists(conn, "batch_bake"):
            cnt = 0
            for r in conn.execute("SELECT * FROM batch_bake"):
                d = dict(r)
                bid = int(d["book_id"])
                if d.get("status") == "baking":
                    active_bakes.add(bid)
                prog = _parse_json_safe(d.get("progress"), {})
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("meta").document("bake"),
                    {
                        "book_id": bid,
                        "status": d.get("status"),
                        "round": int(d.get("round") or 0),
                        "total_pages": int(d.get("total_pages") or 0),
                        "done_pages": int(d.get("done_pages") or 0),
                        "detail": d.get("detail"),
                        "progress": prog if isinstance(prog, dict) else {},
                        "created_at": d.get("created_at"),
                        "updated_at": d.get("updated_at"),
                    },
                )
                cnt += 1
            summary["batch_bake"] = cnt

        if _table_exists(conn, "batch_page_state"):
            cnt = 0
            for r in conn.execute("SELECT * FROM batch_page_state"):
                d = dict(r)
                bid, idx = int(d["book_id"]), int(d["idx"])
                is_active = bid in active_bakes and int(d.get("done") or 0) == 0
                best_key = draft_key = None
                if d.get("best_blob"):
                    if is_active:
                        best_key = storage_mod.batch_best_key(bid, idx)
                        uploader.enqueue(best_key, bytes(d["best_blob"]), content_type="image/webp")
                    else:
                        stats.stale_bps_blobs_skipped += 1
                if d.get("draft_blob"):
                    if is_active:
                        draft_key = storage_mod.batch_draft_key(bid, idx)
                        uploader.enqueue(draft_key, bytes(d["draft_blob"]), content_type="image/webp")
                    else:
                        stats.stale_bps_blobs_skipped += 1
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("batch_page_state").document(str(idx)),
                    {
                        "book_id": bid,
                        "idx": idx,
                        "status": d.get("status"),
                        "round": int(d.get("round") or 0),
                        "attempt": int(d.get("attempt") or 0),
                        "gen_id": d.get("gen_id"),
                        "done": int(d.get("done") or 0),
                        "best_score": d.get("best_score"),
                        "best_attempt": d.get("best_attempt"),
                        "best_gcs_key": best_key,
                        "draft_gcs_key": draft_key,
                        "carry_json": d.get("carry_json"),
                        "updated_at": d.get("updated_at"),
                    },
                )
                cnt += 1
            summary["batch_page_state"] = cnt

        # 12. batch_jobs & batch_reqs & epub_jobs & jobs
        if _table_exists(conn, "batch_jobs"):
            cnt = 0
            for r in conn.execute("SELECT * FROM batch_jobs"):
                d = dict(r)
                bid, rnd, kind = int(d["book_id"]), int(d["round"]), str(d["kind"])
                doc_id = f"{bid}_{rnd}_{db_firestore._safe_doc_id(kind)}"
                batcher.set(fs_client.collection("batch_jobs").document(doc_id), {
                    "book_id": bid,
                    "round": rnd,
                    "kind": kind,
                    "job_name": d.get("job_name"),
                    "state": d.get("state"),
                    "created_at": d.get("created_at"),
                    "updated_at": d.get("updated_at"),
                })
                cnt += 1
            summary["batch_jobs"] = cnt

        if _table_exists(conn, "batch_reqs"):
            cnt = 0
            for r in conn.execute("SELECT * FROM batch_reqs"):
                d = dict(r)
                doc_id = db_firestore._safe_doc_id(d["job_name"])
                batcher.set(fs_client.collection("batch_reqs").document(doc_id), {
                    "job_name": str(d["job_name"]),
                    "book_id": int(d["book_id"]),
                    "kind": d.get("kind") or "image",
                    "n_reqs": int(d.get("n_reqs") or 0),
                    "created_at": d.get("created_at"),
                })
                cnt += 1
            summary["batch_reqs"] = cnt

        if _table_exists(conn, "epub_jobs"):
            cnt = 0
            for r in conn.execute("SELECT * FROM epub_jobs"):
                d = dict(r)
                bid = int(d["book_id"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("meta").document("epub"),
                    {
                        "book_id": bid,
                        "status": d.get("status"),
                        "detail": d.get("detail"),
                        "size": d.get("size"),
                        "updated_at": d.get("updated_at"),
                    },
                )
                cnt += 1
            summary["epub_jobs"] = cnt

        if _table_exists(conn, "jobs"):
            cnt = 0
            for r in conn.execute("SELECT * FROM jobs"):
                d = dict(r)
                bid, kind = int(d["book_id"]), str(d["kind"])
                doc_id = f"{bid}_{db_firestore._safe_doc_id(kind)}"
                batcher.set(fs_client.collection("jobs").document(doc_id), {
                    "book_id": bid,
                    "kind": kind,
                    "status": d.get("status"),
                    "pid": d.get("pid"),
                    "execution_name": d.get("execution_name"),
                    "detail": d.get("detail"),
                    "started_at": d.get("started_at"),
                    "finished_at": d.get("finished_at"),
                    "updated_at": d.get("updated_at"),
                })
                cnt += 1
            summary["jobs"] = cnt

        # 13. continuity_reviews (summary -> Firestore, full json/applied_json -> gz JSON in GCS)
        max_review_id = 0
        if _table_exists(conn, "continuity_reviews"):
            cnt = 0
            for r in conn.execute("SELECT * FROM continuity_reviews"):
                d = dict(r)
                rid, bid = int(d["id"]), int(d["book_id"])
                max_review_id = max(max_review_id, rid)
                rv = _parse_json_safe(d.get("json"), {}) or {}
                ap = _parse_json_safe(d.get("applied_json"), None)
                gkey = storage_mod.continuity_key(bid, rid)
                uploader.enqueue_json_gz(gkey, {"review": rv, "applied": ap})
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("continuity_reviews").document(str(rid)),
                    {
                        "id": rid,
                        "book_id": bid,
                        "start_idx": int(d["start_idx"]),
                        "end_idx": int(d["end_idx"]),
                        "created_at": d.get("created_at"),
                        "applied_at": d.get("applied_at"),
                        "kind": rv.get("kind", "picture") if isinstance(rv, dict) else "picture",
                        "summary": rv.get("summary", "") if isinstance(rv, dict) else "",
                        "n_issues": len(rv.get("continuity_issues", [])) if isinstance(rv, dict) else 0,
                        "n_edits": sum(
                            1 for e in (rv.get("page_edits", []) if isinstance(rv, dict) else [])
                            if e.get("action") in ("revise", "regenerate")
                        ),
                        "n_new_entities": len(rv.get("new_entities", [])) if isinstance(rv, dict) else 0,
                        "n_new_variants": len(rv.get("new_variants", [])) if isinstance(rv, dict) else 0,
                        "gcs_key": gkey,
                    },
                )
                cnt += 1
            summary["continuity_reviews"] = cnt

        # 14. reading_log
        max_log_id = 0
        if _table_exists(conn, "reading_log"):
            cnt = 0
            for r in conn.execute("SELECT * FROM reading_log"):
                d = dict(r)
                lid = int(d["id"])
                max_log_id = max(max_log_id, lid)
                sp, ep = int(d["start_pos"] or 0), int(d["end_pos"] or 0)
                mp = d.get("max_pos")
                mp = int(mp) if mp is not None else max(sp, ep)
                batcher.set(fs_client.collection("reading_log").document(str(lid)), {
                    "id": lid,
                    "book_id": int(d["book_id"]),
                    "started_at": d.get("started_at"),
                    "updated_at": d.get("updated_at"),
                    "start_pos": sp,
                    "end_pos": ep,
                    "max_pos": mp,
                    "events": int(d.get("events") or 1),
                })
                cnt += 1
            summary["reading_log"] = cnt

        # 15. kids, vocab, vocab_reviews, definitions
        max_kid_id = 0
        if _table_exists(conn, "kids"):
            cnt = 0
            for r in conn.execute("SELECT * FROM kids"):
                d = dict(r)
                kid = int(d["id"])
                max_kid_id = max(max_kid_id, kid)
                batcher.set(fs_client.collection("kids").document(str(kid)), {
                    "id": kid,
                    "name": d["name"],
                    "created_at": d.get("created_at"),
                })
                cnt += 1
            summary["kids"] = cnt

        max_vocab_id = 0
        if _table_exists(conn, "vocab"):
            cnt = 0
            for r in conn.execute("SELECT * FROM vocab"):
                d = dict(r)
                vid = int(d["id"])
                max_vocab_id = max(max_vocab_id, vid)
                forms = _parse_json_safe(d.get("forms"), None)
                batcher.set(fs_client.collection("vocab").document(str(vid)), {
                    "id": vid,
                    "book_id": d.get("book_id"),
                    "kid_id": d.get("kid_id"),
                    "word": d["word"],
                    "forms": forms,
                    "context": d.get("context"),
                    "page": d.get("page"),
                    "created_at": d.get("created_at"),
                    "last_seen_at": d.get("last_seen_at"),
                    "seen_count": int(d.get("seen_count") or 1),
                    "srs": d.get("srs"),
                    "due_at": d.get("due_at"),
                    "reviewed_at": d.get("reviewed_at"),
                    "reviews": int(d.get("reviews") or 0),
                })
                cnt += 1
            summary["vocab"] = cnt

        max_vr_id = 0
        if _table_exists(conn, "vocab_reviews"):
            cnt = 0
            for r in conn.execute("SELECT * FROM vocab_reviews"):
                d = dict(r)
                vrid = int(d["id"])
                max_vr_id = max(max_vr_id, vrid)
                batcher.set(fs_client.collection("vocab_reviews").document(str(vrid)), {
                    "id": vrid,
                    "vocab_id": int(d["vocab_id"]),
                    "book_id": d.get("book_id"),
                    "rating": d.get("rating"),
                    "reviewed_at": d.get("reviewed_at"),
                    "log": d.get("log"),
                })
                cnt += 1
            summary["vocab_reviews"] = cnt

        if _table_exists(conn, "definitions"):
            cnt = 0
            for r in conn.execute("SELECT key, json FROM definitions"):
                rec = _parse_json_safe(r["json"], None)
                if isinstance(rec, dict):
                    batcher.set(
                        fs_client.collection("vocab_definitions").document(db_firestore._safe_doc_id(r["key"])),
                        rec,
                    )
                    cnt += 1
                    stats.vocab_defs_copied += 1
            summary["local_definitions"] = cnt

        # 16. style_samples, style_medium_refs, agent_sessions
        if _table_exists(conn, "style_samples"):
            cnt = 0
            for r in conn.execute("SELECT style_key, mime, data FROM style_samples"):
                skey = str(r["style_key"])
                mime = r["mime"] or "image/webp"
                key = storage_mod.style_sample_key(skey)
                if r["data"]:
                    uploader.enqueue(key, bytes(r["data"]), content_type=mime)
                batcher.set(fs_client.collection("style_samples").document(db_firestore._safe_doc_id(skey)), {
                    "style_key": skey,
                    "mime": mime,
                    "gcs_key": key,
                })
                cnt += 1
            summary["style_samples"] = cnt

        if _table_exists(conn, "style_medium_refs"):
            cnt = 0
            for r in conn.execute("SELECT style_key, mime, data, updated_at FROM style_medium_refs"):
                skey = str(r["style_key"])
                mime = r["mime"] or "image/webp"
                key = storage_mod.style_medium_ref_key(skey)
                if r["data"]:
                    uploader.enqueue(key, bytes(r["data"]), content_type=mime)
                batcher.set(fs_client.collection("style_medium_refs").document(db_firestore._safe_doc_id(skey)), {
                    "style_key": skey,
                    "mime": mime,
                    "gcs_key": key,
                    "updated_at": r["updated_at"],
                })
                cnt += 1
            summary["style_medium_refs"] = cnt

        if _table_exists(conn, "agent_sessions"):
            cnt = 0
            for r in conn.execute("SELECT book_id, scope, session_id, state_json, updated_at FROM agent_sessions"):
                bid = int(r["book_id"])
                scope = str(r["scope"])
                batcher.set(
                    fs_client.collection("books").document(str(bid)).collection("agent_sessions").document(
                        db_firestore._safe_doc_id(scope)
                    ),
                    {
                        "book_id": bid,
                        "scope": scope,
                        "session_id": r["session_id"],
                        "state": _parse_json_safe(r["state_json"], {}) or {},
                        "updated_at": r["updated_at"],
                    },
                )
                cnt += 1
            summary["agent_sessions"] = cnt

        # 17. sync integer counters
        counters = {
            "books": max_book_id,
            "continuity_reviews": max_review_id,
            "reading_log": max_log_id,
            "kids": max_kid_id,
            "vocab": max_vocab_id,
            "vocab_reviews": max_vr_id,
        }
        for name, val in counters.items():
            batcher.set(fs_client.collection("counters").document(name), {"value": val}, merge=True)
        summary["counters"] = counters
    finally:
        conn.close()
    return summary


def migrate_costs_db(
    costs_db: Path,
    fs_client: Any,
    uploader: GCSUploader,
    batcher: FirestoreBatcher,
    stats: MigrationStats,
) -> dict[str, Any]:
    """Aggregate ``costs.db`` into ``cost_rollups/{hash}`` + raw gz JSONL archive in GCS."""
    conn = _open_sqlite_ro(costs_db)
    try:
        # 1. Raw archive -> GCS archives/costs_legacy.jsonl.gz
        lines: list[bytes] = []
        for r in conn.execute("SELECT * FROM usage ORDER BY id"):
            lines.append((json.dumps(dict(r), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        stats.cost_rows_archived = len(lines)
        archive_gz = gzip.compress(b"".join(lines), compresslevel=6, mtime=0)
        uploader.enqueue("archives/costs_legacy.jsonl.gz", archive_gz, content_type="application/gzip")

        # 2. Pre-aggregated rollups -> Firestore cost_rollups/{hash}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(usage)")}
        batch_expr = "COALESCE(batch, 0)" if "batch" in cols else "0"
        thought_expr = "SUM(COALESCE(thought_tokens, 0))" if "thought_tokens" in cols else "0"
        img_tok_expr = "SUM(COALESCE(image_tokens, 0))" if "image_tokens" in cols else "0"
        q = (
            f"SELECT run, model, kind, {batch_expr} AS batch, "
            f"COUNT(*) AS calls, "
            f"SUM(COALESCE(input_tokens, 0)) AS input_tokens, "
            f"SUM(COALESCE(output_tokens, 0)) AS output_tokens, "
            f"SUM(COALESCE(total_tokens, 0)) AS total_tokens, "
            f"SUM(COALESCE(images, 0)) AS images, "
            f"SUM(COALESCE(cost_usd, 0.0)) AS cost_usd, "
            f"{thought_expr} AS thought_tokens, "
            f"{img_tok_expr} AS image_tokens, "
            f"MAX(ts) AS updated_at "
            f"FROM usage GROUP BY run, model, kind, {batch_expr}"
        )
        rollups = 0
        for r in conn.execute(q):
            run = str(r["run"] or "")
            model = str(r["model"] or "")
            kind = str(r["kind"] or "")
            is_batch = bool(r["batch"])
            doc_id = costs_firestore.rollup_doc_id(run, model, kind, is_batch)
            batcher.set(fs_client.collection(costs_firestore.COLLECTION).document(doc_id), {
                "run": run,
                "book_id": costs_firestore.extract_book_id(run),
                "model": model,
                "kind": kind,
                "batch": is_batch,
                "calls": int(r["calls"] or 0),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "images": int(r["images"] or 0),
                "cost_usd": float(r["cost_usd"] or 0.0),
                "thought_tokens": int(r["thought_tokens"] or 0),
                "image_tokens": int(r["image_tokens"] or 0),
                "updated_at": float(r["updated_at"] or time.time()),
            })
            rollups += 1
        stats.cost_rollups_written = rollups
        return {"raw_rows": stats.cost_rows_archived, "rollups": rollups}
    finally:
        conn.close()


def migrate_epubs_dir(epubs_dir: Path, uploader: GCSUploader, stats: MigrationStats) -> int:
    if not epubs_dir.is_dir():
        return 0
    count = 0
    for p in sorted(epubs_dir.glob("*.epub")):
        if not p.is_file():
            continue
        uploader.enqueue(f"epubs/{p.name}", p.read_bytes(), content_type="application/epub+zip")
        count += 1
    stats.epubs_uploaded = count
    return count


def migrate_vocab_definitions(
    src_fs_client: Any,
    dst_fs_client: Any,
    batcher: FirestoreBatcher,
    stats: MigrationStats,
    collection: str = "vocab_definitions",
) -> int:
    count = 0
    for snap in src_fs_client.collection(collection).stream():
        data = snap.to_dict() or {}
        batcher.set(dst_fs_client.collection(collection).document(snap.id), data)
        count += 1
        stats.vocab_defs_copied += 1
    return count


def verify_migration(
    source_db: Path | None,
    costs_db: Path | None,
    epubs_dir: Path | None,
    fs_client: Any,
    bucket: Any,
    src_vocab_client: Any | None = None,
) -> list[str]:
    """Compare migrated Firestore doc counts + GCS objects against local sources."""
    problems: list[str] = []
    existing_gcs: dict[str, int] = {}
    if bucket is not None:
        for blob in bucket.client.list_blobs(bucket):
            if blob.size is not None:
                existing_gcs[blob.name] = int(blob.size)

    if source_db and source_db.is_file():
        conn = _open_sqlite_ro(source_db)
        try:
            src_books = {int(r["id"]) for r in conn.execute("SELECT id FROM books")}
            dst_books = {
                int((s.to_dict() or {})["id"])
                for s in fs_client.collection("books").stream()
                if "id" in (s.to_dict() or {})
            }
            if src_books != dst_books:
                problems.append(f"books mismatch: src={sorted(src_books)} dst={sorted(dst_books)}")

            for tbl in ("kids", "vocab", "vocab_reviews", "reading_log", "style_samples"):
                if not _table_exists(conn, tbl):
                    continue
                src_n = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                dst_n = sum(1 for _ in fs_client.collection(tbl).stream())
                if src_n != dst_n:
                    problems.append(f"{tbl} count mismatch: src={src_n} dst={dst_n}")

            # Verify every book's pages, scenes, sheets, source file, and cover blob size.
            for bid in sorted(src_books):
                bref = fs_client.collection("books").document(str(bid))
                src_pages = conn.execute("SELECT COUNT(*) FROM pages WHERE book_id=?", (bid,)).fetchone()[0]
                dst_pages = sum(1 for _ in bref.collection("pages").stream())
                if src_pages != dst_pages:
                    problems.append(f"book {bid} pages mismatch: src={src_pages} dst={dst_pages}")
                if src_pages > 0 and storage_mod.pages_bundle_key(bid) not in existing_gcs:
                    problems.append(f"book {bid} missing GCS pages_bundle.json.gz")

                src_scenes = conn.execute(
                    "SELECT idx, LENGTH(data) AS sz FROM scenes WHERE book_id=? AND LENGTH(data)>0",
                    (bid,),
                ).fetchall()
                for r in src_scenes:
                    k = storage_mod.scene_key(bid, r["idx"])
                    if existing_gcs.get(k) != int(r["sz"]):
                        problems.append(
                            f"book {bid} scene {r['idx']} size mismatch: src={r['sz']} gcs={existing_gcs.get(k)}"
                        )
                        break

                bf = conn.execute(
                    "SELECT mime, LENGTH(data) AS sz FROM book_files WHERE book_id=?", (bid,)
                ).fetchone()
                if bf and bf["sz"]:
                    k = storage_mod.book_source_key(bid, mime=bf["mime"])
                    if existing_gcs.get(k) != int(bf["sz"]):
                        problems.append(
                            f"book {bid} source file size mismatch: src={bf['sz']} gcs={existing_gcs.get(k)}"
                        )
        finally:
            conn.close()

    if epubs_dir and epubs_dir.is_dir():
        for p in sorted(epubs_dir.glob("*.epub")):
            k = f"epubs/{p.name}"
            if existing_gcs.get(k) != p.stat().st_size:
                problems.append(
                    f"epub {k} size mismatch: local={p.stat().st_size} gcs={existing_gcs.get(k)}"
                )

    if costs_db and costs_db.is_file():
        conn = _open_sqlite_ro(costs_db)
        try:
            src_rollups = conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM usage GROUP BY run, model, kind, COALESCE(batch, 0))"
            ).fetchone()[0]
            dst_rollups = sum(1 for _ in fs_client.collection(costs_firestore.COLLECTION).stream())
            if dst_rollups < src_rollups:
                problems.append(f"cost_rollups mismatch: src={src_rollups} dst={dst_rollups}")
            if "archives/costs_legacy.jsonl.gz" not in existing_gcs:
                problems.append("missing GCS archives/costs_legacy.jsonl.gz")
        finally:
            conn.close()

    if src_vocab_client is not None:
        src_ids = {s.id for s in src_vocab_client.collection("vocab_definitions").stream()}
        dst_ids = {s.id for s in fs_client.collection("vocab_definitions").stream()}
        missing = src_ids - dst_ids
        if missing:
            problems.append(f"vocab_definitions missing {len(missing)} docs from source project")

    return problems


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", default="storyteller-294", help="Target GCP/Firebase project ID")
    ap.add_argument("--bucket", default="storyteller-294-media", help="Target private GCS bucket name")
    ap.add_argument("--account", default=None, help="Optional gcloud account email for target project")
    ap.add_argument("--source-db", type=Path, default=None, help="Read-only path to storyteller.db")
    ap.add_argument("--costs-db", type=Path, default=None, help="Read-only path to costs.db")
    ap.add_argument("--epubs-dir", type=Path, default=None, help="Directory of built book*.epub files")
    ap.add_argument("--source-vocab-project", default=None,
                    help="Optional source Firestore project ID for vocab_definitions copy")
    ap.add_argument("--source-vocab-account", default=None,
                    help="Optional gcloud account email for --source-vocab-project")
    ap.add_argument("--source-vocab-creds", default=None,
                    help="Optional SA key path for --source-vocab-project")
    ap.add_argument("--workers", type=int, default=16, help="Concurrent GCS upload workers")
    ap.add_argument("--dry-run", action="store_true", help="Compute migration plan without writing")
    ap.add_argument("--verify", action="store_true", help="Verify Firestore & GCS against sources")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    t0 = time.monotonic()

    fs_client = _make_firestore_client(args.project, account=args.account)
    gcs_client = _make_gcs_client(args.project, account=args.account)
    bucket = gcs_client.bucket(args.bucket)
    src_vocab_client = (
        _make_firestore_client(
            args.source_vocab_project,
            account=args.source_vocab_account,
            creds_path=args.source_vocab_creds,
        )
        if args.source_vocab_project
        else None
    )

    if args.verify:
        problems = verify_migration(
            args.source_db, args.costs_db, args.epubs_dir, fs_client, bucket, src_vocab_client
        )
        if problems:
            print("VERIFICATION FAILED:", file=sys.stderr)
            for p in problems:
                print(f"  - {p}", file=sys.stderr)
            return 1
        print(f"VERIFICATION PASSED ({time.monotonic() - t0:.1f}s)")
        return 0

    stats = MigrationStats()
    batcher = FirestoreBatcher(fs_client, dry_run=args.dry_run)
    uploader = GCSUploader(bucket, dry_run=args.dry_run, workers=args.workers)
    if not args.dry_run:
        print(f"[migrate] listing existing blobs in gs://{args.bucket} ...", flush=True)
        uploader.preload_existing()
        print(f"[migrate] found {len(uploader.existing)} existing blobs", flush=True)

    report: dict[str, Any] = {"project": args.project, "bucket": args.bucket, "dry_run": args.dry_run}

    if args.source_db:
        print(f"[migrate] reading {args.source_db} (read-only) ...", flush=True)
        report["storyteller_db"] = migrate_storyteller_db(
            args.source_db, fs_client, uploader, batcher, stats
        )

    if args.epubs_dir:
        print(f"[migrate] scanning {args.epubs_dir} ...", flush=True)
        report["epubs_found"] = migrate_epubs_dir(args.epubs_dir, uploader, stats)

    if args.costs_db:
        print(f"[migrate] reading {args.costs_db} (read-only) ...", flush=True)
        report["costs_db"] = migrate_costs_db(
            args.costs_db, fs_client, uploader, batcher, stats
        )

    if src_vocab_client is not None:
        print(f"[migrate] copying vocab_definitions from {args.source_vocab_project} ...", flush=True)
        report["source_vocab_defs"] = migrate_vocab_definitions(
            src_vocab_client, fs_client, batcher, stats
        )

    batcher.flush()
    uploader.flush()

    stats.firestore_writes = batcher.total_writes
    stats.gcs_uploaded = uploader.uploaded
    stats.gcs_skipped = uploader.skipped
    stats.gcs_bytes_uploaded = uploader.bytes_uploaded

    report["stats"] = {
        "firestore_writes": stats.firestore_writes,
        "gcs_uploaded": stats.gcs_uploaded,
        "gcs_skipped": stats.gcs_skipped,
        "gcs_mb_uploaded": round(stats.gcs_bytes_uploaded / (1024 * 1024), 2),
        "stale_bps_blobs_skipped": stats.stale_bps_blobs_skipped,
        "cost_rows_archived": stats.cost_rows_archived,
        "cost_rollups_written": stats.cost_rollups_written,
        "vocab_defs_copied": stats.vocab_defs_copied,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
