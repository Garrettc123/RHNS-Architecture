"""Shared-store rate limiting: SQLite across processes, factory, fail-closed behaviour."""
import multiprocessing
import sqlite3

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from security.rate_limit import (
    RateLimitBackendError,
    RateLimiter,
    SQLiteRateLimiter,
    _refill,
    enforce_rate_limit,
    rate_limiter_from_env,
)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _request():
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                    "client": ("203.0.113.9", 1234), "query_string": b""})


def _worker(path, attempts, queue):
    limiter = SQLiteRateLimiter(path, per_minute=10)
    allowed = sum(1 for _ in range(attempts) if limiter.acquire("shared")[0])
    limiter.close()
    queue.put(allowed)


def test_refill_never_rewinds_on_a_backwards_clock():
    allowed, retry, tokens, stamp = _refill(0.0, 100.0, 50.0, 10.0, 1.0, 1)
    assert (allowed, tokens, stamp) == (False, 0.0, 100.0)
    assert retry == pytest.approx(1.0)


def test_sqlite_limiter_blocks_then_refills(tmp_path):
    clock = Clock()
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=3, clock=clock)
    assert [limiter.acquire("k")[0] for _ in range(4)] == [True, True, True, False]
    clock.now += 20
    assert limiter.acquire("k")[0] is True
    assert limiter.acquire("other")[0] is True
    assert limiter.acquire("k", cost=4) == (False, float("inf"))


def test_two_sqlite_limiters_share_one_budget(tmp_path):
    path = str(tmp_path / "rl.db")
    clock = Clock()
    first = SQLiteRateLimiter(path, per_minute=4, clock=clock)
    second = SQLiteRateLimiter(path, per_minute=4, clock=clock)
    results = [limiter.acquire("k")[0] for limiter in (first, second, first, second, first)]
    assert results == [True, True, True, True, False]


def test_sqlite_limit_holds_across_processes(tmp_path):
    path = str(tmp_path / "rl.db")
    SQLiteRateLimiter(path, per_minute=10).close()  # create schema before the race
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    processes = [context.Process(target=_worker, args=(path, 10, queue)) for _ in range(4)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
        assert process.exitcode == 0
    total = sum(queue.get(timeout=10) for _ in processes)
    # 40 attempts against a 10-token bucket; refill during the run is at most a few tokens.
    assert 10 <= total <= 12


def test_sqlite_store_failure_raises_backend_error(tmp_path):
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=5)
    limiter._connection.execute("DROP TABLE rhns_rate_limits")
    with pytest.raises(RateLimitBackendError):
        limiter.acquire("k")


def test_sqlite_cleanup_removes_only_idle_buckets(tmp_path, monkeypatch):
    monkeypatch.setattr("security.rate_limit.CLEANUP_EVERY", 3)
    clock = Clock()
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=60, clock=clock)
    limiter.acquire("idle")
    clock.now += 1000
    limiter.acquire("busy")
    limiter.acquire("busy")  # third call triggers cleanup
    keys = {row[0] for row in sqlite3.connect(limiter.database_path).execute(
        "SELECT bucket_key FROM rhns_rate_limits")}
    assert keys == {"busy"}


def test_backend_outage_fails_closed_with_503():
    class Down:
        def acquire(self, key, cost=1):
            raise RateLimitBackendError("down")

    with pytest.raises(HTTPException) as error:
        enforce_rate_limit(Down(), _request())
    assert error.value.status_code == 503


def test_factory_selects_and_validates_backends(monkeypatch, tmp_path):
    for name in ("RHNS_RATE_LIMIT_BACKEND", "RHNS_RATE_LIMIT_DB_PATH", "RHNS_RATE_LIMIT_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_RATE_LIMIT_PER_MINUTE", "9")
    memory = rate_limiter_from_env()
    assert isinstance(memory, RateLimiter) and memory.capacity == 9 and memory.scope == "process"

    monkeypatch.setenv("RHNS_RATE_LIMIT_BACKEND", "sqlite")
    with pytest.raises(ValueError):
        rate_limiter_from_env()
    monkeypatch.setenv("RHNS_RATE_LIMIT_DB_PATH", str(tmp_path / "rl.db"))
    shared = rate_limiter_from_env()
    assert shared.scope == "host" and shared.capacity == 9

    monkeypatch.setenv("RHNS_RATE_LIMIT_BACKEND", "postgres")
    with pytest.raises(ValueError):
        rate_limiter_from_env()
    monkeypatch.setenv("RHNS_RATE_LIMIT_DATABASE_URL", "mysql://nope")
    with pytest.raises(ValueError):
        rate_limiter_from_env()
    monkeypatch.setenv("RHNS_RATE_LIMIT_DATABASE_URL", "postgresql://127.0.0.1:1/none")
    cluster = rate_limiter_from_env()
    assert cluster.scope == "cluster"
    # Unreachable database: denied, not admitted without a limit.
    with pytest.raises(RateLimitBackendError):
        cluster.acquire("k")

    monkeypatch.setenv("RHNS_RATE_LIMIT_BACKEND", "redis")
    with pytest.raises(ValueError):
        rate_limiter_from_env()
