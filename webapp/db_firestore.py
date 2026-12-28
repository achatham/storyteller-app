"""Firestore + GCS backend for Storyteller (``STORY_BACKEND=firestore``).

Design goals:
  * 100% API parity with the SQLite implementation in ``webapp/db.py``.
  * Zero composite Firestore indexes required: every query uses document lookup,
    single-field equality, or streaming a small collection/subcollection.
  * Hot metadata stays tiny in Firestore (<6% of the 1 GiB Free Tier); all binary
    BLOBs (WebP art, uploaded source EPUB/PDF, built EPUBs) and bulky cold debug
    JSON (``scene_attempts``/``sheet_attempts`` prompts & critiques,
    ``continuity_reviews`` full payloads) live in GCS (gzipped for JSON).
  * Fast-path reader cache: ``books/{id}/pages_bundle.json.gz`` in GCS serves
    ``get_pages(book_id)`` in 0 Firestore reads once built.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from typing import Any

from . import storage as storage_mod

IN_PROGRESS = (
    "queued",
    "extracting",
    "registry",
    "roster",
    "segmenting",
    "roster_check",
    "processing",
    "warming",
)
SESSION_GAP = 30 * 60

_BOOK_SUBCOLLECTIONS = (
    "meta",
    "chapters",
    "pages",
    "sheets",
    "scenes",
    "scene_gens",
    "scene_attempts",
    "sheet_gens",
    "sheet_attempts",
    "batch_page_state",
    "continuity_reviews",
    "agent_sessions",
)


def _safe_doc_id(raw: Any) -> str:
    """Encode an arbitrary string into a valid Firestore document ID (no '/')."""
    s = urllib.parse.quote(str(raw or ""), safe="-_.~:")
    if not s or s in (".", ".."):
        return "_default"
    return s


def _critique_issues(blob: Any) -> list:
    if not blob:
        return []
    if isinstance(blob, dict):
        return list(blob.get("issues") or [])
    try:
        return list((json.loads(blob) or {}).get("issues") or [])
    except (ValueError, TypeError, AttributeError):
        return []


def _parse_critique(blob: Any) -> dict | None:
    if not blob:
        return None
    if isinstance(blob, dict):
        return blob
    try:
        val = json.loads(blob)
        return val if isinstance(val, dict) else None
    except (ValueError, TypeError):
        return None


def _add_forms(have: Any, more: list[str]) -> list[str]:
    if isinstance(have, str):
        out = list(json.loads(have or "null") or [])
    elif isinstance(have, list):
        out = list(have)
    else:
        out = []
    for f in more:
        if f and f not in out:
            out.append(f)
    return out


class FirestoreStore:
    """Full Storyteller persistence layer backed by Firestore + BaseStorage (GCS)."""

    def __init__(
        self,
        client: Any | None = None,
        store: storage_mod.BaseStorage | None = None,
    ):
        self._client = client
        self._store = store
        self._lock = threading.Lock()

    @property
    def client(self):
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                from google.cloud import firestore

                project = (
                    os.environ.get("GOOGLE_CLOUD_PROJECT")
                    or os.environ.get("FIREBASE_PROJECT_ID")
                    or None
                )
                database = os.environ.get("STORY_FIRESTORE_DATABASE", "(default)")
                self._client = firestore.Client(project=project, database=database)
        return self._client

    @property
    def storage(self) -> storage_mod.BaseStorage:
        return self._store if self._store is not None else storage_mod.get_storage()

    def _book_ref(self, book_id: int):
        return self.client.collection("books").document(str(int(book_id)))

    def _next_id(self, counter_name: str) -> int:
        """Atomically allocate the next positive integer ID for `counter_name`."""
        ref = self.client.collection("counters").document(counter_name)

        # Real Firestore clients expose transaction(); custom test mocks may also implement it.
        if hasattr(self.client, "transaction"):
            try:
                from google.cloud import firestore as _fs

                tx = self.client.transaction()

                @_fs.transactional
                def _inc(transaction):
                    snap = ref.get(transaction=transaction)
                    cur = int((snap.to_dict() or {}).get("value") or 0) if snap.exists else 0
                    nxt = cur + 1
                    transaction.set(ref, {"value": nxt}, merge=True)
                    return nxt

                return int(_inc(tx))
            except TypeError:
                pass

        with self._lock:
            snap = ref.get()
            cur = int((snap.to_dict() or {}).get("value") or 0) if snap.exists else 0
            nxt = cur + 1
            ref.set({"value": nxt}, merge=True)
            return nxt

    def _delete_collection(self, col_ref, batch_size: int = 200) -> int:
        deleted = 0
        docs = list(col_ref.stream())
        for i in range(0, len(docs), batch_size):
            chunk = docs[i : i + batch_size]
            if hasattr(self.client, "batch"):
                batch = self.client.batch()
                for d in chunk:
                    batch.delete(d.reference)
                batch.commit()
            else:
                for d in chunk:
                    d.reference.delete()
            deleted += len(chunk)
        return deleted

    def _where_eq(self, col_ref, field: str, value: Any):
        from google.cloud.firestore_v1.base_query import FieldFilter

        return col_ref.where(filter=FieldFilter(field, "==", value))

    def _invalidate_pages_bundle(self, book_id: int):
        try:
            self.storage.delete(storage_mod.pages_bundle_key(book_id))
        except Exception:  # noqa: BLE001 -- cache invalidation is best-effort
            pass

    def _adjust_scene_counts(self, book_id: int, old_status: str | None, new_status: str | None):
        if old_status == new_status:
            return
        ref = self._book_ref(book_id)
        snap = ref.get()
        if not snap.exists:
            return
        d = snap.to_dict() or {}
        counts = dict(d.get("scene_counts") or {})
        if old_status:
            nv = max(0, int(counts.get(old_status) or 0) - 1)
            if nv:
                counts[old_status] = nv
            else:
                counts.pop(old_status, None)
        if new_status:
            counts[new_status] = int(counts.get(new_status) or 0) + 1
        ref.set({"scene_counts": counts}, merge=True)

    # ---------------- lifecycle ----------------

    def init(self):
        return None

    def database_stats(self) -> dict:
        return {
            "backend": "firestore",
            "storage": storage_mod.storage_mode(),
            "bucket": storage_mod.gcs_bucket_name() if storage_mod.is_gcs() else None,
            "path": "firestore:(default)",
            "bytes": 0,
        }

    # ---------------- books ----------------

    def create_book(self, title, author, filename, style, words_per_page, mime, data) -> int:
        bid = self._next_id("books")
        now = time.time()
        src_key = storage_mod.book_source_key(bid, mime=mime, filename=filename)
        self.storage.put_bytes(src_key, bytes(data), content_type=mime or "application/octet-stream")
        self._book_ref(bid).set({
            "id": bid,
            "title": title,
            "author": author,
            "filename": filename,
            "style": style,
            "words_per_page": int(words_per_page),
            "age": None,
            "status": "queued",
            "detail": "queued for processing",
            "num_pages": 0,
            "seg_ver": 0,
            "illustration_mode": "lazy",
            "kid_id": None,
            "created_at": now,
            "source_mime": mime,
            "source_gcs_key": src_key,
            "has_cover": False,
            "cover_meta": None,
            "progress_position": None,
            "progress_updated_at": None,
            "scene_counts": {},
        })
        return bid

    def set_status(self, book_id, status, detail=None):
        self._book_ref(book_id).set({"status": status, "detail": detail}, merge=True)

    def set_num_pages(self, book_id, n):
        self._book_ref(book_id).set({"num_pages": int(n)}, merge=True)

    def fill_metadata(self, book_id, title=None, author=None, force=False) -> dict:
        changed = {}
        ref = self._book_ref(book_id)
        snap = ref.get()
        if not snap.exists:
            return changed
        r = snap.to_dict() or {}
        title_s = (title or "").strip()
        author_s = (author or "").strip()
        if title_s and (force or not (r.get("title") or "").strip()) and title_s != r.get("title"):
            changed["title"] = title_s
        if author_s and (force or not (r.get("author") or "").strip()) and author_s != r.get("author"):
            changed["author"] = author_s
        if changed:
            ref.set(changed, merge=True)
        return changed

    def _normalize_book(self, d: dict[str, Any]) -> dict[str, Any]:
        scene_counts = d.get("scene_counts")
        scenes_done = int(scene_counts.get("done") or 0) if isinstance(scene_counts, dict) else None
        return {
            "id": int(d["id"]),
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
            "has_cover": bool(d.get("has_cover")),
            "position": int(d.get("progress_position") or 0),
            "position_at": float(d.get("progress_updated_at") or 0.0),
            "scenes_done": scenes_done,
        }

    def get_book(self, book_id) -> dict | None:
        snap = self._book_ref(book_id).get()
        if not snap.exists:
            return None
        return self._normalize_book(snap.to_dict() or {})

    def list_books(self) -> list[dict]:
        rows = []
        for snap in self.client.collection("books").stream():
            d = snap.to_dict() or {}
            if "id" not in d:
                continue
            row = self._normalize_book(d)
            row["position"] = int(d.get("progress_position") or 0)
            row["read_at"] = d.get("progress_updated_at")
            rows.append(row)
        rows.sort(
            key=lambda b: (
                float(b["read_at"] if b["read_at"] is not None else (b["created_at"] or 0.0)),
                int(b["id"]),
            ),
            reverse=True,
        )
        return rows

    # ---------------- durable worker jobs ----------------

    def job_start(self, book_id, kind, pid=None, execution_name=None):
        now = time.time()
        doc_id = f"{int(book_id)}_{_safe_doc_id(kind)}"
        self.client.collection("jobs").document(doc_id).set({
            "book_id": int(book_id),
            "kind": str(kind),
            "status": "running",
            "pid": pid,
            "execution_name": execution_name,
            "detail": None,
            "started_at": now,
            "finished_at": None,
            "updated_at": now,
        })

    def job_finish(self, book_id, kind, status="done", detail=None):
        if status not in ("done", "failed", "cancelled", "interrupted"):
            raise ValueError(f"invalid job status: {status}")
        now = time.time()
        doc_id = f"{int(book_id)}_{_safe_doc_id(kind)}"
        ref = self.client.collection("jobs").document(doc_id)
        if ref.get().exists:
            ref.set(
                {"status": status, "detail": detail, "finished_at": now, "updated_at": now},
                merge=True,
            )

    def jobs_for_book(self, book_id) -> list[dict]:
        out = [
            snap.to_dict()
            for snap in self._where_eq(self.client.collection("jobs"), "book_id", int(book_id)).stream()
        ]
        out.sort(key=lambda j: float(j.get("started_at") or 0.0), reverse=True)
        return out

    def interrupt_running_jobs(self) -> int:
        """Mark local-only running jobs interrupted. Cloud Run Job executions
        (which have a non-empty `execution_name`) outlive API restarts and stay running."""
        now = time.time()
        n = 0
        for snap in self._where_eq(self.client.collection("jobs"), "status", "running").stream():
            d = snap.to_dict() or {}
            if d.get("execution_name"):
                continue
            snap.reference.set(
                {
                    "status": "interrupted",
                    "detail": "server restarted",
                    "finished_at": now,
                    "updated_at": now,
                },
                merge=True,
            )
            n += 1
        return n

    def delete_book(self, book_id):
        bid = int(book_id)
        # Vocab semantics: unassigned words for this book are deleted; kid-assigned words keep book_id=None.
        for snap in self._where_eq(self.client.collection("vocab"), "book_id", bid).stream():
            d = snap.to_dict() or {}
            if d.get("kid_id") is None:
                vid = int(d["id"])
                for rsnap in self._where_eq(self.client.collection("vocab_reviews"), "vocab_id", vid).stream():
                    rsnap.reference.delete()
                snap.reference.delete()
            else:
                snap.reference.set({"book_id": None}, merge=True)

        # Delete top-level records scoped to this book.
        for col_name in ("jobs", "batch_jobs", "batch_reqs", "reading_log"):
            for snap in self._where_eq(self.client.collection(col_name), "book_id", bid).stream():
                snap.reference.delete()

        # Delete book subcollections and book document.
        bref = self._book_ref(bid)
        for sub in _BOOK_SUBCOLLECTIONS:
            self._delete_collection(bref.collection(sub))
        bref.delete()

        # Delete GCS artifacts for this book.
        self.storage.delete_prefix(f"books/{bid}/")
        self.storage.delete(storage_mod.epub_key(bid))
        self.storage.delete_prefix(storage_mod.agent_session_prefix(bid))

    def books_in_progress(self) -> list[int]:
        out = []
        for snap in self.client.collection("books").stream():
            d = snap.to_dict() or {}
            if d.get("status") in IN_PROGRESS and "id" in d:
                out.append(int(d["id"]))
        out.sort()
        return out

    def clear_segmentation(self, book_id):
        bid = int(book_id)
        bref = self._book_ref(bid)
        for sub in ("pages", "chapters", "scenes"):
            self._delete_collection(bref.collection(sub))
        self.storage.delete_prefix(f"books/{bid}/scenes/")
        self._invalidate_pages_bundle(bid)
        snap = bref.get()
        cur_ver = int((snap.to_dict() or {}).get("seg_ver") or 0) if snap.exists else 0
        bref.set({"seg_ver": cur_ver + 1, "scene_counts": {}}, merge=True)

    def get_book_file(self, book_id) -> tuple[str, bytes] | None:
        bid = int(book_id)
        snap = self._book_ref(bid).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        mime = d.get("source_mime") or "application/epub+zip"
        key = d.get("source_gcs_key") or storage_mod.book_source_key(bid, mime=mime, filename=d.get("filename"))
        data = self.storage.get_bytes(key)
        if data is None and key != f"books/{bid}/source.epub":
            data = self.storage.get_bytes(f"books/{bid}/source.epub")
        if data is None:
            return None
        return (mime, data)

    # ---------------- registry ----------------

    def save_registry(self, book_id, registry: dict):
        self._book_ref(book_id).collection("meta").document("registry").set(
            {"json": json.dumps(registry, ensure_ascii=False)}
        )

    def get_registry(self, book_id) -> dict:
        snap = self._book_ref(book_id).collection("meta").document("registry").get()
        if not snap.exists:
            return {"entities": []}
        raw = (snap.to_dict() or {}).get("json")
        return json.loads(raw) if raw else {"entities": []}

    # ---------------- chapters + pages ----------------

    def add_chapter(self, book_id, idx, title, first_page, cast):
        self._book_ref(book_id).collection("chapters").document(str(int(idx))).set({
            "book_id": int(book_id),
            "idx": int(idx),
            "title": title,
            "first_page": int(first_page),
            "cast_json": json.dumps(cast, ensure_ascii=False),
        })

    def get_chapters(self, book_id) -> list[dict]:
        rows = []
        for snap in self._book_ref(book_id).collection("chapters").stream():
            d = snap.to_dict() or {}
            rows.append({
                "idx": int(d["idx"]),
                "title": d.get("title"),
                "first_page": d.get("first_page"),
            })
        rows.sort(key=lambda r: r["idx"])
        return rows

    def get_chapter_cast(self, book_id, chapter_idx) -> list[dict]:
        snap = self._book_ref(book_id).collection("chapters").document(str(int(chapter_idx))).get()
        if not snap.exists:
            return []
        raw = (snap.to_dict() or {}).get("cast_json")
        return json.loads(raw) if raw else []

    def add_page(self, book_id, idx, chapter_idx, title, read_text, setting, brief, cast,
                 image_anchor=None):
        self._book_ref(book_id).collection("pages").document(str(int(idx))).set({
            "book_id": int(book_id),
            "idx": int(idx),
            "chapter_idx": int(chapter_idx),
            "title": title,
            "read_text": read_text,
            "setting": setting,
            "brief": brief,
            "cast_json": json.dumps(cast, ensure_ascii=False),
            "image_anchor": image_anchor,
        })
        self._invalidate_pages_bundle(book_id)

    def update_page_text(self, book_id, idx, read_text):
        self._book_ref(book_id).collection("pages").document(str(int(idx))).set(
            {"read_text": read_text}, merge=True
        )
        self._invalidate_pages_bundle(book_id)

    def _all_page_docs(self, book_id) -> list[dict]:
        rows = [snap.to_dict() or {} for snap in self._book_ref(book_id).collection("pages").stream()]
        rows = [r for r in rows if "idx" in r]
        rows.sort(key=lambda r: int(r["idx"]))
        return rows

    def rebuild_pages_bundle(self, book_id) -> list[dict]:
        """Materialize ``books/{id}/pages_bundle.json.gz`` in GCS for 0-read reader loads."""
        rows = self._all_page_docs(book_id)
        bundle = [
            {
                "idx": int(r["idx"]),
                "chapter_idx": int(r["chapter_idx"]),
                "title": r.get("title"),
                "read_text": r.get("read_text"),
                "image_anchor": r.get("image_anchor"),
            }
            for r in rows
        ]
        try:
            self.storage.put_json_gz(storage_mod.pages_bundle_key(book_id), bundle)
        except Exception:  # noqa: BLE001 -- cache write is best-effort
            pass
        return bundle

    def get_pages(self, book_id) -> list[dict]:
        cached = None
        try:
            cached = self.storage.get_json_gz(storage_mod.pages_bundle_key(book_id))
        except Exception:  # noqa: BLE001
            cached = None
        if isinstance(cached, list):
            return cached
        return self.rebuild_pages_bundle(book_id)

    def search_pages_raw(self, book_id) -> list[dict]:
        return self._all_page_docs(book_id)

    def page_casts(self, book_id) -> list[tuple[int, list[dict]]]:
        return [
            (int(r["idx"]), json.loads(r["cast_json"]) if r.get("cast_json") else [])
            for r in self._all_page_docs(book_id)
        ]

    def page_briefs(self, book_id, limit: int = 6, skip_blank: bool = True) -> list[str]:
        out = []
        for r in self._all_page_docs(book_id):
            brief = r.get("brief")
            if skip_blank and not brief:
                continue
            out.append(brief)
            if len(out) >= limit:
                break
        return out

    def variant_usage(self, book_id) -> dict:
        out: dict = {}
        for r in self._all_page_docs(book_id):
            idx = int(r["idx"])
            for m in json.loads(r.get("cast_json") or "[]"):
                eid = m.get("entity_id")
                if not eid:
                    continue
                rec = out.setdefault((eid, m.get("variant_id") or "default"), {"pages": 0, "first": idx})
                rec["pages"] += 1
                rec["first"] = min(rec["first"], idx)
        return out

    def update_page_plan(self, book_id, idx, brief=None, setting=None, cast=None):
        upd = {}
        if brief is not None:
            upd["brief"] = brief
        if setting is not None:
            upd["setting"] = setting
        if cast is not None:
            upd["cast_json"] = json.dumps(cast, ensure_ascii=False)
        if upd:
            self._book_ref(book_id).collection("pages").document(str(int(idx))).set(upd, merge=True)

    def update_page_brief(self, book_id: int, idx: int, brief: str):
        self.update_page_plan(book_id, idx, brief=brief)

    def get_page(self, book_id, idx) -> dict | None:
        snap = self._book_ref(book_id).collection("pages").document(str(int(idx))).get()
        return snap.to_dict() if snap.exists else None

    def set_page_cast(self, book_id, idx: int, cast: list[dict]):
        self._book_ref(book_id).collection("pages").document(str(int(idx))).set(
            {"cast_json": json.dumps(cast)}, merge=True
        )

    def swap_page_variant(self, book_id, entity_id: str, from_variant: str,
                          to_variant: str, pages: set[int] | None = None) -> list[int]:
        changed = []
        for r in self._all_page_docs(book_id):
            idx = int(r["idx"])
            if pages is not None and idx not in pages:
                continue
            raw = r.get("cast_json")
            if not raw:
                continue
            cast = json.loads(raw)
            dirty = False
            for item in cast:
                if item.get("entity_id") == entity_id and item.get("variant_id") == from_variant:
                    item["variant_id"] = to_variant
                    dirty = True
            if dirty:
                self.set_page_cast(book_id, idx, cast)
                changed.append(idx)
        return changed

    # ---------------- sheets ----------------

    def _sheet_doc_id(self, entity_id: str, variant_id: str) -> str:
        return f"{_safe_doc_id(entity_id)}__{_safe_doc_id(variant_id)}"

    def save_sheet(self, book_id, entity_id, variant_id, data, mime="image/webp"):
        key = storage_mod.sheet_key(book_id, entity_id, variant_id)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        self._book_ref(book_id).collection("sheets").document(
            self._sheet_doc_id(entity_id, variant_id)
        ).set({
            "book_id": int(book_id),
            "entity_id": str(entity_id),
            "variant_id": str(variant_id),
            "mime": mime,
            "gcs_key": key,
            "bytes": len(data),
        })

    def get_sheet(self, book_id, entity_id, variant_id) -> bytes | None:
        snap = self._book_ref(book_id).collection("sheets").document(
            self._sheet_doc_id(entity_id, variant_id)
        ).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        key = d.get("gcs_key") or storage_mod.sheet_key(book_id, entity_id, variant_id)
        return self.storage.get_bytes(key)

    def get_any_sheet(self, book_id, entity_id, exclude_variant_id=None) -> bytes | None:
        col = self._book_ref(book_id).collection("sheets")
        for snap in self._where_eq(col, "entity_id", str(entity_id)).stream():
            d = snap.to_dict() or {}
            vid = str(d.get("variant_id") or "")
            if vid.startswith("__"):
                continue
            if exclude_variant_id is not None and vid == exclude_variant_id:
                continue
            key = d.get("gcs_key") or storage_mod.sheet_key(book_id, entity_id, vid)
            data = self.storage.get_bytes(key)
            if data:
                return data
        return None

    def list_sheets(self, book_id) -> list:
        out = []
        for snap in self._book_ref(book_id).collection("sheets").stream():
            d = snap.to_dict() or {}
            if (d.get("bytes") or 0) > 0 or d.get("gcs_key"):
                out.append((d["entity_id"], d["variant_id"]))
        return out

    def has_sheet(self, book_id, entity_id, variant_id) -> bool:
        return self._book_ref(book_id).collection("sheets").document(
            self._sheet_doc_id(entity_id, variant_id)
        ).get().exists

    def delete_sheet(self, book_id, entity_id, variant_id):
        ref = self._book_ref(book_id).collection("sheets").document(
            self._sheet_doc_id(entity_id, variant_id)
        )
        snap = ref.get()
        key = (snap.to_dict() or {}).get("gcs_key") if snap.exists else None
        ref.delete()
        self.storage.delete(key or storage_mod.sheet_key(book_id, entity_id, variant_id))

    # ---------------- scenes ----------------

    def iter_scene_blobs(self, book_id) -> list:
        out = []
        snaps = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scenes").stream()]
        snaps.sort(key=lambda d: int(d.get("idx", 0)))
        for d in snaps:
            if not d.get("has_data"):
                continue
            key = d.get("gcs_key") or storage_mod.scene_key(book_id, d["idx"])
            data = self.storage.get_bytes(key)
            if data:
                out.append((int(d["idx"]), data))
        return out

    def update_scene_blob(self, book_id, idx, data, mime="image/webp"):
        key = storage_mod.scene_key(book_id, idx)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        self._book_ref(book_id).collection("scenes").document(str(int(idx))).set(
            {"mime": mime, "gcs_key": key, "has_data": True, "bytes": len(data)},
            merge=True,
        )

    def scene_row(self, book_id, idx) -> dict | None:
        snap = self._book_ref(book_id).collection("scenes").document(str(int(idx))).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        return {"status": d.get("status"), "score": d.get("score"), "detail": d.get("detail")}

    def scene_status(self, book_id, idx) -> str | None:
        r = self.scene_row(book_id, idx)
        return r["status"] if r else None

    def scene_score(self, book_id, idx):
        r = self.scene_row(book_id, idx)
        return r["score"] if r else None

    def scene_data(self, book_id, idx) -> bytes | None:
        snap = self._book_ref(book_id).collection("scenes").document(str(int(idx))).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        if d.get("status") != "done" or not d.get("has_data"):
            return None
        key = d.get("gcs_key") or storage_mod.scene_key(book_id, idx)
        return self.storage.get_bytes(key)

    def delete_scene(self, book_id, idx):
        ref = self._book_ref(book_id).collection("scenes").document(str(int(idx)))
        snap = ref.get()
        old_status = (snap.to_dict() or {}).get("status") if snap.exists else None
        key = (snap.to_dict() or {}).get("gcs_key") if snap.exists else None
        ref.delete()
        self.storage.delete(key or storage_mod.scene_key(book_id, idx))
        if old_status:
            self._adjust_scene_counts(book_id, old_status, None)

    def scene_set_status(self, book_id, idx, status, detail=None):
        ref = self._book_ref(book_id).collection("scenes").document(str(int(idx)))
        snap = ref.get()
        old_status = (snap.to_dict() or {}).get("status") if snap.exists else None
        ref.set(
            {
                "book_id": int(book_id),
                "idx": int(idx),
                "status": status,
                "detail": detail,
                "updated_at": time.time(),
            },
            merge=True,
        )
        self._adjust_scene_counts(book_id, old_status, status)

    def scene_store(self, book_id, idx, data, score, mime="image/webp", trace=None):
        key = storage_mod.scene_key(book_id, idx)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        ref = self._book_ref(book_id).collection("scenes").document(str(int(idx)))
        snap = ref.get()
        old_status = (snap.to_dict() or {}).get("status") if snap.exists else None
        ref.set({
            "book_id": int(book_id),
            "idx": int(idx),
            "status": "done",
            "mime": mime,
            "gcs_key": key,
            "has_data": True,
            "bytes": len(data),
            "score": score,
            "trace": trace,
            "detail": None,
            "updated_at": time.time(),
        })
        self._adjust_scene_counts(book_id, old_status, "done")

    def scene_trace(self, book_id, idx):
        snap = self._book_ref(book_id).collection("scenes").document(str(int(idx))).get()
        if not snap.exists:
            return None
        trace = (snap.to_dict() or {}).get("trace")
        if not trace:
            return None
        if isinstance(trace, dict):
            return trace
        try:
            return json.loads(trace)
        except (ValueError, TypeError):
            return None

    # ---------------- debug generation history (scenes) ----------------

    def next_gen_id(self, book_id, idx) -> int:
        col = self._book_ref(book_id).collection("scene_gens")
        mx = 0
        for snap in self._where_eq(col, "idx", int(idx)).stream():
            g = int((snap.to_dict() or {}).get("gen_id") or 0)
            if g > mx:
                mx = g
        return mx + 1

    def scene_attempt_add(self, book_id, idx, gen_id, attempt, mode, prompt, data,
                          critique, min_score, avg_score, mime="image/webp"):
        img_key = None
        if data:
            img_key = storage_mod.scene_attempt_image_key(book_id, idx, gen_id, attempt)
            self.storage.put_bytes(img_key, bytes(data), content_type=mime)
        detail_key = storage_mod.scene_attempt_detail_key(book_id, idx, gen_id, attempt)
        self.storage.put_json_gz(detail_key, {"prompt": prompt, "critique": critique})

        parsed = _parse_critique(critique)
        se = (parsed.get("spec_error") or {}) if parsed else {}
        layer = str(se.get("layer") or "none").lower()
        doc_id = f"{int(idx)}_{int(gen_id)}_{int(attempt)}"
        self._book_ref(book_id).collection("scene_attempts").document(doc_id).set({
            "book_id": int(book_id),
            "idx": int(idx),
            "gen_id": int(gen_id),
            "attempt": int(attempt),
            "mode": mode,
            "mime": mime,
            "gcs_key": img_key,
            "detail_gcs_key": detail_key,
            "min_score": min_score,
            "avg_score": avg_score,
            "issues": _critique_issues(parsed),
            "spec_error": se if layer != "none" else None,
            "fix_hint": str((parsed or {}).get("fix_hint") or ""),
            "created_at": time.time(),
        })

    def scene_gen_add(self, book_id, idx, gen_id, brief, states, chosen, final_score):
        doc_id = f"{int(idx)}_{int(gen_id)}"
        self._book_ref(book_id).collection("scene_gens").document(doc_id).set({
            "book_id": int(book_id),
            "idx": int(idx),
            "gen_id": int(gen_id),
            "brief": brief,
            "states": states,
            "chosen": chosen,
            "final_score": final_score,
            "created_at": time.time(),
        })

    def debug_pages(self, book_id) -> list[dict]:
        gens = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scene_gens").stream()]
        if not gens:
            return []
        atts = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scene_attempts").stream()]
        att_counts: dict[tuple[int, int], int] = {}
        for a in atts:
            k = (int(a["idx"]), int(a["gen_id"]))
            att_counts[k] = att_counts.get(k, 0) + 1
        pages = {p["idx"]: p.get("title") or "" for p in self.get_pages(book_id)}
        by_idx: dict[int, dict[str, Any]] = {}
        for g in gens:
            idx = int(g["idx"])
            rec = by_idx.setdefault(idx, {"idx": idx, "title": pages.get(idx, ""), "gens": set(), "attempts": 0, "score": None})
            gid = int(g["gen_id"])
            if gid not in rec["gens"]:
                rec["gens"].add(gid)
                rec["attempts"] += att_counts.get((idx, gid), 0)
            fs = g.get("final_score")
            if fs is not None and (rec["score"] is None or fs > rec["score"]):
                rec["score"] = fs
        return [
            {"idx": r["idx"], "title": r["title"], "gens": len(r["gens"]),
             "attempts": r["attempts"], "score": r["score"]}
            for _, r in sorted(by_idx.items())
        ]

    def page_attempt_rows(self, book_id) -> list[dict]:
        gens = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scene_gens").stream()]
        if not gens:
            return []
        latest: dict[int, dict] = {}
        for g in gens:
            idx = int(g["idx"])
            if idx not in latest or int(g["gen_id"]) > int(latest[idx]["gen_id"]):
                latest[idx] = g
        atts = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scene_attempts").stream()]
        counts: dict[tuple[int, int], int] = {}
        for a in atts:
            k = (int(a["idx"]), int(a["gen_id"]))
            counts[k] = counts.get(k, 0) + 1
        out = []
        for idx in sorted(latest):
            g = latest[idx]
            out.append({
                "idx": idx,
                "chosen": g.get("chosen"),
                "score": g.get("final_score"),
                "n": counts.get((idx, int(g["gen_id"])), 0),
            })
        return out

    def scene_history(self, book_id, idx) -> list[dict]:
        bref = self._book_ref(book_id)
        gens = [s.to_dict() or {} for s in self._where_eq(bref.collection("scene_gens"), "idx", int(idx)).stream()]
        gens.sort(key=lambda g: int(g["gen_id"]), reverse=True)
        atts = [s.to_dict() or {} for s in self._where_eq(bref.collection("scene_attempts"), "idx", int(idx)).stream()]
        atts.sort(key=lambda a: (-int(a["gen_id"]), int(a["attempt"])))
        by_gen: dict[int, list[dict]] = {}
        for a in atts:
            detail = None
            dkey = a.get("detail_gcs_key")
            if dkey:
                try:
                    detail = self.storage.get_json_gz(dkey)
                except Exception:  # noqa: BLE001
                    detail = None
            prompt = (detail or {}).get("prompt", a.get("prompt"))
            crit_raw = (detail or {}).get("critique", a.get("critique"))
            crit = _parse_critique(crit_raw)
            by_gen.setdefault(int(a["gen_id"]), []).append({
                "attempt": int(a["attempt"]),
                "mode": a.get("mode"),
                "prompt": prompt,
                "critique": crit,
                "min": a.get("min_score"),
                "avg": a.get("avg_score"),
                "created_at": a.get("created_at"),
            })
        out = []
        for g in gens:
            st = g.get("states")
            if isinstance(st, str):
                st = json.loads(st) if st else {}
            out.append({
                "gen_id": int(g["gen_id"]),
                "brief": g.get("brief"),
                "states": st or {},
                "chosen": g.get("chosen"),
                "final_score": g.get("final_score"),
                "created_at": g.get("created_at"),
                "attempts": by_gen.get(int(g["gen_id"]), []),
            })
        return out

    def scene_attempt_image(self, book_id, idx, gen_id, attempt):
        doc_id = f"{int(idx)}_{int(gen_id)}_{int(attempt)}"
        snap = self._book_ref(book_id).collection("scene_attempts").document(doc_id).get()
        if not snap.exists:
            return (None, None)
        d = snap.to_dict() or {}
        key = d.get("gcs_key") or storage_mod.scene_attempt_image_key(book_id, idx, gen_id, attempt)
        data = self.storage.get_bytes(key)
        return (d.get("mime") or "image/webp", data) if data else (None, None)

    def scene_attempts_for_book(self, book_id) -> list[dict]:
        rows = [s.to_dict() or {} for s in self._book_ref(book_id).collection("scene_attempts").stream()]
        rows.sort(key=lambda r: (int(r.get("idx", 0)), int(r.get("gen_id", 0)), int(r.get("attempt", 0))))
        return rows

    # ---------------- debug generation history (sheets) ----------------

    def _sheet_gen_doc_id(self, entity_id: str, variant_id: str, gen_id: int) -> str:
        return f"{_safe_doc_id(entity_id)}__{_safe_doc_id(variant_id)}__{int(gen_id)}"

    def _sheet_att_doc_id(self, entity_id: str, variant_id: str, gen_id: int, attempt: int) -> str:
        return f"{_safe_doc_id(entity_id)}__{_safe_doc_id(variant_id)}__{int(gen_id)}__{int(attempt)}"

    def next_sheet_gen_id(self, book_id, entity_id, variant_id) -> int:
        col = self._book_ref(book_id).collection("sheet_gens")
        mx = 0
        for snap in self._where_eq(col, "entity_id", str(entity_id)).stream():
            d = snap.to_dict() or {}
            if d.get("variant_id") == str(variant_id):
                mx = max(mx, int(d.get("gen_id") or 0))
        return mx + 1

    def sheet_attempt_add(self, book_id, entity_id, variant_id, gen_id, attempt, prompt, data,
                          critique, min_score, avg_score, mime="image/webp"):
        img_key = None
        if data:
            img_key = storage_mod.sheet_attempt_image_key(book_id, entity_id, variant_id, gen_id, attempt)
            self.storage.put_bytes(img_key, bytes(data), content_type=mime)
        detail_key = storage_mod.sheet_attempt_detail_key(book_id, entity_id, variant_id, gen_id, attempt)
        self.storage.put_json_gz(detail_key, {"prompt": prompt, "critique": critique})
        doc_id = self._sheet_att_doc_id(entity_id, variant_id, gen_id, attempt)
        self._book_ref(book_id).collection("sheet_attempts").document(doc_id).set({
            "book_id": int(book_id),
            "entity_id": str(entity_id),
            "variant_id": str(variant_id),
            "gen_id": int(gen_id),
            "attempt": int(attempt),
            "mime": mime,
            "gcs_key": img_key,
            "detail_gcs_key": detail_key,
            "min_score": min_score,
            "avg_score": avg_score,
            "issues": _critique_issues(critique),
            "created_at": time.time(),
        })

    def sheet_gen_add(self, book_id, entity_id, variant_id, gen_id, descr, chosen, final_score):
        doc_id = self._sheet_gen_doc_id(entity_id, variant_id, gen_id)
        self._book_ref(book_id).collection("sheet_gens").document(doc_id).set({
            "book_id": int(book_id),
            "entity_id": str(entity_id),
            "variant_id": str(variant_id),
            "gen_id": int(gen_id),
            "descr": descr,
            "chosen": chosen,
            "final_score": final_score,
            "created_at": time.time(),
        })

    def debug_sheets(self, book_id) -> list[dict]:
        gens = [s.to_dict() or {} for s in self._book_ref(book_id).collection("sheet_gens").stream()]
        if not gens:
            return []
        atts = [s.to_dict() or {} for s in self._book_ref(book_id).collection("sheet_attempts").stream()]
        att_counts: dict[tuple[str, str, int], int] = {}
        for a in atts:
            k = (str(a["entity_id"]), str(a["variant_id"]), int(a["gen_id"]))
            att_counts[k] = att_counts.get(k, 0) + 1
        by_ev: dict[tuple[str, str], dict[str, Any]] = {}
        for g in gens:
            ev = (str(g["entity_id"]), str(g["variant_id"]))
            rec = by_ev.setdefault(ev, {"entity_id": ev[0], "variant_id": ev[1], "gens": set(), "attempts": 0, "score": None})
            gid = int(g["gen_id"])
            if gid not in rec["gens"]:
                rec["gens"].add(gid)
                rec["attempts"] += att_counts.get((ev[0], ev[1], gid), 0)
            fs = g.get("final_score")
            if fs is not None and (rec["score"] is None or fs > rec["score"]):
                rec["score"] = fs
        return [
            {"entity_id": r["entity_id"], "variant_id": r["variant_id"],
             "gens": len(r["gens"]), "attempts": r["attempts"], "score": r["score"]}
            for _, r in sorted(by_ev.items())
        ]

    def sheet_history(self, book_id, entity_id, variant_id) -> list[dict]:
        bref = self._book_ref(book_id)
        gens = [
            s.to_dict() or {}
            for s in self._where_eq(bref.collection("sheet_gens"), "entity_id", str(entity_id)).stream()
            if (s.to_dict() or {}).get("variant_id") == str(variant_id)
        ]
        gens.sort(key=lambda g: int(g["gen_id"]), reverse=True)
        atts = [
            s.to_dict() or {}
            for s in self._where_eq(bref.collection("sheet_attempts"), "entity_id", str(entity_id)).stream()
            if (s.to_dict() or {}).get("variant_id") == str(variant_id)
        ]
        atts.sort(key=lambda a: (-int(a["gen_id"]), int(a["attempt"])))
        by_gen: dict[int, list[dict]] = {}
        for a in atts:
            detail = None
            dkey = a.get("detail_gcs_key")
            if dkey:
                try:
                    detail = self.storage.get_json_gz(dkey)
                except Exception:  # noqa: BLE001
                    detail = None
            prompt = (detail or {}).get("prompt", a.get("prompt"))
            crit_raw = (detail or {}).get("critique", a.get("critique"))
            by_gen.setdefault(int(a["gen_id"]), []).append({
                "attempt": int(a["attempt"]),
                "prompt": prompt,
                "critique": _parse_critique(crit_raw),
                "min": a.get("min_score"),
                "avg": a.get("avg_score"),
                "created_at": a.get("created_at"),
            })
        return [
            {
                "gen_id": int(g["gen_id"]),
                "descr": g.get("descr"),
                "chosen": g.get("chosen"),
                "final_score": g.get("final_score"),
                "created_at": g.get("created_at"),
                "attempts": by_gen.get(int(g["gen_id"]), []),
            }
            for g in gens
        ]

    def sheet_attempt_image(self, book_id, entity_id, variant_id, gen_id, attempt):
        doc_id = self._sheet_att_doc_id(entity_id, variant_id, gen_id, attempt)
        snap = self._book_ref(book_id).collection("sheet_attempts").document(doc_id).get()
        if not snap.exists:
            return (None, None)
        d = snap.to_dict() or {}
        key = d.get("gcs_key") or storage_mod.sheet_attempt_image_key(book_id, entity_id, variant_id, gen_id, attempt)
        data = self.storage.get_bytes(key)
        return (d.get("mime") or "image/webp", data) if data else (None, None)

    def flagged_scenes(self, book_id, threshold: float = 4.0) -> list[dict]:
        bref = self._book_ref(book_id)
        scenes = []
        for snap in bref.collection("scenes").stream():
            d = snap.to_dict() or {}
            sc = d.get("score")
            if sc is not None and float(sc) < threshold:
                scenes.append(d)
        if not scenes:
            return []
        scenes.sort(key=lambda r: (float(r["score"]), int(r["idx"])))
        pages = {p["idx"]: p.get("title") or "" for p in self.get_pages(book_id)}
        out = []
        for s in scenes:
            idx = int(s["idx"])
            gens = [
                g.to_dict() or {}
                for g in self._where_eq(bref.collection("scene_gens"), "idx", idx).stream()
            ]
            issues = []
            if gens:
                latest = max(gens, key=lambda g: int(g["gen_id"]))
                if latest.get("chosen") is not None:
                    adoc = bref.collection("scene_attempts").document(
                        f"{idx}_{int(latest['gen_id'])}_{int(latest['chosen'])}"
                    ).get()
                    if adoc.exists:
                        issues = list((adoc.to_dict() or {}).get("issues") or [])
            out.append({
                "idx": idx,
                "title": pages.get(idx, ""),
                "score": s["score"],
                "issues": issues,
            })
        return out

    def flagged_sheets(self, book_id, threshold: float = 4.0) -> list[dict]:
        bref = self._book_ref(book_id)
        latest: dict[tuple[str, str], dict] = {}
        for snap in bref.collection("sheet_gens").stream():
            g = snap.to_dict() or {}
            key = (str(g["entity_id"]), str(g["variant_id"]))
            if key not in latest or int(g["gen_id"]) > int(latest[key]["gen_id"]):
                latest[key] = g
        flagged = [
            g for g in latest.values()
            if g.get("final_score") is not None and float(g["final_score"]) < threshold
        ]
        flagged.sort(key=lambda g: float(g["final_score"]))
        out = []
        for g in flagged:
            issues = []
            if g.get("chosen") is not None:
                adoc = bref.collection("sheet_attempts").document(
                    self._sheet_att_doc_id(g["entity_id"], g["variant_id"], g["gen_id"], g["chosen"])
                ).get()
                if adoc.exists:
                    issues = list((adoc.to_dict() or {}).get("issues") or [])
            out.append({
                "entity_id": g["entity_id"],
                "variant_id": g["variant_id"],
                "score": g["final_score"],
                "issues": issues,
            })
        return out

    def clear_art(self, book_id) -> dict:
        bid = int(book_id)
        bref = self._book_ref(bid)
        n_sheets = self._delete_collection(bref.collection("sheets"))
        n_scenes = self._delete_collection(bref.collection("scenes"))
        self.storage.delete_prefix(f"books/{bid}/sheets/")
        self.storage.delete_prefix(f"books/{bid}/scenes/")
        n_cover = self.delete_cover(bid)
        snap = bref.get()
        cur_ver = int((snap.to_dict() or {}).get("seg_ver") or 0) if snap.exists else 0
        bref.set({"seg_ver": cur_ver + 1, "scene_counts": {}}, merge=True)
        return {"sheets": n_sheets, "scenes": n_scenes, "cover": n_cover}

    def reset_generating(self, max_age_s: float = 0.0) -> int:
        now = time.time()
        n = 0
        for bsnap in self.client.collection("books").stream():
            bd = bsnap.to_dict() or {}
            if "id" not in bd:
                continue
            bid = int(bd["id"])
            counts = bd.get("scene_counts")
            if isinstance(counts, dict) and not counts.get("generating"):
                continue
            for ssnap in bsnap.reference.collection("scenes").stream():
                sd = ssnap.to_dict() or {}
                if sd.get("status") != "generating":
                    continue
                if max_age_s > 0 and now - float(sd.get("updated_at") or 0.0) < max_age_s:
                    continue
                ssnap.reference.delete()
                self._adjust_scene_counts(bid, "generating", None)
                n += 1
        return n

    def scene_progress(self, book_id) -> dict:
        bref = self._book_ref(book_id)
        snap = bref.get()
        if not snap.exists:
            return {}
        d = snap.to_dict() or {}
        if isinstance(d.get("scene_counts"), dict):
            return {k: int(v) for k, v in d["scene_counts"].items() if v}
        counts: dict[str, int] = {}
        for ssnap in bref.collection("scenes").stream():
            st = (ssnap.to_dict() or {}).get("status")
            if st:
                counts[st] = counts.get(st, 0) + 1
        bref.set({"scene_counts": counts}, merge=True)
        return counts

    # ---------------- style samples & medium refs ----------------

    def get_style_sample(self, style_key) -> bytes | None:
        snap = self.client.collection("style_samples").document(_safe_doc_id(style_key)).get()
        if not snap.exists:
            return None
        key = (snap.to_dict() or {}).get("gcs_key") or storage_mod.style_sample_key(style_key)
        return self.storage.get_bytes(key)

    def save_style_sample(self, style_key, data, mime="image/webp"):
        key = storage_mod.style_sample_key(style_key)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        self.client.collection("style_samples").document(_safe_doc_id(style_key)).set({
            "style_key": str(style_key),
            "mime": mime,
            "gcs_key": key,
        })

    def styles_with_samples(self) -> set:
        return {
            (s.to_dict() or {}).get("style_key")
            for s in self.client.collection("style_samples").stream()
            if (s.to_dict() or {}).get("style_key")
        }

    def get_style_medium_ref(self, style_key: str) -> bytes | None:
        snap = self.client.collection("style_medium_refs").document(_safe_doc_id(style_key)).get()
        if not snap.exists:
            return None
        key = (snap.to_dict() or {}).get("gcs_key") or storage_mod.style_medium_ref_key(style_key)
        return self.storage.get_bytes(key)

    def save_style_medium_ref(self, style_key: str, data: bytes, mime: str = "image/webp"):
        key = storage_mod.style_medium_ref_key(style_key)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        self.client.collection("style_medium_refs").document(_safe_doc_id(style_key)).set({
            "style_key": str(style_key),
            "mime": mime,
            "gcs_key": key,
            "updated_at": time.time(),
        })

    def styles_with_medium_refs(self) -> set[str]:
        return {
            (s.to_dict() or {}).get("style_key")
            for s in self.client.collection("style_medium_refs").stream()
            if (s.to_dict() or {}).get("style_key")
        }

    # ---------------- agent sessions ----------------

    def agent_session_get(self, book_id: int, scope: str) -> dict | None:
        snap = self._book_ref(book_id).collection("agent_sessions").document(_safe_doc_id(scope)).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        st = d.get("state")
        if isinstance(st, str):
            st = json.loads(st or "{}")
        return {
            "book_id": int(d.get("book_id", book_id)),
            "scope": d.get("scope", scope),
            "session_id": d.get("session_id"),
            "state": st or {},
            "updated_at": d.get("updated_at"),
        }

    def agent_session_upsert(self, book_id: int, scope: str, session_id: str,
                             state: dict | None = None):
        self._book_ref(book_id).collection("agent_sessions").document(_safe_doc_id(scope)).set({
            "book_id": int(book_id),
            "scope": str(scope),
            "session_id": str(session_id),
            "state": dict(state or {}),
            "updated_at": time.time(),
        })

    # ---------------- covers ----------------

    def get_cover(self, book_id) -> bytes | None:
        snap = self._book_ref(book_id).get()
        if not snap.exists or not (snap.to_dict() or {}).get("has_cover"):
            return None
        return self.storage.get_bytes(storage_mod.book_cover_key(book_id))

    def cover_meta(self, book_id) -> dict | None:
        snap = self._book_ref(book_id).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        if not d.get("has_cover"):
            return None
        return dict(d.get("cover_meta") or {})

    def save_cover(self, book_id, data, prompt="", cast=None, mime="image/webp"):
        key = storage_mod.book_cover_key(book_id)
        self.storage.put_bytes(key, bytes(data), content_type=mime)
        meta = {
            "prompt": prompt,
            "cast_json": json.dumps(cast or []),
            "created_at": time.time(),
            "bytes": len(data),
            "mime": mime,
        }
        self._book_ref(book_id).set({"has_cover": True, "cover_meta": meta}, merge=True)

    def delete_cover(self, book_id) -> int:
        ref = self._book_ref(book_id)
        snap = ref.get()
        had = bool(snap.exists and (snap.to_dict() or {}).get("has_cover"))
        if snap.exists:
            ref.set({"has_cover": False, "cover_meta": None}, merge=True)
        self.storage.delete(storage_mod.book_cover_key(book_id))
        return 1 if had else 0

    def books_with_covers(self) -> set:
        out = set()
        for snap in self.client.collection("books").stream():
            d = snap.to_dict() or {}
            if d.get("has_cover") and "id" in d:
                out.add(int(d["id"]))
        return out

    # ---------------- batch bake ----------------

    def set_illustration_mode(self, book_id, mode):
        self._book_ref(book_id).set({"illustration_mode": mode}, merge=True)

    def bake_upsert(self, book_id, status, round=None, total_pages=None, done_pages=None, detail=None):
        now = time.time()
        ref = self._book_ref(book_id).collection("meta").document("bake")
        snap = ref.get()
        cur = snap.to_dict() if snap.exists else None
        if cur is None:
            doc = {
                "book_id": int(book_id),
                "status": status,
                "round": int(round or 0),
                "total_pages": int(total_pages or 0),
                "done_pages": int(done_pages or 0),
                "detail": detail,
                "progress": {},
                "created_at": now,
                "updated_at": now,
            }
            ref.set(doc)
        else:
            upd: dict[str, Any] = {"status": status, "updated_at": now}
            if round is not None:
                upd["round"] = int(round)
            if total_pages is not None:
                upd["total_pages"] = int(total_pages)
            if done_pages is not None:
                upd["done_pages"] = int(done_pages)
            if detail is not None:
                upd["detail"] = detail
            ref.set(upd, merge=True)

    def bake_get(self, book_id) -> dict | None:
        snap = self._book_ref(book_id).collection("meta").document("bake").get()
        if not snap.exists:
            return None
        d = dict(snap.to_dict() or {})
        prog = d.get("progress")
        if isinstance(prog, str):
            prog = json.loads(prog or "{}")
        d["progress"] = prog or {}
        return d

    def bake_progress(self, book_id, **fields) -> dict:
        ref = self._book_ref(book_id).collection("meta").document("bake")
        with self._lock:
            snap = ref.get()
            cur = dict(((snap.to_dict() or {}).get("progress") if snap.exists else None) or {})
            for k, v in fields.items():
                if v is None:
                    cur.pop(k, None)
                else:
                    cur[k] = v
            if snap.exists:
                ref.set({"progress": cur, "updated_at": time.time()}, merge=True)
            return cur

    def bake_progress_reset(self, book_id):
        ref = self._book_ref(book_id).collection("meta").document("bake")
        if ref.get().exists:
            ref.set({"progress": {}}, merge=True)

    def bjobs_for_book(self, book_id) -> list[dict]:
        return [
            s.to_dict() or {}
            for s in self._where_eq(self.client.collection("batch_jobs"), "book_id", int(book_id)).stream()
        ]

    def bjobs_for_round(self, book_id, round) -> list[dict]:
        reqs = {
            (s.to_dict() or {}).get("job_name"): (s.to_dict() or {}).get("n_reqs")
            for s in self._where_eq(self.client.collection("batch_reqs"), "book_id", int(book_id)).stream()
        }
        out = []
        for j in self.bjobs_for_book(book_id):
            if int(j.get("round", -1)) != int(round):
                continue
            out.append({
                "kind": j.get("kind"),
                "job_name": j.get("job_name"),
                "state": j.get("state"),
                "created_at": j.get("created_at"),
                "updated_at": j.get("updated_at"),
                "n_reqs": reqs.get(j.get("job_name")),
            })
        out.sort(key=lambda r: float(r.get("created_at") or 0.0))
        return out

    def batch_job_durations(self, book_id=None, limit=20) -> list[float]:
        col = self.client.collection("batch_jobs")
        snaps = (
            self._where_eq(col, "book_id", int(book_id)).stream()
            if book_id is not None
            else col.stream()
        )
        items = []
        for s in snaps:
            d = s.to_dict() or {}
            if d.get("state") != "JOB_STATE_SUCCEEDED":
                continue
            c_at = float(d.get("created_at") or 0.0)
            u_at = float(d.get("updated_at") or 0.0)
            if u_at > c_at:
                items.append((u_at, u_at - c_at))
        items.sort(key=lambda x: x[0], reverse=True)
        return [dur for _, dur in items[:limit]]

    def books_baking(self) -> list[int]:
        out = []
        for bsnap in self.client.collection("books").stream():
            bd = bsnap.to_dict() or {}
            if "id" not in bd:
                continue
            bid = int(bd["id"])
            bake = self.bake_get(bid)
            if bake and bake.get("status") == "baking":
                out.append(bid)
        out.sort()
        return out

    def bps_init(self, book_id, idxs: list[int]):
        now = time.time()
        col = self._book_ref(book_id).collection("batch_page_state")
        existing = {int(s.id) for s in col.stream() if s.id.isdigit()}
        for idx in idxs:
            if int(idx) in existing:
                continue
            col.document(str(int(idx))).set({
                "book_id": int(book_id),
                "idx": int(idx),
                "status": "pending",
                "round": 0,
                "attempt": 0,
                "gen_id": None,
                "done": 0,
                "best_score": None,
                "best_attempt": None,
                "best_gcs_key": None,
                "draft_gcs_key": None,
                "carry_json": None,
                "updated_at": now,
            })

    def bps_skip_illustrated(self, book_id) -> int:
        bref = self._book_ref(book_id)
        done_scenes = set()
        for ssnap in bref.collection("scenes").stream():
            sd = ssnap.to_dict() or {}
            if sd.get("status") == "done" and sd.get("has_data"):
                done_scenes.add(int(sd["idx"]))
        if not done_scenes:
            return 0
        now = time.time()
        n = 0
        for snap in bref.collection("batch_page_state").stream():
            d = snap.to_dict() or {}
            if int(d.get("done") or 0) == 0 and d.get("carry_json") is None and int(d["idx"]) in done_scenes:
                snap.reference.set({"status": "done", "done": 1, "updated_at": now}, merge=True)
                n += 1
        return n

    def _hydrate_bps(self, d: dict[str, Any]) -> dict[str, Any]:
        out = dict(d)
        bkey = out.pop("best_gcs_key", None)
        dkey = out.pop("draft_gcs_key", None)
        out["best_blob"] = self.storage.get_bytes(bkey) if bkey else None
        out["draft_blob"] = self.storage.get_bytes(dkey) if dkey else None
        return out

    def bps_get(self, book_id, idx) -> dict | None:
        snap = self._book_ref(book_id).collection("batch_page_state").document(str(int(idx))).get()
        return self._hydrate_bps(snap.to_dict() or {}) if snap.exists else None

    def bps_all(self, book_id) -> list[dict]:
        rows = [s.to_dict() or {} for s in self._book_ref(book_id).collection("batch_page_state").stream()]
        rows.sort(key=lambda r: int(r["idx"]))
        return [self._hydrate_bps(r) for r in rows]

    def bps_actionable(self, book_id) -> list[int]:
        out = []
        for s in self._book_ref(book_id).collection("batch_page_state").stream():
            d = s.to_dict() or {}
            if int(d.get("done") or 0) == 0 and d.get("status") != "failed":
                out.append(int(d["idx"]))
        out.sort()
        return out

    def bps_counts(self, book_id) -> dict:
        out: dict[str, int] = {}
        done = 0
        for s in self._book_ref(book_id).collection("batch_page_state").stream():
            d = s.to_dict() or {}
            st = d.get("status")
            if st:
                out[st] = out.get(st, 0) + 1
            if int(d.get("done") or 0) == 1:
                done += 1
        out["done"] = done
        return out

    def bps_save(self, book_id, idx, **f):
        scalar_cols = ("status", "round", "attempt", "gen_id", "done", "best_score",
                       "best_attempt", "carry_json")
        upd: dict[str, Any] = {}
        for k in scalar_cols:
            if k in f:
                upd[k] = f[k]
        if "best_blob" in f:
            bkey = storage_mod.batch_best_key(book_id, idx)
            if f["best_blob"]:
                self.storage.put_bytes(bkey, bytes(f["best_blob"]), content_type="image/webp")
                upd["best_gcs_key"] = bkey
            else:
                self.storage.delete(bkey)
                upd["best_gcs_key"] = None
        if "draft_blob" in f:
            dkey = storage_mod.batch_draft_key(book_id, idx)
            if f["draft_blob"]:
                self.storage.put_bytes(dkey, bytes(f["draft_blob"]), content_type="image/webp")
                upd["draft_gcs_key"] = dkey
            else:
                self.storage.delete(dkey)
                upd["draft_gcs_key"] = None
        # Prune scratch blobs automatically once a page is done!
        if upd.get("done") == 1 or upd.get("status") == "done":
            self.storage.delete(storage_mod.batch_best_key(book_id, idx))
            self.storage.delete(storage_mod.batch_draft_key(book_id, idx))
            upd["best_gcs_key"] = None
            upd["draft_gcs_key"] = None
        if not upd:
            return
        upd["updated_at"] = time.time()
        self._book_ref(book_id).collection("batch_page_state").document(str(int(idx))).set(upd, merge=True)

    def bjob_upsert(self, book_id, round, kind, job_name, state):
        now = time.time()
        doc_id = f"{int(book_id)}_{int(round)}_{_safe_doc_id(kind)}"
        ref = self.client.collection("batch_jobs").document(doc_id)
        snap = ref.get()
        created = (snap.to_dict() or {}).get("created_at", now) if snap.exists else now
        ref.set({
            "book_id": int(book_id),
            "round": int(round),
            "kind": str(kind),
            "job_name": job_name,
            "state": state,
            "created_at": created,
            "updated_at": now,
        })

    def bjob_get(self, book_id, round, kind) -> dict | None:
        doc_id = f"{int(book_id)}_{int(round)}_{_safe_doc_id(kind)}"
        snap = self.client.collection("batch_jobs").document(doc_id).get()
        return snap.to_dict() if snap.exists else None

    def bjob_set_state(self, book_id, round, kind, state):
        doc_id = f"{int(book_id)}_{int(round)}_{_safe_doc_id(kind)}"
        ref = self.client.collection("batch_jobs").document(doc_id)
        if ref.get().exists:
            ref.set({"state": state, "updated_at": time.time()}, merge=True)

    def batch_req_add(self, book_id, job_name, n_reqs):
        doc_id = _safe_doc_id(job_name)
        ref = self.client.collection("batch_reqs").document(doc_id)
        snap = ref.get()
        created = (snap.to_dict() or {}).get("created_at", time.time()) if snap.exists else time.time()
        ref.set({
            "job_name": str(job_name),
            "book_id": int(book_id),
            "kind": "image",
            "n_reqs": int(n_reqs),
            "created_at": created,
        })

    def outstanding_batch(self, book_id, active_names) -> dict:
        out = {"total": 0, "jobs": 0}
        names = set(active_names or [])
        if not names:
            return out
        for snap in self._where_eq(self.client.collection("batch_reqs"), "book_id", int(book_id)).stream():
            d = snap.to_dict() or {}
            if d.get("job_name") in names:
                out["jobs"] += 1
                out["total"] += int(d.get("n_reqs") or 0)
        return out

    def bake_clear(self, book_id):
        bid = int(book_id)
        bref = self._book_ref(bid)
        self._delete_collection(bref.collection("batch_page_state"))
        bref.collection("meta").document("bake").delete()
        for col_name in ("batch_jobs", "batch_reqs"):
            for s in self._where_eq(self.client.collection(col_name), "book_id", bid).stream():
                s.reference.delete()
        self.storage.delete_prefix(f"books/{bid}/batch/")

    def bake_retry_failed(self, book_id) -> int:
        bid = int(book_id)
        now = time.time()
        n = 0
        for s in self._book_ref(bid).collection("batch_page_state").stream():
            d = s.to_dict() or {}
            if d.get("status") != "failed":
                continue
            idx = int(d["idx"])
            self.storage.delete(storage_mod.batch_best_key(bid, idx))
            self.storage.delete(storage_mod.batch_draft_key(bid, idx))
            s.reference.set({
                "status": "pending",
                "done": 0,
                "round": 0,
                "attempt": 0,
                "gen_id": None,
                "best_gcs_key": None,
                "best_score": None,
                "best_attempt": None,
                "draft_gcs_key": None,
                "carry_json": None,
                "updated_at": now,
            }, merge=True)
            n += 1
        for s in self._where_eq(self.client.collection("batch_jobs"), "book_id", bid).stream():
            s.reference.delete()
        return n

    def bake_reopen_pages(self, book_id, idxs: list[int]) -> int:
        if not idxs:
            return 0
        bid = int(book_id)
        now = time.time()
        self.bps_init(bid, idxs)
        col = self._book_ref(bid).collection("batch_page_state")
        n = 0
        for idx in idxs:
            self.storage.delete(storage_mod.batch_best_key(bid, idx))
            self.storage.delete(storage_mod.batch_draft_key(bid, idx))
            col.document(str(int(idx))).set({
                "status": "pending",
                "done": 0,
                "round": 0,
                "attempt": 0,
                "gen_id": None,
                "best_gcs_key": None,
                "best_score": None,
                "best_attempt": None,
                "draft_gcs_key": None,
                "carry_json": None,
                "updated_at": now,
            }, merge=True)
            self.delete_scene(bid, idx)
            n += 1
        for s in self._where_eq(self.client.collection("batch_jobs"), "book_id", bid).stream():
            s.reference.delete()
        return n

    def bake_stage_redraws(self, book_id, redraws: list) -> int:
        if not redraws:
            return 0
        bid = int(book_id)
        now = time.time()
        self.bps_init(bid, [r["idx"] for r in redraws])
        col = self._book_ref(bid).collection("batch_page_state")
        n = 0
        for r in redraws:
            idx = int(r["idx"])
            draft_key = None
            carry = None
            if r.get("mode") == "revise":
                seed = r.get("seed") or {}
                cur = self.scene_data(bid, idx)
                if cur is not None and (seed.get("instruction") or "").strip():
                    draft_key = storage_mod.batch_draft_key(bid, idx)
                    self.storage.put_bytes(draft_key, cur, content_type="image/webp")
                    carry = json.dumps({
                        "mode": "revise",
                        "edit_instr": seed["instruction"].strip(),
                        "ref_chars": [x for x in seed.get("ref_chars", []) if isinstance(x, str)],
                        "pending_defect": (seed.get("defect") or "").strip()
                        or seed["instruction"].strip(),
                        "escalate": False,
                        "safe_prompt": "",
                        "safety_tries": 0,
                        "seed_source": seed.get("source", "continuity review"),
                    })
            if carry is None:
                self.delete_scene(bid, idx)
                self.storage.delete(storage_mod.batch_draft_key(bid, idx))
            self.storage.delete(storage_mod.batch_best_key(bid, idx))
            col.document(str(idx)).set({
                "status": "revising" if carry else "pending",
                "done": 0,
                "round": 0,
                "attempt": 0,
                "gen_id": None,
                "best_gcs_key": None,
                "best_score": None,
                "best_attempt": None,
                "draft_gcs_key": draft_key,
                "carry_json": carry,
                "updated_at": now,
            }, merge=True)
            n += 1
        for s in self._where_eq(self.client.collection("batch_jobs"), "book_id", bid).stream():
            s.reference.delete()
        return n

    # ---------------- epub build jobs ----------------

    def epub_exists(self, book_id) -> bool:
        return self.storage.exists(storage_mod.epub_key(book_id))

    def epub_save(self, book_id, data: bytes):
        self.storage.put_bytes(
            storage_mod.epub_key(book_id),
            bytes(data),
            content_type="application/epub+zip",
        )

    def epub_read(self, book_id) -> bytes | None:
        return self.storage.get_bytes(storage_mod.epub_key(book_id))

    def epub_upsert(self, book_id, status, detail=None, size=None):
        now = time.time()
        ref = self._book_ref(book_id).collection("meta").document("epub")
        snap = ref.get()
        if not snap.exists:
            ref.set({
                "book_id": int(book_id),
                "status": status,
                "detail": detail,
                "size": size,
                "updated_at": now,
            })
        else:
            upd: dict[str, Any] = {"status": status, "updated_at": now}
            if detail is not None:
                upd["detail"] = detail
            if size is not None:
                upd["size"] = size
            ref.set(upd, merge=True)

    def epub_get(self, book_id) -> dict | None:
        snap = self._book_ref(book_id).collection("meta").document("epub").get()
        return snap.to_dict() if snap.exists else None

    def epubs_pending(self) -> list[int]:
        out = []
        for bsnap in self.client.collection("books").stream():
            bd = bsnap.to_dict() or {}
            if "id" not in bd:
                continue
            bid = int(bd["id"])
            ep = self.epub_get(bid)
            if ep and ep.get("status") in ("baking", "building"):
                out.append(bid)
        out.sort()
        return out

    # ---------------- progress & reading history ----------------

    def set_progress(self, book_id, position):
        self._book_ref(book_id).set(
            {"progress_position": int(position), "progress_updated_at": time.time()},
            merge=True,
        )

    def get_progress(self, book_id) -> int:
        snap = self._book_ref(book_id).get()
        if not snap.exists:
            return 0
        return int((snap.to_dict() or {}).get("progress_position") or 0)

    def get_progress_at(self, book_id) -> float:
        snap = self._book_ref(book_id).get()
        if not snap.exists:
            return 0.0
        return float((snap.to_dict() or {}).get("progress_updated_at") or 0.0)

    def log_reading(self, book_id, position):
        bid = int(book_id)
        pos = int(position)
        now = time.time()
        col = self.client.collection("reading_log")
        snaps = [s for s in self._where_eq(col, "book_id", bid).stream()]
        latest_snap = None
        latest_ts = -1.0
        for s in snaps:
            ts = float((s.to_dict() or {}).get("updated_at") or 0.0)
            if ts > latest_ts:
                latest_ts = ts
                latest_snap = s

        if latest_snap is not None and now - latest_ts <= SESSION_GAP:
            r = latest_snap.to_dict() or {}
            if pos == int(r.get("end_pos", -1)):
                latest_snap.reference.set({"updated_at": now}, merge=True)
            else:
                cur_max = r.get("max_pos")
                if cur_max is None:
                    cur_max = r.get("start_pos", pos)
                latest_snap.reference.set(
                    {
                        "end_pos": pos,
                        "updated_at": now,
                        "max_pos": max(int(cur_max), pos),
                        "events": int(r.get("events") or 1) + 1,
                    },
                    merge=True,
                )
        else:
            rid = self._next_id("reading_log")
            col.document(str(rid)).set({
                "id": rid,
                "book_id": bid,
                "started_at": now,
                "updated_at": now,
                "start_pos": pos,
                "end_pos": pos,
                "max_pos": pos,
                "events": 1,
            })

    def reading_history(self, limit=200, start=None, end=None) -> list[dict]:
        books = {
            int(d["id"]): d
            for s in self.client.collection("books").stream()
            for d in [s.to_dict() or {}]
            if "id" in d
        }
        out = []
        for s in self.client.collection("reading_log").stream():
            d = s.to_dict() or {}
            if int(d.get("events") or 0) <= 1:
                continue
            bid = int(d.get("book_id") or 0)
            book = books.get(bid)
            if not book:
                continue
            updated = float(d.get("updated_at") or 0.0)
            started = float(d.get("started_at") or 0.0)
            if start is not None and updated < start:
                continue
            if end is not None and started >= end:
                continue
            sp = int(d.get("start_pos") or 0)
            ep = int(d.get("end_pos") or 0)
            mp = d.get("max_pos")
            mp = int(mp) if mp is not None else max(sp, ep)
            out.append({
                "book_id": bid,
                "started_at": started,
                "updated_at": updated,
                "start_pos": sp,
                "end_pos": ep,
                "max_pos": mp,
                "events": int(d.get("events") or 1),
                "title": book.get("title"),
                "author": book.get("author"),
                "num_pages": int(book.get("num_pages") or 0),
            })
        out.sort(key=lambda r: r["updated_at"], reverse=True)
        return out[:limit]

    # ---------------- kids & vocabulary ----------------

    def kids_list(self) -> list[dict]:
        rows = [
            {"id": int(d["id"]), "name": d["name"]}
            for s in self.client.collection("kids").stream()
            for d in [s.to_dict() or {}]
            if "id" in d
        ]
        rows.sort(key=lambda k: k["id"])
        return rows

    def kid_add(self, name) -> dict:
        kid_id = self._next_id("kids")
        self.client.collection("kids").document(str(kid_id)).set({
            "id": kid_id,
            "name": name,
            "created_at": time.time(),
        })
        return {"id": kid_id, "name": name}

    def kid_rename(self, kid_id, name) -> bool:
        ref = self.client.collection("kids").document(str(int(kid_id)))
        if not ref.get().exists:
            return False
        ref.set({"name": name}, merge=True)
        return True

    def kid_delete(self, kid_id) -> bool:
        kid = int(kid_id)
        ref = self.client.collection("kids").document(str(kid))
        if not ref.get().exists:
            return False
        for vsnap in self._where_eq(self.client.collection("vocab"), "kid_id", kid).stream():
            vid = int((vsnap.to_dict() or {})["id"])
            for rsnap in self._where_eq(self.client.collection("vocab_reviews"), "vocab_id", vid).stream():
                rsnap.reference.delete()
            vsnap.reference.delete()
        for bsnap in self._where_eq(self.client.collection("books"), "kid_id", kid).stream():
            bsnap.reference.set({"kid_id": None}, merge=True)
        ref.delete()
        return True

    def book_set_kid(self, book_id, kid_id) -> int:
        bid = int(book_id)
        self._book_ref(bid).set({"kid_id": kid_id}, merge=True)
        if kid_id is None:
            return 0
        ids = []
        for s in self._where_eq(self.client.collection("vocab"), "book_id", bid).stream():
            d = s.to_dict() or {}
            if d.get("kid_id") is None:
                ids.append(int(d["id"]))
        for vid in ids:
            self.vocab_assign(vid, kid_id)
        return len(ids)

    def _enrich_vocab_row(self, d: dict[str, Any], books: dict[int, str], kids: dict[int, str]) -> dict:
        out = dict(d)
        forms = out.get("forms")
        if isinstance(forms, str):
            forms = json.loads(forms or "null")
        out["forms"] = forms or [out["word"]]
        out["title"] = books.get(out.get("book_id"))
        out["kid_name"] = kids.get(out.get("kid_id"))
        return out

    def _vocab_lookup_maps(self) -> tuple[dict[int, str], dict[int, str]]:
        books = {
            int(d["id"]): d.get("title")
            for s in self.client.collection("books").stream()
            for d in [s.to_dict() or {}]
            if "id" in d
        }
        kids = {
            int(d["id"]): d.get("name")
            for s in self.client.collection("kids").stream()
            for d in [s.to_dict() or {}]
            if "id" in d
        }
        return books, kids

    def _vocab_find(self, kid_id, book_id, word) -> dict | None:
        for s in self._where_eq(self.client.collection("vocab"), "word", word).stream():
            d = s.to_dict() or {}
            if kid_id is not None:
                if d.get("kid_id") == kid_id:
                    return d
            else:
                if d.get("kid_id") is None and d.get("book_id") == book_id:
                    return d
        return None

    def _vocab_merge(self, src: dict, dst: dict) -> int:
        keep = int(dst["id"])
        src_id = int(src["id"])
        forms = _add_forms(dst.get("forms") or [dst["word"]], _add_forms(src.get("forms"), [src["word"]]))
        upd: dict[str, Any] = {
            "seen_count": int(dst.get("seen_count") or 1) + int(src.get("seen_count") or 1),
            "last_seen_at": max(float(dst.get("last_seen_at") or 0.0), float(src.get("last_seen_at") or 0.0)),
            "context": dst.get("context") if dst.get("context") is not None else src.get("context"),
            "page": dst.get("page") if dst.get("page") is not None else src.get("page"),
            "forms": forms,
        }
        if not dst.get("srs") and src.get("srs"):
            upd.update({
                "srs": src.get("srs"),
                "due_at": src.get("due_at"),
                "reviewed_at": src.get("reviewed_at"),
                "reviews": int(src.get("reviews") or 0),
            })
        self.client.collection("vocab").document(str(keep)).set(upd, merge=True)
        for rsnap in self._where_eq(self.client.collection("vocab_reviews"), "vocab_id", src_id).stream():
            rsnap.reference.set({"vocab_id": keep}, merge=True)
        self.client.collection("vocab").document(str(src_id)).delete()
        return keep

    def vocab_add(self, book_id, word, context=None, page=None, kid_id=None, form=None) -> dict:
        now = time.time()
        forms = [form or word]
        existing = self._vocab_find(kid_id, book_id, word)
        if existing is None:
            vid = self._next_id("vocab")
            doc = {
                "id": vid,
                "book_id": book_id,
                "kid_id": kid_id,
                "word": word,
                "forms": forms,
                "context": context,
                "page": page,
                "created_at": now,
                "last_seen_at": now,
                "seen_count": 1,
                "srs": None,
                "due_at": None,
                "reviewed_at": None,
                "reviews": 0,
            }
            self.client.collection("vocab").document(str(vid)).set(doc)
            new = True
        else:
            vid = int(existing["id"])
            merged_forms = _add_forms(existing.get("forms") or [existing["word"]], forms)
            self.client.collection("vocab").document(str(vid)).set(
                {
                    "seen_count": int(existing.get("seen_count") or 1) + 1,
                    "last_seen_at": now,
                    "forms": merged_forms,
                },
                merge=True,
            )
            new = False
        row = self.vocab_get(vid)
        return {**row, "new": new}

    def vocab_assign(self, vocab_id, kid_id) -> dict | None:
        vid = int(vocab_id)
        snap = self.client.collection("vocab").document(str(vid)).get()
        if not snap.exists:
            return None
        src = snap.to_dict() or {}
        dst = self._vocab_find(kid_id, src.get("book_id"), src["word"])
        if dst is None:
            snap.reference.set({"kid_id": kid_id}, merge=True)
            keep = vid
        elif int(dst["id"]) == vid:
            keep = vid
        else:
            keep = self._vocab_merge(src, dst)
        row = self.vocab_get(keep)
        return {**row, "merged": keep != vid}

    def vocab_without_forms(self) -> list[dict]:
        out = []
        for s in self.client.collection("vocab").stream():
            d = s.to_dict() or {}
            if d.get("forms") is None:
                out.append({"id": int(d["id"]), "word": d["word"], "context": d.get("context")})
        return out

    def vocab_set_headword(self, vocab_id, word) -> int | None:
        vid = int(vocab_id)
        ref = self.client.collection("vocab").document(str(vid))
        snap = ref.get()
        if not snap.exists:
            return None
        src = snap.to_dict() or {}
        forms = _add_forms(src.get("forms"), [src["word"]])
        dst = self._vocab_find(src.get("kid_id"), src.get("book_id"), word)
        if dst is None or int(dst["id"]) == vid:
            ref.set({"word": word, "forms": forms}, merge=True)
            return vid
        src["forms"] = forms
        ref.set({"forms": forms}, merge=True)
        return self._vocab_merge(src, dst)

    def vocab_list(self, book_id=None, since=None) -> list[dict]:
        books, kids = self._vocab_lookup_maps()
        col = self.client.collection("vocab")
        snaps = self._where_eq(col, "book_id", int(book_id)).stream() if book_id is not None else col.stream()
        out = []
        for s in snaps:
            d = s.to_dict() or {}
            if since is not None and float(d.get("created_at") or 0.0) < since:
                continue
            out.append(self._enrich_vocab_row(d, books, kids))
        out.sort(key=lambda r: float(r.get("created_at") or 0.0), reverse=True)
        return out

    def vocab_words_for_reader(self, book_id) -> list[str]:
        b = self.get_book(book_id)
        kid_id = b.get("kid_id") if b else None
        out = set()
        for s in self.client.collection("vocab").stream():
            d = s.to_dict() or {}
            if kid_id is not None:
                if d.get("kid_id") != kid_id and not (d.get("book_id") == int(book_id) and d.get("kid_id") is None):
                    continue
            out.add(d["word"])
            forms = d.get("forms")
            if isinstance(forms, str):
                forms = json.loads(forms or "null")
            out.update(forms or [])
        return sorted(out)

    def vocab_get(self, vocab_id) -> dict | None:
        snap = self.client.collection("vocab").document(str(int(vocab_id))).get()
        if not snap.exists:
            return None
        books, kids = self._vocab_lookup_maps()
        return self._enrich_vocab_row(snap.to_dict() or {}, books, kids)

    def vocab_record_review(self, vocab_id, book_id, srs_json, due_at, rating, log_json, now):
        vid = int(vocab_id)
        ref = self.client.collection("vocab").document(str(vid))
        snap = ref.get()
        cur_reviews = int((snap.to_dict() or {}).get("reviews") or 0) if snap.exists else 0
        ref.set(
            {
                "srs": srs_json,
                "due_at": due_at,
                "reviewed_at": now,
                "reviews": cur_reviews + 1,
            },
            merge=True,
        )
        rid = self._next_id("vocab_reviews")
        self.client.collection("vocab_reviews").document(str(rid)).set({
            "id": rid,
            "vocab_id": vid,
            "book_id": book_id,
            "rating": rating,
            "reviewed_at": now,
            "log": log_json,
        })

    def definition_get(self, key) -> dict | None:
        snap = self.client.collection("vocab_definitions").document(_safe_doc_id(key)).get()
        return snap.to_dict() if snap.exists else None

    def definition_put(self, key, record: dict):
        self.client.collection("vocab_definitions").document(_safe_doc_id(key)).set(dict(record))

    def vocab_delete(self, vocab_id) -> bool:
        vid = int(vocab_id)
        ref = self.client.collection("vocab").document(str(vid))
        if not ref.get().exists:
            return False
        for rsnap in self._where_eq(self.client.collection("vocab_reviews"), "vocab_id", vid).stream():
            rsnap.reference.delete()
        ref.delete()
        return True

    # ---------------- continuity reviews ----------------

    def review_add(self, book_id, start_idx, end_idx, review: dict) -> int:
        rid = self._next_id("continuity_reviews")
        now = time.time()
        gkey = storage_mod.continuity_key(book_id, rid)
        self.storage.put_json_gz(gkey, {"review": review, "applied": None})
        self._book_ref(book_id).collection("continuity_reviews").document(str(rid)).set({
            "id": rid,
            "book_id": int(book_id),
            "start_idx": int(start_idx),
            "end_idx": int(end_idx),
            "created_at": now,
            "applied_at": None,
            "kind": review.get("kind", "picture"),
            "summary": review.get("summary", ""),
            "n_issues": len(review.get("continuity_issues", [])),
            "n_edits": sum(
                1 for e in review.get("page_edits", [])
                if e.get("action") in ("revise", "regenerate")
            ),
            "n_new_entities": len(review.get("new_entities", [])),
            "n_new_variants": len(review.get("new_variants", [])),
            "gcs_key": gkey,
        })
        return rid

    def review_get(self, book_id, review_id) -> dict | None:
        snap = self._book_ref(book_id).collection("continuity_reviews").document(str(int(review_id))).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        gkey = d.get("gcs_key") or storage_mod.continuity_key(book_id, review_id)
        payload = self.storage.get_json_gz(gkey) or {}
        return {
            "id": int(d["id"]),
            "book_id": int(d["book_id"]),
            "start_idx": int(d["start_idx"]),
            "end_idx": int(d["end_idx"]),
            "created_at": d.get("created_at"),
            "applied_at": d.get("applied_at"),
            "review": payload.get("review") or {},
            "applied": payload.get("applied"),
        }

    def reviews_for_book(self, book_id) -> list[dict]:
        rows = [s.to_dict() or {} for s in self._book_ref(book_id).collection("continuity_reviews").stream()]
        rows.sort(key=lambda r: (int(r["start_idx"]), -float(r.get("created_at") or 0.0)))
        return [
            {
                "id": int(r["id"]),
                "start_idx": int(r["start_idx"]),
                "end_idx": int(r["end_idx"]),
                "created_at": r.get("created_at"),
                "applied_at": r.get("applied_at"),
                "kind": r.get("kind", "picture"),
                "summary": r.get("summary", ""),
                "n_issues": int(r.get("n_issues") or 0),
                "n_edits": int(r.get("n_edits") or 0),
                "n_new_entities": int(r.get("n_new_entities") or 0),
                "n_new_variants": int(r.get("n_new_variants") or 0),
            }
            for r in rows
        ]

    def review_mark_applied(self, book_id, review_id, result: dict):
        ref = self._book_ref(book_id).collection("continuity_reviews").document(str(int(review_id)))
        snap = ref.get()
        if not snap.exists:
            return
        d = snap.to_dict() or {}
        gkey = d.get("gcs_key") or storage_mod.continuity_key(book_id, review_id)
        payload = self.storage.get_json_gz(gkey) or {"review": {}}
        payload["applied"] = result
        self.storage.put_json_gz(gkey, payload)
        ref.set({"applied_at": time.time()}, merge=True)

    def review_delete(self, book_id, review_id):
        ref = self._book_ref(book_id).collection("continuity_reviews").document(str(int(review_id)))
        snap = ref.get()
        gkey = (snap.to_dict() or {}).get("gcs_key") if snap.exists else None
        ref.delete()
        self.storage.delete(gkey or storage_mod.continuity_key(book_id, review_id))

    # ---------------- latency / perf logs ----------------

    def write_perf_log(self, record: dict[str, Any]) -> None:
        collection = os.environ.get("STORY_PERF_COLLECTION", "perf_logs").strip() or "perf_logs"
        doc = dict(record)
        doc.setdefault("ts", time.time())
        self.client.collection(collection).add(doc)


_store_lock = threading.Lock()
_store_instance: FirestoreStore | None = None


def get_store() -> FirestoreStore:
    global _store_instance
    if _store_instance is not None:
        return _store_instance
    with _store_lock:
        if _store_instance is None:
            _store_instance = FirestoreStore()
    return _store_instance


def set_store_for_tests(store: FirestoreStore | None):
    global _store_instance
    with _store_lock:
        _store_instance = store
