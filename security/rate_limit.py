"""Token-bucket rate limiting, in process or shared through SQLite.

``RateLimiter`` keeps buckets in process memory: several workers each keep
their own buckets, so the effective limit is multiplied by the number of
processes.

``SQLiteRateLimiter`` keeps buckets in one SQLite file, so every worker
process on the same host shares them (set ``RHNS_RATE_LIMIT_DB``). SQLite
locking does not work reliably over network filesystems, so this does not
give a cluster-wide limit across hosts; that still needs a networked store.

Authenticated callers are bucketed by tenant, so one tenant's tokens share a
budget and a tenant cannot multiply its limit by holding several tokens.
"""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from typing import Callable, Optional, Tuple, Union

from fastapi import HTTPException, Request

from .auth import Principal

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
        return cls(per_minute=_limit_from_env(variable))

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


class SQLiteRateLimiter:
    """Token bucket per client key, stored in SQLite and shared across processes.

    Each ``acquire`` runs in one ``BEGIN IMMEDIATE`` transaction, so concurrent
    workers serialize on the bucket update and cannot both spend the same
    tokens. Time is wall-clock (``time.time``) because monotonic clocks are not
    comparable between processes.
    """

    def __init__(self, path: str, per_minute: int = DEFAULT_LIMIT_PER_MINUTE,
                 clock: Callable[[], float] = time.time,
                 max_clients: int = MAX_TRACKED_CLIENTS,
                 busy_timeout_ms: int = 5000):
        if type(per_minute) is not int or per_minute < 1:
            raise ValueError("per_minute must be a positive integer")
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError("max_clients must be a positive integer")
        self.path = path
        self.capacity = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self.clock = clock
        self.max_clients = max_clients
        self._busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rate_buckets ("
                " key TEXT PRIMARY KEY, tokens REAL NOT NULL, updated_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS rate_buckets_updated ON rate_buckets(updated_at)"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=self._busy_timeout_ms / 1000,
                                   isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_ms)}")
            self._local.conn = conn
        return conn

    def acquire(self, key: str, cost: int = 1) -> Tuple[bool, float]:
        """Take ``cost`` tokens. Returns (allowed, seconds until retry)."""
        if cost < 1:
            raise ValueError("cost must be positive")
        if cost > self.capacity:
            return False, math.inf
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = self.clock()
            row = conn.execute(
                "SELECT tokens, updated_at FROM rate_buckets WHERE key = ?", (key,)
            ).fetchone()
            tokens, last = (row if row else (self.capacity, now))
            # A clock that steps backwards must not mint tokens.
            elapsed = max(0.0, now - last)
            tokens = min(self.capacity, tokens + elapsed * self.refill_per_second)
            if tokens >= cost:
                allowed, retry_after = True, 0.0
                tokens -= cost
            else:
                allowed = False
                retry_after = (cost - tokens) / self.refill_per_second
            conn.execute(
                "INSERT INTO rate_buckets(key, tokens, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET tokens = excluded.tokens, "
                "updated_at = excluded.updated_at",
                (key, tokens, max(now, last)),
            )
            # Bound the table: drop the least recently used buckets. A dropped
            # bucket restarts full, the same trade-off as the in-process LRU.
            conn.execute(
                "DELETE FROM rate_buckets WHERE key IN ("
                " SELECT key FROM rate_buckets ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                (self.max_clients,),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return allowed, retry_after

    def reset(self) -> None:
        conn = self._connect()
        conn.execute("DELETE FROM rate_buckets")


AnyRateLimiter = Union[RateLimiter, SQLiteRateLimiter]


def _limit_from_env(variable: str = "RHNS_RATE_LIMIT_PER_MINUTE") -> int:
    raw = os.getenv(variable, "").strip()
    try:
        per_minute = int(raw) if raw else DEFAULT_LIMIT_PER_MINUTE
    except ValueError:
        per_minute = DEFAULT_LIMIT_PER_MINUTE
    return max(per_minute, 1)


def rate_limiter_from_env() -> AnyRateLimiter:
    """SQLite-shared limiter when ``RHNS_RATE_LIMIT_DB`` is set, else in-process."""
    path = os.getenv("RHNS_RATE_LIMIT_DB", "").strip()
    if path:
        return SQLiteRateLimiter(path, per_minute=_limit_from_env())
    return RateLimiter(per_minute=_limit_from_env())


def client_key(request: Request, principal: Optional[Principal] = None) -> str:
    """Bucket by tenant only for a verified principal.

    Unverified or missing credentials are bucketed by client host, so a caller
    cannot get a fresh bucket by sending a different bogus header each time.
    Verified callers share their tenant's bucket, so holding several tokens
    for one tenant does not multiply its limit.
    """
    if principal is not None:
        return f"tenant:{principal.tenant_id}"
    host = request.client.host if request.client else "unknown"
    return f"host:{host}"


def enforce_rate_limit(limiter: Optional[AnyRateLimiter], request: Request,
                       cost: int = 1, principal: Optional[Principal] = None) -> None:
    if limiter is None:
        return
    allowed, retry_after = limiter.acquire(client_key(request, principal), cost)
    if not allowed:
        headers = {} if math.isinf(retry_after) else {
            "Retry-After": str(max(1, math.ceil(retry_after)))
        }
        detail = (
            "Request cost exceeds the rate limit capacity."
            if math.isinf(retry_after) else "Rate limit exceeded."
        )
        raise HTTPException(status_code=429, detail=detail, headers=headers)
