"""In-process token-bucket rate limiting.

Limits are per process. Several workers or replicas each keep their own
buckets, so the effective limit is multiplied by the number of processes. A
shared store (e.g. Redis) is required for a strict cluster-wide limit.
"""
from __future__ import annotations

import hashlib
import math
import os
import threading
import time
from collections import OrderedDict
from typing import Callable, Optional, Tuple

from fastapi import HTTPException, Request

from .auth import _supplied_token

DEFAULT_LIMIT_PER_MINUTE = 60
MAX_TRACKED_CLIENTS = 10_000


class RateLimiter:
    """Token bucket per client key: ``capacity`` tokens refilled over 60 seconds."""

    def __init__(self, per_minute: int = DEFAULT_LIMIT_PER_MINUTE,
                 clock: Callable[[], float] = time.monotonic,
                 max_clients: int = MAX_TRACKED_CLIENTS):
        if type(per_minute) is not int or per_minute < 1:
            raise ValueError("per_minute must be a positive integer")
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError("max_clients must be a positive integer")
        self.capacity = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self.clock = clock
        self.max_clients = max_clients
        self._buckets: "OrderedDict[str, Tuple[float, float]]" = OrderedDict()
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, variable: str = "RHNS_RATE_LIMIT_PER_MINUTE") -> "RateLimiter":
        raw = os.getenv(variable, "").strip()
        try:
            per_minute = int(raw) if raw else DEFAULT_LIMIT_PER_MINUTE
        except ValueError:
            per_minute = DEFAULT_LIMIT_PER_MINUTE
        return cls(per_minute=max(per_minute, 1))

    def acquire(self, key: str, cost: int = 1) -> Tuple[bool, float]:
        """Take ``cost`` tokens. Returns (allowed, seconds until retry)."""
        if cost < 1:
            raise ValueError("cost must be positive")
        if cost > self.capacity:
            return False, math.inf
        now = self.clock()
        with self._lock:
            tokens, last = self._buckets.pop(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.refill_per_second)
            if tokens >= cost:
                allowed, retry_after = True, 0.0
                tokens -= cost
            else:
                allowed = False
                retry_after = (cost - tokens) / self.refill_per_second
            self._buckets[key] = (tokens, now)
            while len(self._buckets) > self.max_clients:
                self._buckets.popitem(last=False)
        return allowed, retry_after

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def client_key(request: Request, authenticated: bool = False) -> str:
    """Bucket by credential fingerprint only for a verified credential.

    Unverified or missing credentials are bucketed by client host, so a caller
    cannot get a fresh bucket by sending a different bogus header each time.
    The fingerprint is taken from the normalized token (the value auth
    compares), so changing the scheme's casing or whitespace does not yield a
    fresh bucket. The raw credential is never stored; only a SHA-256 prefix.
    """
    token = _supplied_token(request) if authenticated else None
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
        return f"cred:{digest}"
    host = request.client.host if request.client else "unknown"
    return f"host:{host}"


def enforce_rate_limit(limiter: Optional[RateLimiter], request: Request,
                       cost: int = 1, authenticated: bool = False) -> None:
    if limiter is None:
        return
    allowed, retry_after = limiter.acquire(client_key(request, authenticated), cost)
    if not allowed:
        headers = {} if math.isinf(retry_after) else {
            "Retry-After": str(max(1, math.ceil(retry_after)))
        }
        detail = (
            "Request cost exceeds the rate limit capacity."
            if math.isinf(retry_after) else "Rate limit exceeded."
        )
        raise HTTPException(status_code=429, detail=detail, headers=headers)
