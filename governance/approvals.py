"""Durable approval requests and execution grants, in SQLite or PostgreSQL.

Records only move forward. Both backends enforce this in the database itself
(a trigger), so neither an application bug nor the runtime credential can:

* delete a record;
* change what was requested (tenant, requester, plan digest, gated actions,
  expiry) or, once decided, who decided it and why;
* change a decision, or reissue a grant;
* move a grant anywhere but ``active -> consumed`` or ``active -> revoked``.

The plan body itself may be cleared (set to NULL) for retention; its digest
stays. ``expired`` is derived at read time from ``expires_at``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

TABLE = "rhns_approval_requests"
STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED = "pending", "approved", "rejected"
GRANT_ACTIVE, GRANT_CONSUMED, GRANT_REVOKED = "active", "consumed", "revoked"

COLUMNS = (
    "request_id", "tenant_id", "requester_key_id", "plan_digest", "plan_json",
    "gated_actions_json", "actions_json", "note", "status", "created_at",
    "expires_at", "decided_at", "approver_key_id", "decision_reason", "grant_id",
    "grant_token", "grant_sha256", "grant_expires_at", "grant_status",
    "consumed_at", "consumer_key_id", "revoked_at", "revoked_by_key_id",
    "revoke_reason",
)
_SELECT = "SELECT " + ", ".join(COLUMNS) + f" FROM {TABLE}"

_SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    request_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    requester_key_id TEXT NOT NULL,
    plan_digest TEXT NOT NULL,
    plan_json TEXT,
    gated_actions_json TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL,
    approver_key_id TEXT,
    decision_reason TEXT,
    grant_id TEXT UNIQUE,
    grant_token TEXT,
    grant_sha256 TEXT,
    grant_expires_at REAL,
    grant_status TEXT CHECK (grant_status IS NULL OR grant_status IN ('active', 'consumed', 'revoked')),
    consumed_at REAL,
    consumer_key_id TEXT,
    revoked_at REAL,
    revoked_by_key_id TEXT,
    revoke_reason TEXT,
    CONSTRAINT rhns_approval_grant_shape CHECK ((grant_id IS NULL) = (grant_status IS NULL)),
    CONSTRAINT rhns_approval_grant_only_when_approved CHECK ((status = 'approved') = (grant_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS rhns_approval_requests_tenant_status
    ON {TABLE} (tenant_id, status, created_at);
-- Born pending, with no decision or grant, and never replaced: SQLite's
-- INSERT OR REPLACE deletes the old row without firing DELETE triggers.
CREATE TRIGGER IF NOT EXISTS rhns_approval_born_pending BEFORE INSERT ON {TABLE}
WHEN (
    NEW.status IS 'pending' AND NEW.decided_at IS NULL AND NEW.approver_key_id IS NULL
    AND NEW.decision_reason IS NULL AND NEW.grant_id IS NULL AND NEW.grant_token IS NULL
    AND NEW.grant_sha256 IS NULL AND NEW.grant_expires_at IS NULL AND NEW.grant_status IS NULL
    AND NEW.consumed_at IS NULL AND NEW.consumer_key_id IS NULL AND NEW.revoked_at IS NULL
    AND NEW.revoked_by_key_id IS NULL AND NEW.revoke_reason IS NULL
    AND NOT EXISTS (SELECT 1 FROM {TABLE} WHERE request_id = NEW.request_id)
) IS NOT 1
BEGIN
    SELECT RAISE(ABORT, 'approval records are born pending and never replaced');
END;
CREATE TRIGGER IF NOT EXISTS rhns_approval_no_delete BEFORE DELETE ON {TABLE}
BEGIN
    SELECT RAISE(ABORT, 'approval records are append-only');
END;
-- "IS NOT 1" (not "NOT"): a NULL anywhere in the condition must block the
-- update, never let it through by three-valued logic.
CREATE TRIGGER IF NOT EXISTS rhns_approval_forward_only BEFORE UPDATE ON {TABLE}
WHEN (
    NEW.request_id IS OLD.request_id AND NEW.tenant_id IS OLD.tenant_id
    AND NEW.requester_key_id IS OLD.requester_key_id AND NEW.plan_digest IS OLD.plan_digest
    AND NEW.gated_actions_json IS OLD.gated_actions_json AND NEW.actions_json IS OLD.actions_json
    AND NEW.note IS OLD.note AND NEW.created_at IS OLD.created_at AND NEW.expires_at IS OLD.expires_at
    AND (NEW.plan_json IS OLD.plan_json OR NEW.plan_json IS NULL)
    AND (NEW.status IS OLD.status
         OR (OLD.status IS 'pending' AND (NEW.status IS 'approved' OR NEW.status IS 'rejected')))
    AND (OLD.decided_at IS NULL OR NEW.decided_at IS OLD.decided_at)
    AND (OLD.approver_key_id IS NULL OR NEW.approver_key_id IS OLD.approver_key_id)
    AND (OLD.decision_reason IS NULL OR NEW.decision_reason IS OLD.decision_reason)
    AND (OLD.grant_id IS NULL OR NEW.grant_id IS OLD.grant_id)
    AND (OLD.grant_token IS NULL OR NEW.grant_token IS OLD.grant_token)
    AND (OLD.grant_sha256 IS NULL OR NEW.grant_sha256 IS OLD.grant_sha256)
    AND (OLD.grant_expires_at IS NULL OR NEW.grant_expires_at IS OLD.grant_expires_at)
    AND (NEW.grant_status IS OLD.grant_status
         OR (OLD.grant_status IS NULL AND NEW.grant_status IS 'active' AND NEW.status IS 'approved')
         OR (OLD.grant_status IS 'active'
             AND (NEW.grant_status IS 'consumed' OR NEW.grant_status IS 'revoked')))
    AND (OLD.consumed_at IS NULL OR NEW.consumed_at IS OLD.consumed_at)
    AND (OLD.consumer_key_id IS NULL OR NEW.consumer_key_id IS OLD.consumer_key_id)
    AND (OLD.revoked_at IS NULL OR NEW.revoked_at IS OLD.revoked_at)
    AND (OLD.revoked_by_key_id IS NULL OR NEW.revoked_by_key_id IS OLD.revoked_by_key_id)
    AND (OLD.revoke_reason IS NULL OR NEW.revoke_reason IS OLD.revoke_reason)
) IS NOT 1
BEGIN
    SELECT RAISE(ABORT, 'approval records only move forward');
END;
"""


