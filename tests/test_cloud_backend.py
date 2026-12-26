"""Comprehensive unit & integration tests for Storyteller cloud backend (WS3 + WS5):
- webapp/auth.py (Firebase Bearer, __session cookie, fail-closed allowlist, scoped API token)
- webapp/storage.py (LocalStorage, GCSStorage, signed URLs, 30 MiB fallback, log tail, dir sync)
- webapp/db_firestore.py (full FirestoreStore parity + GCS pages_bundle fast-path)
- pipeline/costs_firestore.py (atomic Increment rollups + budget enforcement)
- webapp/define.py (cloud ADC Firestore cache mode)
- webapp/jobs.py (Cloud Run Jobs launcher, cancellation, WorkerLogTee)
- scripts/migrate_to_cloud.py (dry-run, idempotent migration, stale blob skip, verification)

Public repo hygiene: uses only synthetic @example.com emails and dummy tokens.
"""
from __future__ import annotations

import copy
import gzip
import importlib
import io
import json
import sqlite3
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.cloud.firestore_v1.transforms import Increment


# ==============================================================================
# In-memory Fake Firestore & Fake GCS helpers
# ==============================================================================

class _FakeSnapshot:
    def __init__(self, ref: _FakeDocRef, data: dict[str, Any] | None):
        self.reference = ref
        self.id = ref.id
        self._data = copy.deepcopy(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, db: FakeFirestoreClient, path: tuple[str, ...]):
        self._db = db
        self._path = path
        self.id = path[-1]

    def collection(self, name: str) -> _FakeCollectionRef:
        return _FakeCollectionRef(self._db, (*self._path, name))

    def get(self, transaction=None) -> _FakeSnapshot:
        self._db.read_count += 1
        return _FakeSnapshot(self, self._db._docs.get(self._path))

    def set(self, data: dict[str, Any], merge: bool = False):
        self._db.write_count += 1
        cur = copy.deepcopy(self._db._docs.get(self._path, {})) if merge else {}
        for k, v in data.items():
            if isinstance(v, Increment):
                base = cur.get(k) or 0
                cur[k] = base + v.value
            else:
                cur[k] = copy.deepcopy(v)
        self._db._docs[self._path] = cur

    def delete(self):
        self._db._docs.pop(self._path, None)


class _FakeQuery:
    def __init__(self, col: _FakeCollectionRef, filters: list[tuple[str, str, Any]]):
        self._col = col
        self._filters = filters

    def where(self, field_path=None, op_string=None, value=None, *, filter=None):
        if filter is not None:
            f = (filter.field_path, filter.op_string, filter.value)
        else:
            f = (field_path, op_string, value)
        return _FakeQuery(self._col, [*self._filters, f])

    def stream(self):
        for snap in self._col.stream():
            d = snap.to_dict() or {}
            ok = True
            for fp, op, val in self._filters:
                cur = d.get(fp)
                if op == "==":
                    ok = cur == val
                else:
                    raise NotImplementedError(op)
                if not ok:
                    break
            if ok:
                yield snap


class _FakeCollectionRef:
    def __init__(self, db: FakeFirestoreClient, path: tuple[str, ...]):
        self._db = db
        self._path = path

    def document(self, doc_id: str) -> _FakeDocRef:
        return _FakeDocRef(self._db, (*self._path, str(doc_id)))

    def where(self, field_path=None, op_string=None, value=None, *, filter=None):
        return _FakeQuery(self, []).where(field_path, op_string, value, filter=filter)

    def stream(self):
        plen = len(self._path)
        for k, v in list(self._db._docs.items()):
            if len(k) == plen + 1 and k[:plen] == self._path:
                self._db.read_count += 1
                yield _FakeSnapshot(_FakeDocRef(self._db, k), v)


class _FakeBatch:
    def __init__(self):
        self._ops: list[tuple[str, _FakeDocRef, Any, bool]] = []

    def set(self, ref: _FakeDocRef, data: dict[str, Any], merge: bool = False):
        self._ops.append(("set", ref, data, merge))

    def delete(self, ref: _FakeDocRef):
        self._ops.append(("delete", ref, None, False))

    def commit(self):
        for kind, ref, data, merge in self._ops:
            if kind == "set":
                ref.set(data, merge=merge)
            else:
                ref.delete()
        self._ops.clear()


class FakeFirestoreClient:
    def __init__(self):
        self._docs: dict[tuple[str, ...], dict[str, Any]] = {}
        self.read_count = 0
        self.write_count = 0

    def collection(self, name: str) -> _FakeCollectionRef:
        return _FakeCollectionRef(self, (name,))

    def batch(self) -> _FakeBatch:
        return _FakeBatch()


