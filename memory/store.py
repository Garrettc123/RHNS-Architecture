"""Durable, tenant-scoped episode storage backed by SQLite.

Every row carries a ``tenant_id`` and every query filters on it, so one tenant
cannot read or count another tenant's episodes through this interface. This is
logical isolation inside one database file, not cryptographic isolation: anyone
with filesystem access to the database can read all tenants. Protect the file
with deployment-level controls.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not TENANT_ID_PATTERN.match(tenant_id):
        raise ValueError(
            "tenant_id must be 1-128 characters of letters, digits, '_', '.', ':' or '-'"
        )
    return tenant_id


def _canonical_metadata(metadata: Optional[Dict[str, Any]]) -> str:
    try:
        return json.dumps(
            metadata or {}, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("episode metadata must be finite JSON-compatible values") from exc


class SQLiteMemoryStore:
    """Thread-safe SQLite store for episodic memory records."""

    def __init__(self, database_path: str):
        if not database_path:
            raise ValueError("database_path must be a non-empty path")
        self.database_path = (
            database_path if database_path == ":memory:"
            else str(Path(database_path).expanduser())
        )
        if self.database_path != ":memory:":
            Path(self.database_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.database_path, timeout=10, check_same_thread=False
        )
        self._connection.row_factory = sqlite3.Row
        # SQLite's built-in lower()/LIKE only fold ASCII. Use Python's
        # str.lower() so durable recall matches in-process recall exactly.
        self._connection.create_function(
            "py_lower", 1,
            lambda value: value.lower() if isinstance(value, str) else value,
            deterministic=True,
        )
        with self._lock:
            self._connection.execute("PRAGMA busy_timeout = 10000")
            if self.database_path != ":memory:":
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = FULL")
            self._connection.executescript("""
                CREATE TABLE IF NOT EXISTS memory_episodes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    episode_id TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    action TEXT NOT NULL,
                    observation TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    UNIQUE (tenant_id, episode_id)
                );
                CREATE INDEX IF NOT EXISTS memory_episodes_tenant_seq
                    ON memory_episodes (tenant_id, seq);
            """)
            self._connection.commit()

    @property
    def persistent(self) -> bool:
        return self.database_path != ":memory:"

    def append(self, tenant_id: str, episode_id: str, timestamp: float, action: str,
               observation: str, outcome: str, metadata: Optional[Dict[str, Any]]) -> None:
        validate_tenant_id(tenant_id)
        metadata_json = _canonical_metadata(metadata)
        with self._lock:
            self._write(
                "INSERT INTO memory_episodes "
                "(tenant_id, episode_id, timestamp, action, observation, outcome, metadata_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, episode_id, timestamp, action, observation, outcome, metadata_json),
            )

    def _write(self, sql: str, params: tuple) -> sqlite3.Cursor:
        """Run one write and commit; on any failure roll back so the
        transaction (and SQLite's write lock) is never left open. Caller holds _lock."""
        try:
            cursor = self._connection.execute(sql, params)
            self._connection.commit()
            return cursor
        except BaseException:
            self._connection.rollback()
            raise

    def _rows(self, sql: str, params: tuple) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
        return [
            {
                "episode_id": row["episode_id"],
                "timestamp": row["timestamp"],
                "action": row["action"],
                "observation": row["observation"],
                "outcome": row["outcome"],
                "metadata": json.loads(row["metadata_json"]),
            }
            for row in rows
        ]

    def all(self, tenant_id: str) -> List[Dict[str, Any]]:
        validate_tenant_id(tenant_id)
        return self._rows(
            "SELECT * FROM memory_episodes WHERE tenant_id = ? ORDER BY seq",
            (tenant_id,),
        )

    def recent(self, tenant_id: str, n: int) -> List[Dict[str, Any]]:
        validate_tenant_id(tenant_id)
        # SQLite treats a negative LIMIT as "no limit"; never let that through.
        if type(n) is not int or n < 0:
            raise ValueError("n must be a non-negative integer")
        if n == 0:
            return []
        rows = self._rows(
            "SELECT * FROM memory_episodes WHERE tenant_id = ? ORDER BY seq DESC LIMIT ?",
            (tenant_id, n),
        )
        rows.reverse()
        return rows

    def by_outcome(self, tenant_id: str, keyword: str) -> List[Dict[str, Any]]:
        validate_tenant_id(tenant_id)
        return self._rows(
            "SELECT * FROM memory_episodes WHERE tenant_id = ? "
            "AND instr(py_lower(outcome), ?) > 0 ORDER BY seq",
            (tenant_id, keyword.lower()),
        )

    def count(self, tenant_id: str) -> int:
        validate_tenant_id(tenant_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS n FROM memory_episodes WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        return int(row["n"])

    def delete_tenant(self, tenant_id: str) -> int:
        """Erase every episode for one tenant (e.g. a data-deletion request)."""
        validate_tenant_id(tenant_id)
        with self._lock:
            cursor = self._write(
                "DELETE FROM memory_episodes WHERE tenant_id = ?", (tenant_id,)
            )
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._connection.close()
