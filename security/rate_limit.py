"""Token-bucket rate limiting with an in-process, host-wide or cluster-wide store.

``RHNS_RATE_LIMIT_BACKEND`` selects the store:

* ``memory`` (default): per process. Several workers or replicas each keep
  their own buckets, so the effective limit is multiplied by their number.
* ``sqlite``: one SQLite file (``RHNS_RATE_LIMIT_DB_PATH``) shared by every
  process on one host. Writers serialize with ``BEGIN IMMEDIATE``.
* ``postgres``: one table (``RHNS_RATE_LIMIT_DATABASE_URL``) shared by every
  replica. Buckets are row-locked and refilled with the database clock, so
  replica clock skew cannot mint tokens. Apply
  ``infra/postgres_control_plane_schema.sql`` first.

Shared stores fail closed: if the store cannot be reached, requests are denied
with 503 rather than admitted without a limit.
"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Optional, Tuple

from fastapi import HTTPException, Request

from .auth import _supplied_token
from .pg_pool import ConnectionPool

DEFAULT_LIMIT_PER_MINUTE = 60
MAX_TRACKED_CLIENTS = 10_000
# Shared stores delete buckets idle long enough to have refilled completely
# (a full bucket and a missing one behave the same) every this many requests.
CLEANUP_EVERY = 1000
MAX_BUCKET_KEY_CHARS = 200


class RateLimitBackendError(RuntimeError):
    """The shared rate-limit store is unavailable; the request must be denied."""


def _validated_limit(per_minute: int) -> int:
    if type(per_minute) is not int or per_minute < 1:
        raise ValueError("per_minute must be a positive integer")
    return per_minute


def _refill(tokens: float, last: float, now: float, capacity: float,
            rate: float, cost: int) -> Tuple[bool, float, float, float]:
    """One token-bucket step: (allowed, retry_after, tokens_left, timestamp).

    A clock that moved backwards grants no refill and never rewinds the
    bucket's timestamp.
    """
    now = max(now, last)
    tokens = min(capacity, tokens + (now - last) * rate)
    if tokens >= cost:
        return True, 0.0, tokens - cost, now
    return False, (cost - tokens) / rate, tokens, now


def _per_minute_from_env(variable: str) -> int:
    raw = os.getenv(variable, "").strip()
    try:
        per_minute = int(raw) if raw else DEFAULT_LIMIT_PER_MINUTE
    except ValueError:
        per_minute = DEFAULT_LIMIT_PER_MINUTE
    return max(per_minute, 1)


class RateLimiter:
    """Token bucket per client key: ``capacity`` tokens refilled over 60 seconds."""

    backend = "memory"
    scope = "process"

    def __init__(self, per_minute: int = DEFAULT_LIMIT_PER_MINUTE,
                 clock: Callable[[], float] = time.monotonic,
                 max_clients: int = MAX_TRACKED_CLIENTS):
        _validated_limit(per_minute)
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
        return cls(per_minute=_per_minute_from_env(variable))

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
    """Token buckets in one SQLite file shared by every process on a host."""

    backend = "sqlite"
    scope = "host"

    def __init__(self, database_path: str, per_minute: int = DEFAULT_LIMIT_PER_MINUTE,
                 clock: Callable[[], float] = time.time):
        if not database_path:
            raise ValueError("database_path must be a non-empty path")
        _validated_limit(per_minute)
        self.capacity = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self.clock = clock
        self.database_path = (
            database_path if database_path == ":memory:"
            else str(Path(database_path).expanduser())
        )
        if self.database_path != ":memory:":
            Path(self.database_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._calls = 0
        # isolation_level=None: transactions are opened explicitly below.
        self._connection = sqlite3.connect(
            self.database_path, timeout=5, check_same_thread=False, isolation_level=None
        )
        self._connection.execute("PRAGMA busy_timeout = 5000")
        if self.database_path != ":memory:":
            self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS rhns_rate_limits ("
            "bucket_key TEXT PRIMARY KEY, tokens REAL NOT NULL, updated_at REAL NOT NULL)"
        )

    def acquire(self, key: str, cost: int = 1) -> Tuple[bool, float]:
        if cost < 1:
            raise ValueError("cost must be positive")
        if cost > self.capacity:
            return False, math.inf
        key = key[:MAX_BUCKET_KEY_CHARS]
        with self._lock:
            try:
                connection = self._connection
                connection.execute("BEGIN IMMEDIATE")
                try:
                    now = self.clock()
                    row = connection.execute(
                        "SELECT tokens, updated_at FROM rhns_rate_limits WHERE bucket_key = ?",
                        (key,),
                    ).fetchone()
                    tokens, last = (row if row else (self.capacity, now))
                    allowed, retry_after, left, stamp = _refill(
                        tokens, last, now, self.capacity, self.refill_per_second, cost
                    )
                    connection.execute(
                        "INSERT INTO rhns_rate_limits (bucket_key, tokens, updated_at) "
                        "VALUES (?, ?, ?) ON CONFLICT(bucket_key) DO UPDATE SET "
                        "tokens = excluded.tokens, updated_at = excluded.updated_at",
                        (key, left, stamp),
                    )
                    self._calls += 1
                    if self._calls % CLEANUP_EVERY == 0:
                        connection.execute(
                            "DELETE FROM rhns_rate_limits WHERE updated_at < ?",
                            (now - 2 * self.capacity / self.refill_per_second,),
                        )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                raise RateLimitBackendError("SQLite rate-limit store unavailable") from exc
        return allowed, retry_after

    def reset(self) -> None:
        with self._lock:
            self._connection.execute("DELETE FROM rhns_rate_limits")

    def close(self) -> None:
        with self._lock:
            self._connection.close()


class PostgresRateLimiter:
    """Token buckets in PostgreSQL, shared by every replica (cluster-wide limit).

    Each request opens one short transaction: ensure the bucket row exists,
    lock it with ``SELECT ... FOR UPDATE``, read the database clock after the
    lock is held, then write the new balance. The table is created by the
    control-plane migration, never at startup.
    """

    backend = "postgres"
    scope = "cluster"

    def __init__(self, dsn: str, per_minute: int = DEFAULT_LIMIT_PER_MINUTE, *,
                 pool_size: int = 8):
        if not dsn or not dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("RHNS_RATE_LIMIT_DATABASE_URL must be a PostgreSQL URL")
        _validated_limit(per_minute)
        self.capacity = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self._calls = 0
        self._calls_lock = threading.Lock()
        # Pooled, bounded connections: a burst of requests (even unauthenticated
        # ones, which are limited before authentication) neither pays a new
        # connection each nor exhausts the server's connection slots.
        self._pool = ConnectionPool(dsn, max_size=pool_size, max_idle=min(4, pool_size))

    def acquire(self, key: str, cost: int = 1) -> Tuple[bool, float]:
        if cost < 1:
            raise ValueError("cost must be positive")
        if cost > self.capacity:
            return False, math.inf
        key = key[:MAX_BUCKET_KEY_CHARS]
        with self._calls_lock:
            self._calls += 1
            cleanup = self._calls % CLEANUP_EVERY == 0
        try:
            with self._pool.transaction() as cur:
                cur.execute(
                    "INSERT INTO rhns_rate_limits (bucket_key, tokens, updated_at) "
                    "VALUES (%s, %s, EXTRACT(EPOCH FROM clock_timestamp())) "
                    "ON CONFLICT (bucket_key) DO NOTHING",
                    (key, self.capacity),
                )
                cur.execute(
                    "SELECT tokens, updated_at FROM rhns_rate_limits "
                    "WHERE bucket_key = %s FOR UPDATE",
                    (key,),
                )
                tokens, last = cur.fetchone()
                cur.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())::float8")
                now = float(cur.fetchone()[0])
                allowed, retry_after, left, stamp = _refill(
                    float(tokens), float(last), now, self.capacity,
                    self.refill_per_second, cost,
                )
                cur.execute(
                    "UPDATE rhns_rate_limits SET tokens = %s, updated_at = %s "
                    "WHERE bucket_key = %s",
                    (left, stamp, key),
                )
                if cleanup:
                    cur.execute(
                        "DELETE FROM rhns_rate_limits WHERE updated_at < %s",
                        (now - 2 * self.capacity / self.refill_per_second,),
                    )
        except Exception as exc:  # driver missing, network, permissions, schema, pool exhausted
            raise RateLimitBackendError("PostgreSQL rate-limit store unavailable") from exc
        return allowed, retry_after

    def reset(self) -> None:
        try:
            with self._pool.transaction() as cur:
                cur.execute("DELETE FROM rhns_rate_limits")
        except Exception as exc:
            raise RateLimitBackendError("PostgreSQL rate-limit store unavailable") from exc

    def close(self) -> None:
        self._pool.close()


def rate_limiter_from_env(variable: str = "RHNS_RATE_LIMIT_PER_MINUTE"):
    """Build the limiter named by ``RHNS_RATE_LIMIT_BACKEND``.

    Unknown backends and missing store locations raise ValueError at startup,
    so a misconfigured shared limit is loud rather than silently per-process.
    """
    per_minute = _per_minute_from_env(variable)
    backend = os.getenv("RHNS_RATE_LIMIT_BACKEND", "").strip().lower() or "memory"
    if backend == "memory":
        return RateLimiter(per_minute=per_minute)
    if backend == "sqlite":
        path = os.getenv("RHNS_RATE_LIMIT_DB_PATH", "").strip()
        if not path:
            raise ValueError("RHNS_RATE_LIMIT_BACKEND=sqlite requires RHNS_RATE_LIMIT_DB_PATH")
        return SQLiteRateLimiter(path, per_minute=per_minute)
    if backend == "postgres":
        dsn = os.getenv("RHNS_RATE_LIMIT_DATABASE_URL", "").strip()
        if not dsn:
            raise ValueError(
                "RHNS_RATE_LIMIT_BACKEND=postgres requires RHNS_RATE_LIMIT_DATABASE_URL"
            )
        return PostgresRateLimiter(dsn, per_minute=per_minute)
    raise ValueError("RHNS_RATE_LIMIT_BACKEND must be memory, sqlite or postgres")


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
    try:
        allowed, retry_after = limiter.acquire(client_key(request, authenticated), cost)
    except RateLimitBackendError:
        raise HTTPException(
            status_code=503, detail="Rate limiter unavailable; request denied."
        ) from None
    if not allowed:
        headers = {} if math.isinf(retry_after) else {
            "Retry-After": str(max(1, math.ceil(retry_after)))
        }
        detail = (
            "Request cost exceeds the rate limit capacity."
            if math.isinf(retry_after) else "Rate limit exceeded."
        )
        raise HTTPException(status_code=429, detail=detail, headers=headers)