class ApprovalStoreError(RuntimeError):
    """The approval store is unavailable or not installed."""


def _row_to_record(row: Any) -> dict[str, Any]:
    record = dict(zip(COLUMNS, row))
    record["plan"] = json.loads(record.pop("plan_json")) if record["plan_json"] is not None else None
    record["gated_actions"] = json.loads(record.pop("gated_actions_json"))
    record["actions"] = json.loads(record.pop("actions_json"))
    return record


class _SQLApprovalStore:
    """Shared queries. Subclasses provide ``_run`` with their placeholder style."""

    backend = "abstract"

    def _run(self, sql: str, params: tuple, fetch: Optional[str] = None):
        raise NotImplementedError

    def create(self, record: dict[str, Any]) -> None:
        values = dict(record)
        values["plan_json"] = json.dumps(values.pop("plan"), sort_keys=True, separators=(",", ":"))
        values["gated_actions_json"] = json.dumps(values.pop("gated_actions"), sort_keys=True)
        values["actions_json"] = json.dumps(values.pop("actions"), sort_keys=True)
        columns = [column for column in COLUMNS if column in values]
        self._run(
            f"INSERT INTO {TABLE} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            tuple(values[column] for column in columns),
        )

    def get(self, tenant_id: str, request_id: str) -> Optional[dict[str, Any]]:
        row = self._run(_SELECT + " WHERE tenant_id = ? AND request_id = ?",
                        (tenant_id, request_id), "one")
        return _row_to_record(row) if row else None

    def get_by_grant(self, tenant_id: str, grant_id: str) -> Optional[dict[str, Any]]:
        row = self._run(_SELECT + " WHERE tenant_id = ? AND grant_id = ?",
                        (tenant_id, grant_id), "one")
        return _row_to_record(row) if row else None

    def list(self, tenant_id: str, *, status: Optional[str], now: float,
             limit: int = 50) -> list[dict[str, Any]]:
        if status == "expired":
            sql, params = (_SELECT + " WHERE tenant_id = ? AND status = 'pending' AND expires_at <= ?",
                           (tenant_id, now))
        elif status == STATUS_PENDING:
            sql, params = (_SELECT + " WHERE tenant_id = ? AND status = 'pending' AND expires_at > ?",
                           (tenant_id, now))
        elif status in (STATUS_APPROVED, STATUS_REJECTED):
            sql, params = _SELECT + " WHERE tenant_id = ? AND status = ?", (tenant_id, status)
        else:
            sql, params = _SELECT + " WHERE tenant_id = ?", (tenant_id,)
        rows = self._run(sql + " ORDER BY created_at DESC, request_id LIMIT ?",
                         params + (limit,), "all")
        return [_row_to_record(row) for row in rows]

    def decide(self, tenant_id: str, request_id: str, *, status: str, decided_at: float,
               approver_key_id: str, reason: str, grant: Optional[dict[str, Any]]) -> bool:
        grant = grant or {}
        count = self._run(
            f"UPDATE {TABLE} SET status = ?, decided_at = ?, approver_key_id = ?, "
            "decision_reason = ?, grant_id = ?, grant_token = ?, grant_sha256 = ?, "
            "grant_expires_at = ?, grant_status = ? "
            "WHERE tenant_id = ? AND request_id = ? AND status = 'pending' AND expires_at > ?",
            (status, decided_at, approver_key_id, reason, grant.get("grant_id"),
             grant.get("token"), grant.get("sha256"), grant.get("expires_at"),
             GRANT_ACTIVE if grant else None, tenant_id, request_id, decided_at),
            "count",
        )
        return count == 1

    def consume(self, tenant_id: str, grant_id: str, consumer_key_id: str, now: float) -> bool:
        count = self._run(
            f"UPDATE {TABLE} SET grant_status = 'consumed', consumed_at = ?, consumer_key_id = ? "
            "WHERE tenant_id = ? AND grant_id = ? AND grant_status = 'active' AND grant_expires_at > ?",
            (now, consumer_key_id, tenant_id, grant_id, now),
            "count",
        )
        return count == 1

    def revoke(self, tenant_id: str, request_id: str, *, revoked_by_key_id: str,
               reason: str, now: float) -> bool:
        count = self._run(
            f"UPDATE {TABLE} SET grant_status = 'revoked', revoked_at = ?, "
            "revoked_by_key_id = ?, revoke_reason = ? "
            "WHERE tenant_id = ? AND request_id = ? AND grant_status = 'active'",
            (now, revoked_by_key_id, reason, tenant_id, request_id),
            "count",
        )
        return count == 1


