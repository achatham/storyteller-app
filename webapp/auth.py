"""Firebase Authentication + scoped machine token middleware for Storyteller.

Controlled by ``STORY_AUTH_MODE=none|firebase`` (default ``none`` so local
SQLite development and pytest stay zero-config).

In ``firebase`` mode:
  * Family email allowlist is parsed strictly from ``STORYTELLER_ALLOWED_EMAILS``
    (empty allowlist = fail-closed, denying all Firebase users).
  * Accepts either ``Authorization: Bearer <Firebase ID token>`` or the
    ``__session`` cookie minted by ``POST /api/auth/session`` (14-day HttpOnly
    cookie, required because Firebase Hosting strips all other cookies).
  * Requires ``email_verified == True`` on the verified token/cookie.
  * Accepts a scoped machine token ``Authorization: Bearer <STORYTELLER_API_TOKEN>``
    (constant-time compare) ONLY on ``GET /api/history/export``,
    ``GET /api/history``, and ``POST /api/books``. Rejected on every other route.
  * Exempts ONLY ``GET /api/health``, ``POST /api/auth/session``,
    ``DELETE /api/auth/session``, ``POST /api/auth/logout``, and ``/static/**``.
"""
from __future__ import annotations

import hmac
import os
import re
import threading
from datetime import timedelta
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

SESSION_COOKIE_NAME = "__session"
SESSION_COOKIE_MAX_AGE = 14 * 24 * 3600  # 14 days (Firebase max)

# Machine token (STORYTELLER_API_TOKEN) is strictly scoped to these endpoints.
API_TOKEN_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/history/export"),
    ("GET", "/api/history"),
    ("POST", "/api/books"),
})

# Only these exact API routes (plus /static/**) are exempt from auth in firebase mode.
EXEMPT_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
    ("HEAD", "/api/health"),
    ("POST", "/api/auth/session"),
    ("DELETE", "/api/auth/session"),
    ("POST", "/api/auth/logout"),
})

_EMAIL_SPLIT_RE = re.compile(r"[,;\s]+")
_firebase_lock = threading.Lock()
_firebase_initialized = False


def auth_mode() -> str:
    raw = os.environ.get("STORY_AUTH_MODE", "none").strip().lower()
    if raw in ("", "none", "off", "disabled"):
        return "none"
    return "firebase"


def allowed_emails() -> frozenset[str]:
    raw = os.environ.get("STORYTELLER_ALLOWED_EMAILS", "").strip()
    if not raw:
        return frozenset()
    return frozenset(
        part.strip().lower()
        for part in _EMAIL_SPLIT_RE.split(raw)
        if part.strip()
    )


def api_token() -> str:
    return os.environ.get("STORYTELLER_API_TOKEN", "").strip()


def _norm_path(path: str) -> str:
    if path == "/":
        return "/"
    return path.rstrip("/") or "/"


def is_exempt(method: str, path: str) -> bool:
    if path == "/static" or path.startswith("/static/"):
        return True
    return (method.upper(), _norm_path(path)) in EXEMPT_ROUTES


def is_api_token_allowed(method: str, path: str) -> bool:
    return (method.upper(), _norm_path(path)) in API_TOKEN_ALLOWED_ROUTES


def _ensure_firebase_app():
    global _firebase_initialized
    if _firebase_initialized:
        return
    with _firebase_lock:
        if _firebase_initialized:
            return
        import firebase_admin

        if not firebase_admin._apps:
            project_id = (
                os.environ.get("FIREBASE_PROJECT_ID")
                or os.environ.get("GOOGLE_CLOUD_PROJECT")
                or ""
            ).strip()
            options = {"projectId": project_id} if project_id else None
            firebase_admin.initialize_app(options=options)
        _firebase_initialized = True


def verify_id_token(token: str) -> dict[str, Any]:
    _ensure_firebase_app()
    from firebase_admin import auth as fb_auth

    return dict(fb_auth.verify_id_token(token))


def verify_session_cookie(cookie: str) -> dict[str, Any]:
    _ensure_firebase_app()
    from firebase_admin import auth as fb_auth

    return dict(fb_auth.verify_session_cookie(cookie, check_revoked=False))


def create_session_cookie(id_token: str, expires_in: timedelta | None = None) -> str:
    _ensure_firebase_app()
    from firebase_admin import auth as fb_auth

    delta = expires_in or timedelta(seconds=SESSION_COOKIE_MAX_AGE)
    return str(fb_auth.create_session_cookie(id_token, expires_in=delta))


def _unauthenticated() -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": "unauthenticated"})


def _not_authorized(email: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"detail": "not_authorized"}
    if email is not None:
        body["email"] = email
    return JSONResponse(status_code=403, content=body)


def _check_decoded_user(decoded: dict[str, Any]) -> tuple[str | None, JSONResponse | None]:
    email = str(decoded.get("email") or "").strip().lower()
    verified = bool(decoded.get("email_verified"))
    allow = allowed_emails()
    # Fail-closed when allowlist is empty, email is missing/unverified, or not allowlisted.
    if not email or not verified or not allow or email not in allow:
        return None, _not_authorized(email)
    return email, None


def extract_bearer(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def authenticate_request(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Authenticate an incoming HTTP request.

    Returns ``(principal_dict, None)`` on success, or ``(None, error_response)``
    with status 401 or 403 on failure.
    """
    mode = auth_mode()
    if mode == "none":
        return {"email": None, "auth_mode": "none", "kind": "none"}, None

    if is_exempt(request.method, request.url.path):
        return {"email": None, "auth_mode": "firebase", "kind": "exempt"}, None

    bearer = extract_bearer(request)
    if bearer is not None:
        if not bearer:
            return None, _unauthenticated()
        expected = api_token()
        if expected and hmac.compare_digest(bearer, expected):
            if is_api_token_allowed(request.method, request.url.path):
                return {"email": None, "auth_mode": "firebase", "kind": "api_token"}, None
            return None, _not_authorized()
        try:
            decoded = verify_id_token(bearer)
        except Exception:  # noqa: BLE001
            return None, _unauthenticated()
        email, err = _check_decoded_user(decoded)
        if err is not None:
            return None, err
        return {
            "email": email,
            "auth_mode": "firebase",
            "kind": "bearer",
            "uid": decoded.get("uid"),
        }, None

    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie:
        try:
            decoded = verify_session_cookie(cookie)
        except Exception:  # noqa: BLE001
            return None, _unauthenticated()
        email, err = _check_decoded_user(decoded)
        if err is not None:
            return None, err
        return {
            "email": email,
            "auth_mode": "firebase",
            "kind": "session",
            "uid": decoded.get("uid"),
        }, None

    return None, _unauthenticated()


def mint_session_from_id_token(id_token: str) -> tuple[str | None, str | None, JSONResponse | None]:
    """Verify a Firebase ID token, enforce allowlist, and mint a 14-day __session cookie.

    Returns ``(email, session_cookie, None)`` or ``(None, None, error_response)``.
    """
    token = (id_token or "").strip()
    if not token:
        return None, None, _unauthenticated()
    try:
        decoded = verify_id_token(token)
    except Exception:  # noqa: BLE001
        return None, None, _unauthenticated()
    email, err = _check_decoded_user(decoded)
    if err is not None:
        return None, None, err
    try:
        cookie = create_session_cookie(token, timedelta(seconds=SESSION_COOKIE_MAX_AGE))
    except Exception:  # noqa: BLE001
        return None, None, _unauthenticated()
    return email, cookie, None


def set_session_cookie(response: JSONResponse, cookie_value: str):
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_value,
        max_age=SESSION_COOKIE_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: JSONResponse):
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )
