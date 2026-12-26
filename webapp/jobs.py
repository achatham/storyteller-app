"""Cloud Run Jobs dispatcher + GCS log streaming for long-running workers.

Controlled by:
  * ``STORY_JOB_RUNNER=local|cloudrun`` (default ``local``; also enabled when
    ``STORY_CLOUD_RUN_JOBS=1`` is set and ``STORY_JOB_RUNNER`` is not ``local``)
  * ``GOOGLE_CLOUD_PROJECT`` / ``FIREBASE_PROJECT_ID`` (default ``storyteller-294``)
  * ``STORY_GCP_REGION`` (default ``us-west1``)
  * ``STORY_JOB_PROCESS`` (default ``storyteller-process``)
  * ``STORY_JOB_BAKE`` (default ``storyteller-bake``)
  * ``STORY_JOB_EPUB`` (default ``storyteller-epub``)
"""
from __future__ import annotations

import io
import os
import sys
import threading
import time
from typing import Any

from . import db, storage

JOB_MODULES: dict[str, str] = {
    "process": "webapp.process",
    "bake": "webapp.batch_bake",
    "epub": "webapp.make_epub",
}


def job_runner_mode() -> str:
    explicit = os.environ.get("STORY_JOB_RUNNER", "").strip().lower()
    if explicit:
        return "cloudrun" if explicit in ("cloudrun", "cloud_run", "cloud-run") else "local"
    flag = os.environ.get("STORY_CLOUD_RUN_JOBS", "").strip().lower()
    if flag in ("1", "true", "yes"):
        return "cloudrun"
    return "local"


def is_cloudrun() -> bool:
    return job_runner_mode() == "cloudrun"


def gcp_project() -> str:
    return (
        os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("FIREBASE_PROJECT_ID")
        or "storyteller-294"
    ).strip()


def gcp_region() -> str:
    return os.environ.get("STORY_GCP_REGION", "us-west1").strip()


def cloud_run_job_name(kind: str) -> str:
    defaults = {
        "process": os.environ.get("STORY_JOB_PROCESS", "storyteller-process"),
        "bake": os.environ.get("STORY_JOB_BAKE", "storyteller-bake"),
        "epub": os.environ.get("STORY_JOB_EPUB", "storyteller-epub"),
    }
    if kind not in defaults:
        raise ValueError(f"unknown job kind: {kind!r}")
    return defaults[kind].strip()


class CloudRunJobDispatcher:
    """Launch and cancel Storyteller Cloud Run Jobs via ``google-cloud-run`` v2."""

    def __init__(
        self,
        jobs_client: Any | None = None,
        executions_client: Any | None = None,
        project: str | None = None,
        region: str | None = None,
    ):
        self._jobs_client = jobs_client
        self._executions_client = executions_client
        self._project = project
        self._region = region
        self._lock = threading.Lock()

    @property
    def project(self) -> str:
        return self._project or gcp_project()

    @property
    def region(self) -> str:
        return self._region or gcp_region()

    def _get_jobs_client(self):
        if self._jobs_client is not None:
            return self._jobs_client
        with self._lock:
            if self._jobs_client is None:
                from google.cloud import run_v2

                self._jobs_client = run_v2.JobsClient()
        return self._jobs_client

    def _get_executions_client(self):
        if self._executions_client is not None:
            return self._executions_client
        with self._lock:
            if self._executions_client is None:
                from google.cloud import run_v2

                self._executions_client = run_v2.ExecutionsClient()
        return self._executions_client

    def launch(self, kind: str, book_id: int, extra_env: dict[str, str] | None = None) -> str:
        from google.cloud import run_v2

        module = JOB_MODULES[kind]
        job_id = cloud_run_job_name(kind)
        resource_name = f"projects/{self.project}/locations/{self.region}/jobs/{job_id}"

        env_map = {"STORY_RUN": f"book:{int(book_id)}"}
        if extra_env:
            env_map.update({str(k): str(v) for k, v in extra_env.items()})
        env_vars = [run_v2.EnvVar(name=k, value=v) for k, v in sorted(env_map.items())]

        req = run_v2.RunJobRequest(
            name=resource_name,
            overrides=run_v2.RunJobRequest.Overrides(
                container_overrides=[
                    run_v2.RunJobRequest.Overrides.ContainerOverride(
                        args=["-m", module, str(int(book_id))],
                        env=env_vars,
                    )
                ]
            ),
        )
        op = self._get_jobs_client().run_job(request=req)
        meta = getattr(op, "metadata", None)
        execution_name = getattr(meta, "name", None) or getattr(
            getattr(op, "operation", None), "name", None
        )
        execution_name = str(execution_name or "")
        db.job_start(int(book_id), kind, pid=None, execution_name=execution_name or None)
        return execution_name

    def cancel(self, book_id: int, kinds: set[str] | None = None) -> list[str]:
        from google.cloud import run_v2

        cancelled: list[str] = []
        for job in db.jobs_for_book(int(book_id)):
            kind = job.get("kind")
            if job.get("status") != "running":
                continue
            if kinds is not None and kind not in kinds:
                continue
            exec_name = job.get("execution_name")
            if exec_name:
                try:
                    self._get_executions_client().cancel_execution(
                        request=run_v2.CancelExecutionRequest(name=exec_name)
                    )
                except Exception:  # noqa: BLE001 -- execution may already be terminal
                    pass
            db.job_finish(int(book_id), kind, "cancelled", "cancelled by user")
            cancelled.append(kind)
        return cancelled