class _FakeGCSBlob:
    def __init__(self, bucket: FakeGCSBucket, name: str):
        self._bucket = bucket
        self.name = name
        self.content_type = None

    @property
    def size(self) -> int | None:
        raw = self._bucket._objects.get(self.name)
        return len(raw) if raw is not None else None

    def upload_from_string(self, data: bytes | str, content_type: str | None = None):
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._bucket._objects[self.name] = raw
        self.content_type = content_type

    def download_as_bytes(self, start: int | None = None, end: int | None = None) -> bytes:
        from google.api_core.exceptions import NotFound

        if self.name not in self._bucket._objects:
            raise NotFound(self.name)
        raw = self._bucket._objects[self.name]
        if start is not None and end is not None:
            return raw[start : end + 1]
        return raw

    def exists(self) -> bool:
        return self.name in self._bucket._objects

    def delete(self):
        from google.api_core.exceptions import NotFound

        if self.name not in self._bucket._objects:
            raise NotFound(self.name)
        del self._bucket._objects[self.name]

    def generate_signed_url(self, **kwargs) -> str:
        if self._bucket.fail_signing:
            raise RuntimeError("no private key / token creator missing")
        return f"https://storage.googleapis.com/{self._bucket.name}/{self.name}?X-Goog-Signature=fake"


class FakeGCSBucket:
    def __init__(self, name: str = "test-bucket", fail_signing: bool = False):
        self.name = name
        self.fail_signing = fail_signing
        self._objects: dict[str, bytes] = {}
        self.client = self

    def blob(self, name: str) -> _FakeGCSBlob:
        return _FakeGCSBlob(self, name)

    def get_blob(self, name: str) -> _FakeGCSBlob | None:
        return _FakeGCSBlob(self, name) if name in self._objects else None

    def list_blobs(self, bucket, prefix: str = ""):
        return [
            _FakeGCSBlob(self, k)
            for k in sorted(self._objects)
            if k.startswith(prefix)
        ]

    def delete_blobs(self, blobs):
        for b in blobs:
            self._objects.pop(b.name, None)

    def bucket(self, name: str):
        return self


def _make_epub_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", "<container/>")
    return buf.getvalue()


