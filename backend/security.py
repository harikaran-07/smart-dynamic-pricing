"""security.py — session tokens, optional access gate, sliding-window rate limiter,
and security headers for Smart Dynamic Pricing.
"""
from __future__ import annotations

import hmac
import math
import os
import secrets
import threading
import time
from collections import defaultdict, deque

from fastapi import Request

SESSION_COOKIE = "sdp_session"
SESSION_HEADER = "X-Session"
ACCESS_HEADER = "X-Access-Code"
ACCESS_COOKIE = "sdp_access"


def allowed_origins() -> list[str]:
    raw = os.environ.get("ALLOWED_ORIGINS", "").strip()
    if not raw:
        return ["https://smart-dynamic-pricing.onrender.com"]
    return [o.strip() for o in raw.split(",") if o.strip()]


def access_key() -> str | None:
    val = os.environ.get("APP_ACCESS_KEY", "").strip()
    return val or None


def check_access_code(request: Request) -> bool:
    key = access_key()
    if not key:
        return True
    supplied = (
        request.headers.get(ACCESS_HEADER)
        or request.cookies.get(ACCESS_COOKIE)
        or ""
    )
    return hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8"))


def get_session_id(request: Request) -> tuple[str, bool]:
    """Return (session_id, is_new). Prefers X-Session header, then HttpOnly cookie."""
    existing = request.headers.get(SESSION_HEADER) or request.cookies.get(SESSION_COOKIE)
    if existing and 12 <= len(existing) <= 128:
        return existing, False
    return secrets.token_urlsafe(24), True


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip() or "unknown"
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class SlidingWindowLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by (bucket, ip)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def check(self, bucket: str, ip: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        """Record an attempt if under limit. Returns (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (bucket, ip)
        with self._lock:
            q = self._events[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(math.ceil(q[0] + window_seconds - now)))
                return False, retry_after
            q.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


RATE_LIMITER = SlidingWindowLimiter()

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob:; "
        "connect-src 'self' https://smart-dynamic-pricing.onrender.com; "
        "frame-ancestors 'none'; "
        "base-uri 'self'"
    ),
}
