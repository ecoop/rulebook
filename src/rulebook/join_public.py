# Copyright (c) 2026 Eric Cooper.
"""Guards for the public join endpoints, `GET /join/status` and `POST /join` (#347).

These are the only endpoints anyone on the internet can call, so they get their
own limits (always on, separate from /ask's), a small body cap, and a cached
answer for the status check. The form that calls them is welcome.html, the body
of the page people see when they have no invite. The rules for what a request may contain and when
one is accepted are in `rulebook.join_requests`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException, Request
from llm_cost_governor.fastapi_ext import client_ip

log = logging.getLogger(__name__)

WELCOME_HTML = Path(__file__).with_name("welcome.html").read_text(encoding="utf-8")

WINDOW_SECONDS = 60.0

# Requests per minute.
SUBMIT_PER_IP = 3
SUBMIT_TOTAL = 10
STATUS_PER_IP = 30

# The three fields at their longest are under 1,000 characters (at most 4 KB of
# UTF-8, more if the client \\u-escapes them); anything bigger isn't from the form.
MAX_BODY_BYTES = 16 * 1024

STATUS_TTL_SECONDS = 15.0


class MinuteLimiter:
    """Per-address and total limits over a one-minute window shared by everyone.

    The address comes from X-Forwarded-For, which a client can set. So:

    - `total` caps all callers together; changing the header doesn't help.
    - Every count is dropped when the window ends, and at most `max_keys`
      addresses are tracked in one. llm-cost-governor's IPRateLimiter keeps each
      address for the life of the process, so made-up ones would fill memory.
      Past `max_keys`, new addresses get only the total limit.

    A refused call isn't counted.
    """

    def __init__(
        self,
        *,
        per_ip: int,
        total: int | None = None,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._per_ip = per_ip
        self._total = total
        self._max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._start = self._clock()
            self._counts: dict[str, int] = {}
            self._seen = 0

    def check(self, ip: str) -> None:
        """Count one call from `ip`; raise a 429 if it's over either limit."""
        with self._lock:
            now = self._clock()
            if now - self._start >= WINDOW_SECONDS:
                self._start, self._counts, self._seen = now, {}, 0
            count = self._counts.get(ip, 0)
            if count >= self._per_ip or (self._total is not None and self._seen >= self._total):
                retry_after = max(1, int(WINDOW_SECONDS - (now - self._start)) + 1)
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests right now. Please try again in a minute.",
                    headers={"Retry-After": str(retry_after)},
                )
            self._seen += 1
            if count or len(self._counts) < self._max_keys:
                self._counts[ip] = count + 1


submit_limiter = MinuteLimiter(per_ip=SUBMIT_PER_IP, total=SUBMIT_TOTAL)
status_limiter = MinuteLimiter(per_ip=STATUS_PER_IP)


def limit_status(request: Request) -> None:
    """FastAPI dependency for `GET /join/status`."""
    status_limiter.check(client_ip(request))


async def read_submission(request: Request) -> bytes:
    """Check the submit limits, then read the body, refusing a large one.

    `POST /join` calls this itself instead of declaring a body model and a
    dependency: FastAPI reads a declared body in full before any dependency
    runs, so the limits would come too late.
    """
    submit_limiter.check(client_ip(request))
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="That request is too large.")
    return bytes(body)


class StatusCache:
    """Whether the public form is open, reloaded at most every `ttl` seconds.

    Working it out reads every stored request, so callers share one answer and
    only one of them reloads it; the others get the previous answer meanwhile.
    If it can't be worked out the answer is closed, and that is cached too.
    """

    def __init__(
        self, *, ttl: float = STATUS_TTL_SECONDS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._reload = threading.Lock()
        self._value: bool | None = None
        self._expires = 0.0
        self._generation = 0

    def clear(self) -> None:
        """Forget the answer: something that decides it has just changed."""
        self._generation += 1
        self._value = None

    def get(self, load: Callable[[], bool]) -> bool:
        value = self._value
        if value is not None and self._clock() < self._expires:
            return value
        # With no earlier answer to give, wait for the caller that's loading it.
        if not self._reload.acquire(blocking=value is None):
            return bool(value)
        try:
            value = self._value
            if value is not None and self._clock() < self._expires:
                return value
            generation = self._generation
            try:
                fresh = load()
            except Exception:  # noqa: BLE001 — the form stays closed if we can't tell
                log.exception("join: couldn't work out whether requests are open")
                fresh = False
            # If clear() ran while we were loading, this answer may already be
            # out of date: return it, but don't keep it.
            if generation == self._generation:
                self._expires = self._clock() + self._ttl
                self._value = fresh
            return fresh
        finally:
            self._reload.release()


status_cache = StatusCache()