_dispatcher_lock = threading.Lock()
_dispatcher: CloudRunJobDispatcher | None = None


def get_dispatcher() -> CloudRunJobDispatcher:
    global _dispatcher
    if _dispatcher is not None:
        return _dispatcher
    with _dispatcher_lock:
        if _dispatcher is None:
            _dispatcher = CloudRunJobDispatcher()
    return _dispatcher


def set_dispatcher_for_tests(dispatcher: CloudRunJobDispatcher | None):
    global _dispatcher
    with _dispatcher_lock:
        _dispatcher = dispatcher


# ---- GCS log tee for Cloud Run Jobs workers ----

class _TeeStream(io.TextIOBase):
    def __init__(self, orig, on_write):
        self._orig = orig
        self._on_write = on_write

    def write(self, s: str) -> int:
        n = self._orig.write(s)
        if s:
            self._on_write(s)
        return n

    def flush(self):
        self._orig.flush()

    def isatty(self) -> bool:
        return False


class WorkerLogTee:
    """Context manager that tees stdout/stderr to GCS ``logs/{kind}_{book_id}.log``
    when ``STORY_STORAGE=gcs`` is active, preserving ``GET /api/books/{id}/bake/log``."""

    def __init__(self, kind: str, book_id: int, flush_interval_s: float = 5.0,
                 max_buffer_bytes: int = 256 * 1024):
        self.kind = kind
        self.book_id = int(book_id)
        self.key = storage.log_key(kind, self.book_id)
        self.flush_interval_s = flush_interval_s
        self.max_buffer_bytes = max_buffer_bytes
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._last_flush = 0.0
        self._dirty = False
        self._active = False
        self._orig_out = None
        self._orig_err = None

    def _append(self, text: str):
        now = time.monotonic()
        should_flush = False
        with self._lock:
            self._buf.extend(text.encode("utf-8", "replace"))
            if len(self._buf) > self.max_buffer_bytes:
                del self._buf[: len(self._buf) - self.max_buffer_bytes]
            self._dirty = True
            if now - self._last_flush >= self.flush_interval_s:
                should_flush = True
        if should_flush:
            self.flush_to_storage()

    def flush_to_storage(self):
        if not self._active:
            return
        with self._lock:
            if not self._dirty:
                return
            payload = bytes(self._buf)
            self._dirty = False
            self._last_flush = time.monotonic()
        try:
            storage.get_storage().put_bytes(self.key, payload, content_type="text/plain; charset=utf-8")
        except Exception:  # noqa: BLE001 -- log upload must never crash a worker
            pass

    def __enter__(self):
        if not storage.is_gcs():
            return self
        self._active = True
        self._orig_out = sys.stdout
        self._orig_err = sys.stderr
        sys.stdout = _TeeStream(self._orig_out, self._append)
        sys.stderr = _TeeStream(self._orig_err, self._append)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._active:
            return False
        try:
            self.flush_to_storage()
        finally:
            if self._orig_out is not None:
                sys.stdout = self._orig_out
            if self._orig_err is not None:
                sys.stderr = self._orig_err
            self._active = False
        return False
