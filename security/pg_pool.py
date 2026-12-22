"""A small, bounded PostgreSQL connection pool (psycopg 3, no extra dependency).

Opening a connection costs a TCP handshake, TLS and SCRAM authentication on
every call, which the rate limiter would otherwise pay on every request, even
for requests that end in 401 or 429. The pool keeps a few idle connections,
caps open connections per process (so a burst cannot exhaust the server's
``max_connections``), and checks a connection that sat idle before reusing it.

Each ``transaction()`` is one database transaction: committed on success,
rolled back on any error. A connection is returned to the pool only if it is
open, not broken, and idle; anything else is closed.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator


class PoolExhausted(RuntimeError):
    """No connection became available in time; the caller must fail closed."""


class ConnectionPool:
    def __init__(self, dsn: str, *, max_size: int = 8, max_idle: int = 4,
                 acquire_timeout: float = 5.0, idle_check_after: float = 30.0,
                 connect_timeout: int = 5):
        if max_size < 1 or not 0 <= max_idle <= max_size:
            raise ValueError("pool sizes must satisfy 0 <= max_idle <= max_size and max_size >= 1")
        self._dsn = dsn
        self._slots = threading.BoundedSemaphore(max_size)
        self._idle: list[tuple[object, float]] = []
        self._lock = threading.Lock()
        self.max_idle = max_idle
        self.acquire_timeout = acquire_timeout
        self.idle_check_after = idle_check_after
        self.connect_timeout = connect_timeout

    def _connect(self):
        import psycopg  # optional driver, imported only when a PostgreSQL backend is used

        return psycopg.connect(self._dsn, connect_timeout=self.connect_timeout)

    def _checkout(self):
        while True:
            with self._lock:
                if not self._idle:
                    break
                connection, last_used = self._idle.pop()
            if time.monotonic() - last_used < self.idle_check_after:
                return connection
            try:  # idle for a while: the server may have closed it
                connection.execute("SELECT 1")
                connection.rollback()
                return connection
            except Exception:
                self._close(connection)
        return self._connect()

    def _checkin(self, connection) -> None:
        from psycopg.pq import TransactionStatus

        healthy = (not connection.closed and not connection.broken
                   and connection.info.transaction_status == TransactionStatus.IDLE)
        with self._lock:
            if healthy and len(self._idle) < self.max_idle:
                self._idle.append((connection, time.monotonic()))
                return
        self._close(connection)

    @staticmethod
    def _close(connection) -> None:
        try:
            connection.close()
        except Exception:
            pass

    @contextmanager
    def transaction(self) -> Iterator[object]:
        """Yield a cursor inside one transaction; commit on success, roll back on error."""
        if not self._slots.acquire(timeout=self.acquire_timeout):
            raise PoolExhausted("no PostgreSQL connection available")
        connection = None
        try:
            connection = self._checkout()
            try:
                with connection.cursor() as cursor:
                    yield cursor
                connection.commit()
            except BaseException:
                try:
                    connection.rollback()
                except Exception:
                    self._close(connection)
                raise
        finally:
            if connection is not None:
                self._checkin(connection)
            self._slots.release()

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for connection, _ in idle:
            self._close(connection)