class SQLiteApprovalStore(_SQLApprovalStore):
    backend = "sqlite"

    def __init__(self, database_path: str):
        if not database_path:
            raise ValueError("database_path must be a non-empty path")
        self._sqlite3 = sqlite3
        self.database_path = (
            database_path if database_path == ":memory:"
            else str(Path(database_path).expanduser())
        )
        if self.database_path != ":memory:":
            Path(self.database_path).resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.database_path, timeout=10, check_same_thread=False, isolation_level=None
        )
        with self._lock:
            self._connection.execute("PRAGMA busy_timeout = 10000")
            if self.database_path != ":memory:":
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = FULL")
            self._connection.executescript(_SQLITE_SCHEMA)

    @property
    def durable(self) -> bool:
        return self.database_path != ":memory:" and not os.getenv("VERCEL")

    def _run(self, sql: str, params: tuple, fetch: Optional[str] = None):
        with self._lock:
            try:
                cursor = self._connection.execute(sql, params)
                if fetch == "one":
                    return cursor.fetchone()
                if fetch == "all":
                    return cursor.fetchall()
                return cursor.rowcount
            except self._sqlite3.Error as exc:
                raise ApprovalStoreError("SQLite approval store unavailable") from exc

    def close(self) -> None:
        with self._lock:
            self._connection.close()


