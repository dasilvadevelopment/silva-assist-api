"""Single-user login: password check, bearer tokens, rate limit, signed links.

- The password is verified against an argon2 hash from ``.env``.
- Login hands out a random token; only its SHA-256 is stored
  (``api_tokens``), so a database leak does not leak usable tokens, and
  logout revokes it.
- Failed logins are rate-limited per client (in memory: the API runs as a
  single process).
- File contents can be fetched with a signed, expiring link instead of the
  header, for places that cannot send one (``<img>``, opening the original
  in a browser).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import get_settings

_hasher = PasswordHasher()

#: ``last_used_at`` is only written when older than this, so normal
#: traffic does not turn every request into a write.
LAST_USED_RESOLUTION = timedelta(minutes=5)


def hash_password(password: str) -> str:
    """argon2id hash for ``AUTH_PASSWORD_HASH``."""
    return _hasher.hash(password)


def login_configured() -> bool:
    settings = get_settings()
    return bool(settings.auth_username and settings.auth_password_hash)


def check_credentials(username: str, password: str) -> bool:
    """True when both match the configured user (constant-time-ish)."""
    settings = get_settings()
    if not login_configured():
        return False
    user_ok = hmac.compare_digest(username.strip().lower(), settings.auth_username.strip().lower())
    try:
        password_ok = _hasher.verify(settings.auth_password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        password_ok = False
    return user_ok and password_ok


def new_token() -> str:
    """A fresh bearer token (shown to the client once)."""
    return "silva_" + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class LoginRateLimiter:
    """Allow ``max_attempts`` failed logins per key within ``window`` seconds."""

    def __init__(self) -> None:
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, key: str, now: float, window: int) -> deque[float]:
        failures = self._failures.setdefault(key, deque())
        while failures and failures[0] <= now - window:
            failures.popleft()
        return failures

    def retry_after(self, key: str, now: float | None = None) -> int | None:
        """Seconds until ``key`` may try again, or ``None`` when allowed."""
        settings = get_settings()
        now = time.monotonic() if now is None else now
        failures = self._recent(key, now, settings.auth_login_window_seconds)
        if len(failures) < settings.auth_login_max_attempts:
            return None
        return max(1, int(failures[0] + settings.auth_login_window_seconds - now) + 1)

    def failed(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._recent(key, now, get_settings().auth_login_window_seconds).append(now)

    def succeeded(self, key: str) -> None:
        self._failures.pop(key, None)

    def reset(self) -> None:
        self._failures.clear()


login_limiter = LoginRateLimiter()

# ---------------------------------------------------------------------------
# Signed content links
# ---------------------------------------------------------------------------

_process_key = secrets.token_bytes(32)


def _signing_key() -> bytes:
    settings = get_settings()
    secret = settings.auth_signing_key or settings.auth_password_hash
    if not secret:
        # No login configured: links only work until the next restart.
        return _process_key
    return hashlib.sha256(b"silva-content-link:" + secret.encode("utf-8")).digest()


def _signature(file_id: str, expires: int) -> str:
    message = f"{file_id}:{expires}".encode()
    return hmac.new(_signing_key(), message, hashlib.sha256).hexdigest()[:32]


def content_link_expiry(now: float | None = None) -> int:
    """Expiry (unix seconds) for a link made now.

    Rounded up to a whole period so the URL stays the same for a while
    and image caches keep working; a link is valid for one to two periods.
    """
    period = get_settings().auth_content_link_minutes * 60
    now = time.time() if now is None else now
    return (int(now) // period + 2) * period


def content_path(file_id: str, now: float | None = None) -> str:
    """Signed, expiring path to a file's original bytes."""
    expires = content_link_expiry(now)
    return f"/api/files/{file_id}/content?expires={expires}&sig={_signature(file_id, expires)}"


def signed_query(key: str, minutes: int = 15, now: float | None = None) -> str:
    """``expires=…&sig=…`` for a short-lived link to ``key`` (e.g. spoken audio)."""
    now = time.time() if now is None else now
    expires = int(now) + minutes * 60
    return f"expires={expires}&sig={_signature(key, expires)}"


def verify_content_signature(file_id: str, expires: int, sig: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if expires < now:
        return False
    return hmac.compare_digest(_signature(file_id, expires), sig)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
