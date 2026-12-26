"""Binary/artifact object storage abstraction for Storyteller (local disk vs GCS).

Controlled by:
  * ``STORY_STORAGE=local|gcs`` (default ``local``)
  * ``STORY_GCS_BUCKET`` (default ``storyteller-294-media``)

All WebP illustrations, uploaded source EPUBs/PDFs, built EPUBs, gzipped cold
debug JSON payloads, cached ``pages_bundle.json.gz`` reader bundles, Cloud Run
Job logs, and ``agent_sessions`` directories flow through this module in cloud
mode so Cloud Run containers remain stateless and Firestore stays tiny.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def storage_mode() -> str:
    raw = os.environ.get("STORY_STORAGE", "local").strip().lower()
    return "gcs" if raw == "gcs" else "local"


def is_gcs() -> bool:
    return storage_mode() == "gcs"


def gcs_bucket_name() -> str:
    return os.environ.get("STORY_GCS_BUCKET", "storyteller-294-media").strip()


def _safe_seg(value: Any) -> str:
    s = str(value or "").strip()
    s = _SAFE_SEGMENT_RE.sub("_", s).strip("_")
    return s or "default"


# ---- canonical object keys ----

def book_source_key(book_id: int, mime: str | None = None, filename: str | None = None) -> str:
    is_pdf = (mime == "application/pdf") or (filename or "").lower().endswith(".pdf")
    ext = "pdf" if is_pdf else "epub"
    return f"books/{int(book_id)}/source.{ext}"


def book_cover_key(book_id: int) -> str:
    return f"books/{int(book_id)}/cover.webp"


def scene_key(book_id: int, idx: int) -> str:
    return f"books/{int(book_id)}/scenes/{int(idx)}.webp"


def sheet_key(book_id: int, entity_id: str, variant_id: str) -> str:
    return f"books/{int(book_id)}/sheets/{_safe_seg(entity_id)}/{_safe_seg(variant_id)}.webp"


def scene_attempt_image_key(book_id: int, idx: int, gen_id: int, attempt: int) -> str:
    return f"books/{int(book_id)}/attempts/scene_{int(idx)}_g{int(gen_id)}_a{int(attempt)}.webp"


def scene_attempt_detail_key(book_id: int, idx: int, gen_id: int, attempt: int) -> str:
    return f"books/{int(book_id)}/attempts/scene_{int(idx)}_g{int(gen_id)}_a{int(attempt)}.json.gz"


def sheet_attempt_image_key(book_id: int, entity_id: str, variant_id: str,
                            gen_id: int, attempt: int) -> str:
    return (
        f"books/{int(book_id)}/attempts/"
        f"sheet_{_safe_seg(entity_id)}_{_safe_seg(variant_id)}_g{int(gen_id)}_a{int(attempt)}.webp"
    )


def sheet_attempt_detail_key(book_id: int, entity_id: str, variant_id: str,
                             gen_id: int, attempt: int) -> str:
    return (
        f"books/{int(book_id)}/attempts/"
        f"sheet_{_safe_seg(entity_id)}_{_safe_seg(variant_id)}_g{int(gen_id)}_a{int(attempt)}.json.gz"
    )


def batch_best_key(book_id: int, idx: int) -> str:
    return f"books/{int(book_id)}/batch/best_{int(idx)}.webp"


def batch_draft_key(book_id: int, idx: int) -> str:
    return f"books/{int(book_id)}/batch/draft_{int(idx)}.webp"


def continuity_key(book_id: int, review_id: int) -> str:
    return f"books/{int(book_id)}/continuity/{int(review_id)}.json.gz"


def pages_bundle_key(book_id: int) -> str:
    return f"books/{int(book_id)}/pages_bundle.json.gz"


def epub_key(book_id: int) -> str:
    return f"epubs/book{int(book_id)}.epub"


def style_sample_key(style_key: str) -> str:
    return f"style_samples/{_safe_seg(style_key)}.webp"


def style_medium_ref_key(style_key: str) -> str:
    return f"style_medium_refs/{_safe_seg(style_key)}.webp"


def log_key(kind: str, book_id: int) -> str:
    return f"logs/{_safe_seg(kind)}_{int(book_id)}.log"


def agent_session_prefix(book_id: int) -> str:
    return f"agent_sessions/book_{int(book_id)}/"


# ---- storage backends ----

class BaseStorage:
    def put_bytes(self, key: str, data: bytes,
                  content_type: str = "application/octet-stream") -> None:
        raise NotImplementedError

    def get_bytes(self, key: str) -> bytes | None:
        raise NotImplementedError

    def size(self, key: str) -> int | None:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        raise NotImplementedError

    def delete(self, key: str) -> bool:
        raise NotImplementedError

    def list_keys(self, prefix: str) -> list[str]:
        raise NotImplementedError

    def delete_prefix(self, prefix: str) -> int:
        n = 0
        for k in self.list_keys(prefix):
            if self.delete(k):
                n += 1
        return n

    def put_json_gz(self, key: str, obj: Any) -> None:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6)
        self.put_bytes(key, gz, content_type="application/gzip")

    def get_json_gz(self, key: str) -> Any | None:
        raw = self.get_bytes(key)
        if not raw:
            return None
        try:
            text = gzip.decompress(raw).decode("utf-8")
        except OSError:
            text = raw.decode("utf-8")
        return json.loads(text)

    def read_log_tail(self, key: str, lines: int = 40, max_bytes: int = 65536) -> list[str]:
        raw = self.get_bytes(key)
        if not raw:
            return []
        if len(raw) > max_bytes:
            raw = raw[-max_bytes:]
        return raw.decode("utf-8", "replace").splitlines()[-lines:]

    def signed_download_url(
        self,
        key: str,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        expires_seconds: int = 900,
    ) -> str | None:
        return None

    def sync_dir_from_storage(self, prefix: str, local_dir: Path) -> int:
        local_dir.mkdir(parents=True, exist_ok=True)
        norm = prefix if prefix.endswith("/") else prefix + "/"
        count = 0
        for key in self.list_keys(norm):
            rel = key[len(norm):]
            if not rel or rel.endswith("/") or ".." in Path(rel).parts:
                continue
            data = self.get_bytes(key)
            if data is None:
                continue
            dest = local_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            count += 1
        return count

    def sync_dir_to_storage(self, local_dir: Path, prefix: str) -> int:
        if not local_dir.exists():
            return 0
        norm = prefix if prefix.endswith("/") else prefix + "/"
        count = 0
        for path in sorted(local_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(local_dir).as_posix()
            self.put_bytes(f"{norm}{rel}", path.read_bytes(), content_type="application/octet-stream")
            count += 1
        return count


class LocalStorage(BaseStorage):
    """Filesystem-backed storage rooted at a local directory (for tests & local dev)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        clean = key.lstrip("/")
        p = (self.root / clean).resolve()
        root_resolved = self.root.resolve()
        if p != root_resolved and root_resolved not in p.parents:
            raise ValueError(f"invalid storage key: {key!r}")
        return p

    def put_bytes(self, key: str, data: bytes,
                  content_type: str = "application/octet-stream") -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get_bytes(self, key: str) -> bytes | None:
        p = self._path(key)
        if not p.is_file():
            return None
        return p.read_bytes()

    def size(self, key: str) -> int | None:
        p = self._path(key)
        return p.stat().st_size if p.is_file() else None

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> bool:
        p = self._path(key)
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return False

    def list_keys(self, prefix: str) -> list[str]:
        norm = prefix.lstrip("/")
        if not self.root.exists():
            return []
        root_resolved = self.root.resolve()
        out = []
        for p in sorted(self.root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.resolve().relative_to(root_resolved).as_posix()
            if rel.startswith(norm):
                out.append(rel)
        return out


class GCSStorage(BaseStorage):
    """Google Cloud Storage backend using Application Default Credentials."""

    def __init__(self, bucket_name: str, client: Any | None = None):
        self.bucket_name = bucket_name
        self._client = client
        self._bucket = None
        self._lock = threading.Lock()

    def _get_bucket(self):
        if self._bucket is not None:
            return self._bucket
        with self._lock:
            if self._bucket is None:
                if self._client is None:
                    from google.cloud import storage as gcs

                    project = (
                        os.environ.get("GOOGLE_CLOUD_PROJECT")
                        or os.environ.get("FIREBASE_PROJECT_ID")
                        or None
                    )
                    self._client = gcs.Client(project=project)
                self._bucket = self._client.bucket(self.bucket_name)
        return self._bucket

    def put_bytes(self, key: str, data: bytes,
                  content_type: str = "application/octet-stream") -> None:
        blob = self._get_bucket().blob(key)
        blob.upload_from_string(data, content_type=content_type)

    def get_bytes(self, key: str) -> bytes | None:
        from google.api_core.exceptions import NotFound

        blob = self._get_bucket().blob(key)
        try:
            return blob.download_as_bytes()
        except NotFound:
            return None

    def size(self, key: str) -> int | None:
        blob = self._get_bucket().get_blob(key)
        if blob is None:
            return None
        return int(blob.size) if blob.size is not None else None

    def exists(self, key: str) -> bool:
        return bool(self._get_bucket().blob(key).exists())

    def delete(self, key: str) -> bool:
        from google.api_core.exceptions import NotFound

        blob = self._get_bucket().blob(key)
        try:
            blob.delete()
            return True
        except NotFound:
            return False

    def list_keys(self, prefix: str) -> list[str]:
        bucket = self._get_bucket()
        client = bucket.client
        return [b.name for b in client.list_blobs(bucket, prefix=prefix)]

    def delete_prefix(self, prefix: str) -> int:
        bucket = self._get_bucket()
        client = bucket.client
        blobs = list(client.list_blobs(bucket, prefix=prefix))
        if not blobs:
            return 0
        # GCS delete_blobs handles batches cleanly; chunk by 100 to avoid request limits.
        deleted = 0
        for i in range(0, len(blobs), 100):
            chunk = blobs[i : i + 100]
            try:
                bucket.delete_blobs(chunk)
                deleted += len(chunk)
            except Exception:  # noqa: BLE001 -- fall back to per-blob delete
                for b in chunk:
                    if self.delete(b.name):
                        deleted += 1
        return deleted

    def read_log_tail(self, key: str, lines: int = 40, max_bytes: int = 65536) -> list[str]:
        from google.api_core.exceptions import NotFound

        bucket = self._get_bucket()
        try:
            blob = bucket.get_blob(key)
            if blob is None:
                return []
            total = int(blob.size or 0)
            if total <= 0:
                return []
            start = max(0, total - max_bytes)
            raw = blob.download_as_bytes(start=start, end=total - 1)
        except NotFound:
            return []
        return raw.decode("utf-8", "replace").splitlines()[-lines:]

    def signed_download_url(
        self,
        key: str,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        expires_seconds: int = 900,
    ) -> str | None:
        """Generate a V4 Signed URL for direct client download from GCS.

        On Cloud Run (Compute Engine metadata credentials without a local private
        key), uses IAM SignBlob via ``service_account_email`` + ``access_token``,
        which requires ``roles/iam.serviceAccountTokenCreator`` on the runtime SA.
        Returns ``None`` if signing is unavailable so callers can fall back to
        direct streaming for files <= 30 MiB.
        """
        blob = self._get_bucket().blob(key)
        kwargs: dict[str, Any] = {
            "version": "v4",
            "expiration": timedelta(seconds=expires_seconds),
            "method": "GET",
        }
        if filename:
            safe_fn = filename.replace('"', "").replace("\r", "").replace("\n", "")
            kwargs["response_disposition"] = f'attachment; filename="{safe_fn}"'
        if content_type:
            kwargs["response_type"] = content_type

        # 1. Try direct signing (works with SA key credentials or custom signers).
        try:
            return str(blob.generate_signed_url(**kwargs))
        except Exception:  # noqa: BLE001
            pass

        # 2. Try IAM SignBlob using refreshed ADC token (Cloud Run metadata SA).
        try:
            import google.auth
            from google.auth.transport.requests import Request as AuthRequest

            creds, _ = google.auth.default()
            creds.refresh(AuthRequest())
            sa_email = getattr(creds, "service_account_email", None)
            token = getattr(creds, "token", None)
            if not sa_email or not token or sa_email == "default":
                return None
            return str(
                blob.generate_signed_url(
                    service_account_email=sa_email,
                    access_token=token,
                    **kwargs,
                )
            )
        except Exception:  # noqa: BLE001
            return None


_cache_lock = threading.Lock()
_cached_key: tuple[str, str, str] | None = None
_cached_store: BaseStorage | None = None


def _default_local_root() -> Path:
    explicit = os.environ.get("STORY_LOCAL_STORAGE_DIR", "").strip()
    if explicit:
        return Path(explicit)
    db_path = os.environ.get("STORY_APP_DB", str(ROOT / "output" / "storyteller.db"))
    return Path(db_path).parent


def get_storage() -> BaseStorage:
    """Return the active StorageBackend (cached per env configuration)."""
    global _cached_key, _cached_store
    mode = storage_mode()
    bucket = gcs_bucket_name() if mode == "gcs" else ""
    local_dir = "" if mode == "gcs" else str(_default_local_root())
    key = (mode, bucket, local_dir)
    if _cached_store is not None and _cached_key == key:
        return _cached_store
    with _cache_lock:
        if _cached_store is not None and _cached_key == key:
            return _cached_store
        if mode == "gcs":
            _cached_store = GCSStorage(bucket)
        else:
            _cached_store = LocalStorage(Path(local_dir))
        _cached_key = key
        return _cached_store


def set_storage_for_tests(store: BaseStorage | None):
    """Override the singleton storage backend (for unit tests)."""
    global _cached_key, _cached_store
    with _cache_lock:
        _cached_store = store
        _cached_key = None if store is None else (
            storage_mode(),
            gcs_bucket_name() if is_gcs() else "",
            "" if is_gcs() else str(_default_local_root()),
        )