class PostgresApprovalStore(_SQLApprovalStore):
    """Approval records in PostgreSQL. The schema comes from the control-plane migration."""

    backend = "postgres"
    durable = True

    def __init__(self, dsn: str, *, pool_size: int = 8):
        if not dsn or not dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("RHNS_APPROVALS_DATABASE_URL must be a PostgreSQL URL")
        from security.pg_pool import ConnectionPool

        self._pool = ConnectionPool(dsn, max_size=pool_size, max_idle=min(4, pool_size))
        try:
            with self._pool.transaction() as cur:
                cur.execute(f"SELECT request_id FROM {TABLE} LIMIT 0")
                cur.execute(
                    "SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = %s::regclass "
                    "AND tgname IN ('rhns_approval_forward_only', 'rhns_approval_no_delete', "
                    "'rhns_approval_no_truncate', 'rhns_approval_born_pending') AND NOT tgisinternal",
                    (TABLE,),
                )
                triggers = cur.fetchone()[0]
                cur.execute(
                    "SELECT COUNT(*) FROM pg_constraint WHERE conrelid = %s::regclass AND conname IN "
                    "('rhns_approval_grant_shape', 'rhns_approval_grant_only_when_approved')",
                    (TABLE,),
                )
                if triggers != 4 or cur.fetchone()[0] != 2:
                    raise ApprovalStoreError("approval forward-only protection is not installed")
        except ApprovalStoreError:
            raise
        except Exception as exc:
            raise ApprovalStoreError(
                "approval schema unavailable; apply infra/postgres_control_plane_schema.sql"
            ) from exc

    def _run(self, sql: str, params: tuple, fetch: Optional[str] = None):
        try:
            with self._pool.transaction() as cur:
                cur.execute(sql.replace("?", "%s"), params)
                if fetch == "one":
                    return cur.fetchone()
                if fetch == "all":
                    return cur.fetchall()
                return cur.rowcount
        except Exception as exc:  # driver, network, constraint or trigger, pool exhausted
            raise ApprovalStoreError("PostgreSQL approval store unavailable") from exc

    def close(self) -> None:
        self._pool.close()


def approval_store_config() -> dict[str, Any]:
    """Describe the configured store from the environment alone (no connection)."""
    dsn = os.getenv("RHNS_APPROVALS_DATABASE_URL", "").strip()
    path = os.getenv("RHNS_APPROVALS_DB_PATH", "").strip()
    if dsn and path:
        return {"backend": "invalid", "durable": False}
    if dsn:
        return {"backend": "postgres", "durable": True}
    if path:
        return {"backend": "sqlite", "durable": path != ":memory:" and not os.getenv("VERCEL")}
    return {"backend": "in_memory", "durable": False}


_store_lock = threading.Lock()
_store_cache: Optional[tuple[tuple, _SQLApprovalStore]] = None


def approval_store_from_env() -> _SQLApprovalStore:
    """The configured store, cached per configuration. Failures are not cached.

    ``RHNS_APPROVALS_DATABASE_URL`` (PostgreSQL) or ``RHNS_APPROVALS_DB_PATH``
    (SQLite file). With neither, an in-memory store is used; it is not durable,
    so the API refuses to serve approvals from it when persistence is required.
    """
    global _store_cache
    dsn = os.getenv("RHNS_APPROVALS_DATABASE_URL", "").strip()
    path = os.getenv("RHNS_APPROVALS_DB_PATH", "").strip()
    if dsn and path:
        raise ApprovalStoreError("set RHNS_APPROVALS_DATABASE_URL or RHNS_APPROVALS_DB_PATH, not both")
    key = ("postgres", dsn) if dsn else ("sqlite", path or ":memory:")
    with _store_lock:
        if _store_cache is not None and _store_cache[0] == key:
            return _store_cache[1]
    try:
        store = PostgresApprovalStore(dsn) if dsn else SQLiteApprovalStore(path or ":memory:")
    except ValueError as exc:
        raise ApprovalStoreError(str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise ApprovalStoreError("approval store could not be opened") from exc
    with _store_lock:
        # Two first requests may race to build a store: keep the one cached
        # first, so an in-memory store never splits writes across instances.
        if _store_cache is not None and _store_cache[0] == key:
            winner = _store_cache[1]
        else:
            _store_cache, winner = (key, store), store
    if winner is not store:
        store.close()
    return winner