def _reload_server(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("STORY_APP_DB", str(tmp_path / "storyteller.db"))
    monkeypatch.setenv("STORY_COST_DB", str(tmp_path / "costs.db"))
    monkeypatch.setenv("STORY_LOGS", str(tmp_path / "logs"))
    monkeypatch.setenv("STORY_WORK", str(tmp_path / "work"))
    import webapp.db as db_mod
    importlib.reload(db_mod)
    import webapp.server as server_mod
    server_mod = importlib.reload(server_mod)
    server_mod.db.init()
    return server_mod


# ==============================================================================
# 1. Auth tests (webapp/auth.py + webapp/server.py)
# ==============================================================================

def test_auth_firebase_bearer_cookie_fail_closed_and_exempt(monkeypatch, tmp_path):
    monkeypatch.setenv("STORY_BACKEND", "sqlite")
    monkeypatch.setenv("STORY_STORAGE", "local")
    monkeypatch.setenv("STORY_AUTH_MODE", "firebase")
    monkeypatch.setenv("STORYTELLER_ALLOWED_EMAILS", "")
    monkeypatch.delenv("STORYTELLER_API_TOKEN", raising=False)

    server = _reload_server(monkeypatch, tmp_path)
    import webapp.auth as auth_mod

    tokens = {
        "valid-alice": {"uid": "u1", "email": "alice@example.com", "email_verified": True},
        "unverified-alice": {"uid": "u1", "email": "alice@example.com", "email_verified": False},
        "valid-stranger": {"uid": "u2", "email": "stranger@example.com", "email_verified": True},
    }
    cookies = {
        "cookie-alice": {"uid": "u1", "email": "alice@example.com", "email_verified": True},
    }

    def fake_verify_id(tok):
        if tok not in tokens:
            raise ValueError("bad token")
        return tokens[tok]

    def fake_verify_cookie(ck):
        if ck not in cookies:
            raise ValueError("bad cookie")
        return cookies[ck]

    def fake_create_cookie(tok, expires_in=None):
        assert tok == "valid-alice"
        return "cookie-alice"

    monkeypatch.setattr(auth_mod, "verify_id_token", fake_verify_id)
    monkeypatch.setattr(auth_mod, "verify_session_cookie", fake_verify_cookie)
    monkeypatch.setattr(auth_mod, "create_session_cookie", fake_create_cookie)

    client = TestClient(server.app)

    # Exempt endpoints work unauthenticated.
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["auth_mode"] == "firebase"
    assert client.get("/static/auth.js").status_code == 200

    # Protected endpoints return 401 when unauthenticated.
    r = client.get("/api/books")
    assert r.status_code == 401
    assert r.json() == {"detail": "unauthenticated"}
    assert client.get("/api/auth/me").status_code == 401

    # Fail-closed when STORYTELLER_ALLOWED_EMAILS is empty!
    r = client.get("/api/books", headers={"Authorization": "Bearer valid-alice"})
    assert r.status_code == 403
    assert r.json() == {"detail": "not_authorized", "email": "alice@example.com"}

    # Now configure allowlist.
    monkeypatch.setenv("STORYTELLER_ALLOWED_EMAILS", "alice@example.com, bob@example.com")

    # Invalid token -> 401.
    assert client.get("/api/books", headers={"Authorization": "Bearer bogus"}).status_code == 401

    # Unverified email -> 403.
    r = client.get("/api/books", headers={"Authorization": "Bearer unverified-alice"})
    assert r.status_code == 403
    assert r.json()["detail"] == "not_authorized"

    # Non-allowlisted user -> 403.
    r = client.get("/api/books", headers={"Authorization": "Bearer valid-stranger"})
    assert r.status_code == 403
    assert r.json() == {"detail": "not_authorized", "email": "stranger@example.com"}

    # Allowlisted + verified Bearer -> 200.
    r = client.get("/api/auth/me", headers={"Authorization": "Bearer valid-alice"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "email": "alice@example.com", "auth_mode": "firebase"}
    assert client.get("/api/books", headers={"Authorization": "Bearer valid-alice"}).status_code == 200

    # POST /api/auth/session rejects stranger with 403 and no cookie.
    r = client.post("/api/auth/session", json={"idToken": "valid-stranger"})
    assert r.status_code == 403
    assert "__session" not in r.headers.get("set-cookie", "")

    # POST /api/auth/session mints 14-day HttpOnly Secure SameSite=Lax __session cookie.
    r = client.post("/api/auth/session", json={"idToken": "valid-alice"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "email": "alice@example.com", "auth_mode": "firebase"}
    sc = r.headers.get("set-cookie", "")
    assert "__session=cookie-alice" in sc
    assert "HttpOnly" in sc
    assert "Secure" in sc
    assert "samesite=lax" in sc.lower()
    assert "Max-Age=1209600" in sc

    # Subsequent requests authenticate via __session cookie alone.
    r = client.get("/api/auth/me", cookies={"__session": "cookie-alice"})
    assert r.status_code == 200
    assert r.json()["email"] == "alice@example.com"
    assert client.get("/api/books", cookies={"__session": "cookie-alice"}).status_code == 200
    assert client.get("/api/books", cookies={"__session": "expired-cookie"}).status_code == 401

    # DELETE /api/auth/session & POST /api/auth/logout clear __session cookie.
    for method, url in (("DELETE", "/api/auth/session"), ("POST", "/api/auth/logout")):
        r = client.request(method, url)
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        assert "__session=" in r.headers.get("set-cookie", "")


def test_scoped_api_token_allowed_only_on_three_routes(monkeypatch, tmp_path):
    monkeypatch.setenv("STORY_BACKEND", "sqlite")
    monkeypatch.setenv("STORY_STORAGE", "local")
    monkeypatch.setenv("STORY_AUTH_MODE", "firebase")
    monkeypatch.setenv("STORYTELLER_ALLOWED_EMAILS", "alice@example.com")
    monkeypatch.setenv("STORYTELLER_API_TOKEN", "machine-secret-token-xyz")

    server = _reload_server(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "start_processing", lambda book_id: None)
    import webapp.auth as auth_mod
    monkeypatch.setattr(auth_mod, "verify_id_token", lambda tok: (_ for _ in ()).throw(ValueError("not fb")))

    client = TestClient(server.app)
    hdr = {"Authorization": "Bearer machine-secret-token-xyz"}

    # Allowed routes succeed: GET /api/history, GET /api/history/export, POST /api/books.
    assert client.get("/api/history", headers=hdr).status_code == 200
    assert client.get("/api/history/export", headers=hdr).status_code == 200
    r = client.post(
        "/api/books",
        headers=hdr,
        files={"file": ("demo.epub", _make_epub_bytes(), "application/epub+zip")},
        data={"title": "Demo", "author": "Author", "style": "watercolor", "words_per_page": "200"},
    )
    assert r.status_code == 200
    bid = r.json()["id"]

    # Every other /api/* endpoint MUST reject the machine token with 403!
    for method, url in (
        ("GET", "/api/books"),
        ("GET", f"/api/books/{bid}"),
        ("DELETE", f"/api/books/{bid}"),
        ("GET", "/api/auth/me"),
        ("GET", "/api/vocab"),
        ("GET", "/api/kids"),
        ("GET", "/api/styles"),
        ("POST", f"/api/books/{bid}/bake"),
    ):
        resp = client.request(method, url, headers=hdr)
        assert resp.status_code == 403, f"expected 403 on {method} {url}, got {resp.status_code}"

    # Wrong token -> 401.
    assert client.get("/api/history/export", headers={"Authorization": "Bearer wrong"}).status_code == 401


# ==============================================================================
# 2. Storage tests (webapp/storage.py + EPUB signed URL / fallback + log tail)
# ==============================================================================

def test_storage_local_gzip_and_dir_sync(tmp_path):
    from webapp.storage import LocalStorage

    store = LocalStorage(tmp_path / "bucket")
    store.put_bytes("books/1/cover.webp", b"WEBPdata", content_type="image/webp")
    assert store.exists("books/1/cover.webp")
    assert store.size("books/1/cover.webp") == 8
    assert store.get_bytes("books/1/cover.webp") == b"WEBPdata"

    payload = {"pages": [{"idx": 0, "text": "Hello world"}]}
    store.put_json_gz("books/1/pages_bundle.json.gz", payload)
    raw = store.get_bytes("books/1/pages_bundle.json.gz")
    assert raw[:2] == b"\x1f\x8b"
    assert store.get_json_gz("books/1/pages_bundle.json.gz") == payload

    src_dir = tmp_path / "sessions_src"
    (src_dir / "nested").mkdir(parents=True)
    (src_dir / "conv1.json").write_text('{"turn": 1}')
    (src_dir / "nested" / "state.bin").write_bytes(b"\x01\x02\x03")
    assert store.sync_dir_to_storage(src_dir, "agent_sessions/book_1/") == 2

    dst_dir = tmp_path / "sessions_dst"
    assert store.sync_dir_from_storage("agent_sessions/book_1/", dst_dir) == 2
    assert (dst_dir / "conv1.json").read_text() == '{"turn": 1}'
    assert (dst_dir / "nested" / "state.bin").read_bytes() == b"\x01\x02\x03"

    assert store.delete_prefix("agent_sessions/book_1/") == 2
    assert store.list_keys("agent_sessions/book_1/") == []


def test_gcs_epub_signed_url_redirect_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("STORY_BACKEND", "sqlite")
    monkeypatch.setenv("STORY_STORAGE", "gcs")
    monkeypatch.setenv("STORY_AUTH_MODE", "none")

    from webapp import storage as storage_mod

    fake_bucket = FakeGCSBucket(fail_signing=False)
    gcs_store = storage_mod.GCSStorage("test-bucket", client=fake_bucket)
    storage_mod.set_storage_for_tests(gcs_store)
    try:
        server = _reload_server(monkeypatch, tmp_path)
        assert server.MAX_BOOK_BYTES == 31457280

        bid = server.db.create_book("My Book", "Author", "my.epub", "watercolor", 200,
                                    "application/epub+zip", _make_epub_bytes())
        epub_bytes = b"PK\x03\x04fake-epub-content"
        gcs_store.put_bytes(storage_mod.epub_key(bid), epub_bytes, content_type="application/epub+zip")
        client = TestClient(server.app)

        # 1. With signing available -> 302 redirect to V4 signed URL.
        r = client.get(f"/api/books/{bid}/epub/file", follow_redirects=False)
        assert r.status_code == 302
        assert "X-Goog-Signature=fake" in r.headers["location"]

        # 2. Without signing (no token creator), <= 30 MiB -> direct streaming fallback.
        fake_bucket.fail_signing = True
        r = client.get(f"/api/books/{bid}/epub/file", follow_redirects=False)
        assert r.status_code == 200
        assert r.content == epub_bytes
        assert "My-Book.epub" in r.headers["content-disposition"]

        # 3. Without signing and > 30 MiB -> 503 with actionable IAM note.
        monkeypatch.setattr(gcs_store, "size", lambda key: 35 * 1024 * 1024)
        r = client.get(f"/api/books/{bid}/epub/file", follow_redirects=False)
        assert r.status_code == 503
        assert "serviceAccountTokenCreator" in r.json()["detail"]

        # 4. GCS bake log tail via WorkerLogTee + /api/books/{id}/bake/log.
        from webapp.jobs import WorkerLogTee

        with WorkerLogTee("bake", bid, flush_interval_s=0.0):
            print("line-1-start")
            print("line-2-done")
        r = client.get(f"/api/books/{bid}/bake/log?lines=10")
        assert r.status_code == 200
        assert "line-1-start" in r.json()["lines"]
        assert "line-2-done" in r.json()["lines"]
    finally:
        storage_mod.set_storage_for_tests(None)


# ==============================================================================
# 3. FirestoreStore full parity + pages_bundle fast-path cache
# ==============================================================================

def test_firestore_store_full_lifecycle_and_pages_bundle(monkeypatch, tmp_path):
    from webapp import db, db_firestore, storage as storage_mod

    fake_fs = FakeFirestoreClient()
    local_store = storage_mod.LocalStorage(tmp_path / "gcs")
    fs_store = db_firestore.FirestoreStore(client=fake_fs, store=local_store)

    monkeypatch.setenv("STORY_BACKEND", "firestore")
    monkeypatch.setenv("STORY_STORAGE", "gcs")
    db_firestore.set_store_for_tests(fs_store)
    storage_mod.set_storage_for_tests(local_store)
    try:
        assert db.backend_name() == "firestore"
        db.init()

        # Book creation & file storage in GCS.
        epub = _make_epub_bytes()
        bid = db.create_book("", "", "alice.epub", "watercolor", 200, "application/epub+zip", epub)
        assert bid == 1
        assert db.get_book_file(bid) == ("application/epub+zip", epub)
        changed = db.fill_metadata(bid, title="Alice", author="Lewis Carroll")
        assert changed == {"title": "Alice", "author": "Lewis Carroll"}
        assert db.get_book(bid)["title"] == "Alice"

        # Registry, chapters, pages + GCS pages_bundle fast-path!
        db.save_registry(bid, {"entities": [{"id": "alice", "name": "Alice", "variants": [{"id": "default"}]}]})
        assert db.get_registry(bid)["entities"][0]["id"] == "alice"

        db.add_chapter(bid, 0, "Ch 1", 0, [{"entity_id": "alice", "variant_id": "default"}])
        db.add_page(bid, 0, 0, "Rabbit Hole", "Down the rabbit hole.", "meadow", "Alice falls",
                    [{"entity_id": "alice", "variant_id": "default"}], image_anchor="rabbit hole")
        db.add_page(bid, 1, 0, "Pool of Tears", "Curiouser and curiouser.", "hall", "Alice grows",
                    [{"entity_id": "alice", "variant_id": "default"}])
        db.set_num_pages(bid, 2)

        bundle = db.rebuild_pages_bundle(bid)
        assert len(bundle) == 2
        assert local_store.exists(storage_mod.pages_bundle_key(bid))

        reads_before = fake_fs.read_count
        pages = db.get_pages(bid)
        assert [p["idx"] for p in pages] == [0, 1]
        assert fake_fs.read_count == reads_before  # 0 Firestore reads from GCS fast-path!

        # Mutating page text invalidates bundle and refreshes cleanly.
        db.update_page_text(bid, 0, "Updated text.")
        assert not local_store.exists(storage_mod.pages_bundle_key(bid))
        assert db.get_pages(bid)[0]["read_text"] == "Updated text."
        assert local_store.exists(storage_mod.pages_bundle_key(bid))

        # Sheets, cover, scenes + cached O(1) scene_progress.
        db.save_sheet(bid, "alice", "default", b"SHEET_WEBP")
        db.save_sheet(bid, "alice", "__aboard", b"SYNTH_WEBP")
        assert db.get_sheet(bid, "alice", "default") == b"SHEET_WEBP"
        assert db.get_any_sheet(bid, "alice", exclude_variant_id="other") == b"SHEET_WEBP"
        assert db.has_sheet(bid, "alice", "default")

        db.save_cover(bid, b"COVER_WEBP", prompt="cover prompt", cast=["alice"])
        assert db.get_cover(bid) == b"COVER_WEBP"
        assert bid in db.books_with_covers()
        assert db.cover_meta(bid)["prompt"] == "cover prompt"

        db.scene_set_status(bid, 0, "generating")
        assert db.scene_progress(bid) == {"generating": 1}
        db.scene_store(bid, 0, b"SCENE0", 4.5, trace=json.dumps({"attempts": [1]}))
        assert db.scene_data(bid, 0) == b"SCENE0"
        assert db.scene_progress(bid) == {"done": 1}
        assert db.scene_trace(bid, 0) == {"attempts": [1]}

        # Debug history: prompts/critiques live in GCS gz JSON, not Firestore doc!
        gid = db.next_gen_id(bid, 0)
        assert gid == 1
        critique = json.dumps({"issues": ["hat wrong"], "spec_error": {"layer": "brief", "note": "hat"}, "fix_hint": "fix hat"})
        db.scene_attempt_add(bid, 0, gid, 1, "fresh", "LONG PROMPT TEXT", b"ATT1_IMG", critique, 3.0, 3.5)
        db.scene_gen_add(bid, 0, gid, "Alice falls", json.dumps({"alice": "curious"}), 1, 3.0)
        hist = db.scene_history(bid, 0)
        assert len(hist) == 1
        assert hist[0]["attempts"][0]["prompt"] == "LONG PROMPT TEXT"
        assert hist[0]["attempts"][0]["critique"]["issues"] == ["hat wrong"]
        assert db.scene_attempt_image(bid, 0, gid, 1) == ("image/webp", b"ATT1_IMG")
        assert db.page_attempt_rows(bid) == [{"idx": 0, "chosen": 1, "score": 3.0, "n": 1}]

        # Batch bake scratch blobs pruned on done=1.
        db.bake_upsert(bid, "baking", round=0, total_pages=2)
        db.bps_init(bid, [0, 1])
        db.bps_save(bid, 1, status="drafting", draft_blob=b"DRAFT1", best_blob=b"BEST1")
        assert db.bps_get(bid, 1)["draft_blob"] == b"DRAFT1"
        assert local_store.exists(storage_mod.batch_draft_key(bid, 1))
        db.bps_save(bid, 1, status="done", done=1)
        assert not local_store.exists(storage_mod.batch_draft_key(bid, 1))
        assert not local_store.exists(storage_mod.batch_best_key(bid, 1))

        # Continuity reviews stored gzipped in GCS with Firestore summary.
        rid = db.review_add(bid, 0, 1, {"kind": "picture", "summary": "minor drift",
                                        "continuity_issues": [{"id": 1}],
                                        "page_edits": [{"idx": 0, "action": "revise"}]})
        revs = db.reviews_for_book(bid)
        assert len(revs) == 1 and revs[0]["summary"] == "minor drift" and revs[0]["n_edits"] == 1
        db.review_mark_applied(bid, rid, {"redraws": [0]})
        full_rev = db.review_get(bid, rid)
        assert full_rev["applied"] == {"redraws": [0]}
        assert full_rev["review"]["summary"] == "minor drift"

        # Reading history + progress.
        db.set_progress(bid, 1)
        db.log_reading(bid, 0)
        db.log_reading(bid, 1)
        assert len(db.reading_history()) == 1
        assert db.reading_history()[0]["max_pos"] == 1

        # Kids & vocab + book delete cascade semantics.
        kid = db.kid_add("Sam")
        v1 = db.vocab_add(bid, "curiouser", context="Curiouser!", page=1, kid_id=kid["id"])
        v2 = db.vocab_add(bid, "unassigned", context="Loose word", page=0, kid_id=None)
        assert v1["new"] and v2["new"]
        db.vocab_record_review(v1["id"], bid, '{"s":1}', time.time() + 3600, 3, "{}", time.time())
        assert db.vocab_get(v1["id"])["reviews"] == 1

        # Deleting book removes unassigned vocab but keeps kid's vocab (book_id -> None).
        db.delete_book(bid)
        assert db.get_book(bid) is None
        assert db.vocab_get(v2["id"]) is None
        kept = db.vocab_get(v1["id"])
        assert kept is not None and kept["book_id"] is None
        assert local_store.list_keys(f"books/{bid}/") == []
    finally:
        db_firestore.set_store_for_tests(None)
        storage_mod.set_storage_for_tests(None)


# ==============================================================================
# 4. Costs Firestore rollups + Define cloud ADC cache
# ==============================================================================

def test_costs_firestore_rollups_and_budget(monkeypatch):
    from pipeline import costs, costs_firestore

    fake_fs = FakeFirestoreClient()
    costs_firestore.set_client_for_tests(fake_fs)
    monkeypatch.setenv("STORY_BACKEND", "firestore")
    monkeypatch.setenv("STORY_BOOK_BUDGET_USD", "1.0")
    try:
        # Record 3 interactive calls + 1 batch call on book:7 and 1 legacy /data/work/7 call.
        for _ in range(3):
            costs.record("gemini-helium", "text", 10_000, 2_000, run="book:7")
        costs.record("gemini-nano-banana-3", "image", 5_000, 0, images=1, image_tokens=1120,
                     run="book:7", batch=True)
        costs.record("gemini-helium", "text", 10_000, 2_000, run="/data/work/7")

        # 5 calls collapse into ONLY 3 rollup docs!
        docs = list(fake_fs.collection(costs_firestore.COLLECTION).stream())
        assert len(docs) == 3

        rep = costs.book_report(7)
        assert rep["images"] == 1
        assert rep["text_usd"] > 0
        assert rep["image_usd"] > 0
        assert rep["batch_saved_usd"] > 0
        assert "gemini-helium" in costs.report("book:7")

        # Tight budget blocks non-batch call, still allows batch=True recording.
        monkeypatch.setenv("STORY_BOOK_BUDGET_USD", "0.0001")
        with pytest.raises(costs.BudgetExceeded):
            costs.record("gemini-helium", "text", 10_000, 2_000, run="book:7")
        assert costs.record("gemini-nano-banana-3", "image", 1_000, 0, images=1, image_tokens=1120,
                            run="book:7", batch=True) > 0
    finally:
        costs_firestore.set_client_for_tests(None)


def test_define_uses_adc_firestore_in_cloud_mode(monkeypatch):
    monkeypatch.setenv("STORY_BACKEND", "firestore")
    monkeypatch.delenv("STORY_FIRESTORE_PROJECT", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "storyteller-294")

    import webapp.define as define_mod
    define_mod = importlib.reload(define_mod)
    assert define_mod.backend() == "firestore"

    fake_fs = FakeFirestoreClient()
    captured = {}

    class FakeFirestoreCache:
        def __init__(self, project, database, collection):
            captured["project"] = project
            captured["database"] = database
            captured["collection"] = collection
            self._col = fake_fs.collection(collection)

        def get(self, key):
            snap = self._col.document(key).get()
            return snap.to_dict() if snap.exists else None

        def put(self, key, rec):
            self._col.document(key).set(rec)

    monkeypatch.setattr(define_mod, "FirestoreCache", FakeFirestoreCache)
    monkeypatch.setattr(define_mod, "_cache", None)
    calls = []
    monkeypatch.setattr(
        define_mod.gem,
        "text_json",
        lambda *a, **k: (calls.append(1) or {"definition": "thin soup", "part_of_speech": "noun", "example": "Warm gruel."}),
    )

    first = define_mod.define("gruel", "A bowl of gruel.")
    second = define_mod.define("gruel", "A bowl of gruel.")
    assert captured == {"project": "storyteller-294", "database": "(default)", "collection": "vocab_definitions"}
    assert (first["cached"], second["cached"]) == (False, True)
    assert len(calls) == 1


# ==============================================================================
# 5. Cloud Run Jobs Dispatcher
# ==============================================================================

def test_cloud_run_jobs_dispatcher_launch_cancel_and_restart_safety(monkeypatch, tmp_path):
    from webapp import db, db_firestore, jobs, storage as storage_mod

    fake_fs = FakeFirestoreClient()
    local_store = storage_mod.LocalStorage(tmp_path / "gcs")
    db_firestore.set_store_for_tests(db_firestore.FirestoreStore(client=fake_fs, store=local_store))
    storage_mod.set_storage_for_tests(local_store)
    monkeypatch.setenv("STORY_BACKEND", "firestore")
    monkeypatch.setenv("STORY_STORAGE", "gcs")
    monkeypatch.setenv("STORY_JOB_RUNNER", "cloudrun")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "storyteller-294")
    monkeypatch.setenv("STORY_GCP_REGION", "us-west1")

    launched_reqs = []
    cancelled_reqs = []

    class FakeJobsClient:
        def run_job(self, request):
            launched_reqs.append(request)
            return SimpleNamespace(
                metadata=SimpleNamespace(name=f"{request.name}/executions/exec-{len(launched_reqs)}")
            )

    class FakeExecutionsClient:
        def cancel_execution(self, request):
            cancelled_reqs.append(request)
            return SimpleNamespace()

    dispatcher = jobs.CloudRunJobDispatcher(
        jobs_client=FakeJobsClient(),
        executions_client=FakeExecutionsClient(),
    )
    jobs.set_dispatcher_for_tests(dispatcher)
    try:
        assert jobs.is_cloudrun() is True
        bid = db.create_book("T", "A", "t.epub", "watercolor", 200, "application/epub+zip", _make_epub_bytes())

        exec_p = dispatcher.launch("process", bid)
        exec_b = dispatcher.launch("bake", bid)
        assert exec_p == "projects/storyteller-294/locations/us-west1/jobs/storyteller-process/executions/exec-1"
        assert exec_b == "projects/storyteller-294/locations/us-west1/jobs/storyteller-bake/executions/exec-2"
        assert list(launched_reqs[0].overrides.container_overrides[0].args) == ["-m", "webapp.process", str(bid)]
        assert list(launched_reqs[1].overrides.container_overrides[0].args) == ["-m", "webapp.batch_bake", str(bid)]

        # Restart safety: interrupt_running_jobs leaves Cloud Run executions untouched!
        assert db.interrupt_running_jobs() == 0

        # Cancel only bake.
        cancelled = dispatcher.cancel(bid, {"bake"})
        assert cancelled == ["bake"]
        assert len(cancelled_reqs) == 1
        assert cancelled_reqs[0].name == exec_b
        by_kind = {j["kind"]: j["status"] for j in db.jobs_for_book(bid)}
        assert by_kind == {"process": "running", "bake": "cancelled"}
    finally:
        jobs.set_dispatcher_for_tests(None)
        db_firestore.set_store_for_tests(None)
        storage_mod.set_storage_for_tests(None)


def test_story_cloud_run_jobs_env_flag_alias(monkeypatch):
    from webapp import jobs

    monkeypatch.delenv("STORY_JOB_RUNNER", raising=False)
    monkeypatch.setenv("STORY_CLOUD_RUN_JOBS", "1")
    assert jobs.job_runner_mode() == "cloudrun"
    monkeypatch.setenv("STORY_JOB_RUNNER", "local")
    assert jobs.job_runner_mode() == "local"


# ==============================================================================
# 6. Idempotent Data Migrator (scripts/migrate_to_cloud.py)
# ==============================================================================

def test_migrator_dry_run_idempotent_and_verify(tmp_path, monkeypatch):
    # Build realistic temp SQLite storyteller.db, costs.db, and epubs dir.
    monkeypatch.setenv("STORY_BACKEND", "sqlite")
    monkeypatch.setenv("STORY_STORAGE", "local")
    monkeypatch.setenv("STORY_APP_DB", str(tmp_path / "storyteller.db"))
    monkeypatch.setenv("STORY_COST_DB", str(tmp_path / "costs.db"))

    import pipeline.costs as costs_mod
    import webapp.db as db_mod
    importlib.reload(db_mod)
    importlib.reload(costs_mod)
    db_mod.init()

    bid = db_mod.create_book("Treasure Island", "R.L. Stevenson", "ti.epub", "watercolor", 200,
                             "application/epub+zip", _make_epub_bytes())
    db_mod.save_registry(bid, {"entities": [{"id": "jim", "name": "Jim", "variants": [{"id": "default"}]}]})
    db_mod.add_chapter(bid, 0, "The Old Sea-dog", 0, [])
    db_mod.add_page(bid, 0, 0, "Inn", "Admiral Benbow.", "inn", "Jim watches door", [])
    db_mod.set_num_pages(bid, 1)
    db_mod.save_sheet(bid, "jim", "default", b"JIM_SHEET")
    db_mod.scene_store(bid, 0, b"SCENE_0_WEBP", 4.6, trace='{"ok":true}')
    db_mod.save_cover(bid, b"COVER_WEBP", prompt="pirate ship", cast=["jim"])
    db_mod.scene_gen_add(bid, 0, 1, "brief", "{}", 1, 4.6)
    db_mod.scene_attempt_add(bid, 0, 1, 1, "fresh", "huge prompt", b"ATT_WEBP", '{"issues":[]}', 4.6, 4.8)
    db_mod.review_add(bid, 0, 0, {"kind": "picture", "summary": "ok", "continuity_issues": [], "page_edits": []})
    db_mod.bake_upsert(bid, "done", round=1, total_pages=1, done_pages=1)
    db_mod.bps_init(bid, [0])
    db_mod.bps_save(bid, 0, status="done", done=1, best_blob=b"STALE_BEST", draft_blob=b"STALE_DRAFT")
    db_mod.set_progress(bid, 0)
    db_mod.log_reading(bid, 0)
    db_mod.log_reading(bid, 0)
    kid = db_mod.kid_add("Leo")
    v = db_mod.vocab_add(bid, "schooner", context="A fast schooner.", page=0, kid_id=kid["id"])
    db_mod.vocab_record_review(v["id"], bid, "{}", time.time(), 3, "{}", time.time())
    db_mod.definition_put("schooner~abc", {"word": "schooner", "definition": "a sailing ship"})
    db_mod.save_style_sample("watercolor", b"SAMPLE_WEBP")

    # Costs DB with 4 rows collapsing into 2 rollups.
    costs_mod.record("gemini-helium", "text", 1000, 200, run=f"book:{bid}")
    costs_mod.record("gemini-helium", "text", 2000, 400, run=f"book:{bid}")
    costs_mod.record("gemini-nano-banana-3", "image", 500, 0, images=1, image_tokens=1120,
                     run=f"/data/work/{bid}", batch=True)
    costs_mod.record("gemini-nano-banana-3", "image", 500, 0, images=1, image_tokens=1120,
                     run=f"/data/work/{bid}", batch=True)

    epubs_dir = tmp_path / "epubs"
    epubs_dir.mkdir()
    (epubs_dir / f"book{bid}.epub").write_bytes(b"PK\x03\x04built-epub")

    # Source vocab Firestore with 2 docs.
    src_vocab_fs = FakeFirestoreClient()
    src_vocab_fs.collection("vocab_definitions").document("gruel~111").set({"word": "gruel", "definition": "porridge"})
    src_vocab_fs.collection("vocab_definitions").document("cove~222").set({"word": "cove", "definition": "small bay"})

    import scripts.migrate_to_cloud as mig

    dst_fs = FakeFirestoreClient()
    dst_bucket = FakeGCSBucket("storyteller-294-media")

    # 1. Dry run writes NOTHING.
    dry_stats = mig.MigrationStats()
    dry_batcher = mig.FirestoreBatcher(dst_fs, dry_run=True)
    dry_uploader = mig.GCSUploader(dst_bucket, dry_run=True)
    mig.migrate_storyteller_db(tmp_path / "storyteller.db", dst_fs, dry_uploader, dry_batcher, dry_stats)
    mig.migrate_costs_db(tmp_path / "costs.db", dst_fs, dry_uploader, dry_batcher, dry_stats)
    mig.migrate_epubs_dir(epubs_dir, dry_uploader, dry_stats)
    mig.migrate_vocab_definitions(src_vocab_fs, dst_fs, dry_batcher, dry_stats)
    dry_batcher.flush()
    dry_uploader.flush()
    assert dst_fs.write_count == 0
    assert len(dst_bucket._objects) == 0
    assert dry_stats.stale_bps_blobs_skipped == 2  # skipped STALE_BEST + STALE_DRAFT!

    # 2. Real run migrates everything cleanly.
    stats1 = mig.MigrationStats()
    batcher1 = mig.FirestoreBatcher(dst_fs, dry_run=False)
    uploader1 = mig.GCSUploader(dst_bucket, dry_run=False, workers=4)
    uploader1.preload_existing()
    mig.migrate_storyteller_db(tmp_path / "storyteller.db", dst_fs, uploader1, batcher1, stats1)
    mig.migrate_costs_db(tmp_path / "costs.db", dst_fs, uploader1, batcher1, stats1)
    mig.migrate_epubs_dir(epubs_dir, uploader1, stats1)
    mig.migrate_vocab_definitions(src_vocab_fs, dst_fs, batcher1, stats1)
    batcher1.flush()
    uploader1.flush()

    assert stats1.stale_bps_blobs_skipped == 2
    assert stats1.cost_rows_archived == 4
    assert stats1.cost_rollups_written == 2
    assert stats1.vocab_defs_copied == 3  # 1 local SQLite + 2 source Firestore
    assert uploader1.uploaded > 0
    assert "archives/costs_legacy.jsonl.gz" in dst_bucket._objects
    assert f"epubs/book{bid}.epub" in dst_bucket._objects
    assert f"books/{bid}/pages_bundle.json.gz" in dst_bucket._objects
    assert not any("/batch/" in k for k in dst_bucket._objects)

    # Verify counters synced.
    assert dst_fs.collection("counters").document("books").get().to_dict()["value"] == bid
    assert dst_fs.collection("counters").document("kids").get().to_dict()["value"] == kid["id"]

    # 3. Verify passes with zero issues.
    problems = mig.verify_migration(
        tmp_path / "storyteller.db", tmp_path / "costs.db", epubs_dir, dst_fs, dst_bucket, src_vocab_fs
    )
    assert problems == []

    # 4. Second run is 100% idempotent (0 GCS re-uploads!).
    stats2 = mig.MigrationStats()
    batcher2 = mig.FirestoreBatcher(dst_fs, dry_run=False)
    uploader2 = mig.GCSUploader(dst_bucket, dry_run=False, workers=4)
    uploader2.preload_existing()
    mig.migrate_storyteller_db(tmp_path / "storyteller.db", dst_fs, uploader2, batcher2, stats2)
    mig.migrate_costs_db(tmp_path / "costs.db", dst_fs, uploader2, batcher2, stats2)
    mig.migrate_epubs_dir(epubs_dir, uploader2, stats2)
    mig.migrate_vocab_definitions(src_vocab_fs, dst_fs, batcher2, stats2)
    batcher2.flush()
    uploader2.flush()
    assert uploader2.uploaded == 0
    assert uploader2.skipped == uploader1.uploaded
