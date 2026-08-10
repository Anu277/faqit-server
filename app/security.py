"""Auth and rate limiting.

Two keys, deliberately, because they have very different exposure:

  PUSH key   ships inside every APK. It is extractable with `strings` on the dex, so it
             is treated as public. It can only ADD: register a device, ask what is
             missing, upload questions. It cannot read the bank, the user list or the
             stats.

  ADMIN key  never leaves your machine. Required for anything that reads data back.

That split is what makes the shipped key survivable: if it leaks, the worst case is junk
questions, which you can prune and then rotate the push key. Nobody gets your data.
"""

import os
import time
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request, status

# Set both in Railway -> Variables. ADMIN_KEY is yours; PUSH_KEY goes in the app.
ADMIN_KEY = os.getenv("FAQIT_ADMIN_KEY", "")
PUSH_KEY = os.getenv("FAQIT_PUSH_KEY", "")

WINDOW_SECONDS = int(os.getenv("RATE_WINDOW_SECONDS", "60"))
MAX_REQUESTS = int(os.getenv("RATE_MAX_REQUESTS", "60"))

PUSH_WINDOW_SECONDS = int(os.getenv("PUSH_WINDOW_SECONDS", "3600"))
PUSH_MAX_REQUESTS = int(os.getenv("PUSH_MAX_REQUESTS", "120"))

# In-memory sliding windows. Single-instance only — see the README before scaling out.
_hits: dict[str, deque[float]] = defaultdict(deque)


def require_push(x_api_key: str = Header(default="")) -> str:
    """
    Write access. Accepts the push key, and the admin key as a superset.

    Both being unset fails closed: an unconfigured deploy should refuse rather than
    accept anonymous writes into your database.
    """
    if not PUSH_KEY and not ADMIN_KEY:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Server has no FAQIT_PUSH_KEY or FAQIT_ADMIN_KEY configured; refusing to serve.",
        )
    if x_api_key and x_api_key in {k for k in (PUSH_KEY, ADMIN_KEY) if k}:
        return x_api_key
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad or missing X-API-Key")


def require_admin(x_api_key: str = Header(default="")) -> str:
    """
    Read access. Admin key only.

    The push key is explicitly NOT accepted here — that is the entire point of the
    split, and the reason a leaked APK key cannot exfiltrate the bank.
    """
    if not ADMIN_KEY:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Server has no FAQIT_ADMIN_KEY configured.",
        )
    if x_api_key != ADMIN_KEY:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "This endpoint requires the admin key, not the app's push key.",
        )
    return x_api_key


def _limit(bucket: str, window: int, maximum: int) -> None:
    now = time.monotonic()
    hits = _hits[bucket]
    cutoff = now - window
    while hits and hits[0] < cutoff:
        hits.popleft()
    if len(hits) >= maximum:
        retry_after = int(window - (now - hits[0])) + 1
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Rate limit: {maximum} requests per {window}s. Retry in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )
    hits.append(now)


def _bucket_key(request: Request) -> str:
    return request.headers.get("X-Device-Id") or (
        request.client.host if request.client else "unknown"
    )


def rate_limit(request: Request) -> None:
    """Per-device general limit. Falls back to client IP when no device id is sent."""
    _limit(f"general:{_bucket_key(request)}", WINDOW_SECONDS, MAX_REQUESTS)


def push_rate_limit(request: Request) -> None:
    """Tighter budget for the expensive path. This is the real protection, not the key."""
    _limit(f"push:{_bucket_key(request)}", PUSH_WINDOW_SECONDS, PUSH_MAX_REQUESTS)
