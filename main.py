"""RHNS API: reasoning requests are verified before any downstream execution.

The /reason endpoint validates a proposed plan and records the decision.
It does not execute actions.
"""
from __future__ import annotations

import json
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware

from audit.ledger import AuditLedger, SQLiteAuditLedger
from audit.postgres_ledger import PostgresAuditLedger
from security import (
    Principal,
    SQLiteRateLimiter,
    authenticate,
    bearer_scheme,
    configured_tenant_count,
    enforce_rate_limit,
    rate_limiter_from_env,
    require_principal,
)
from symbolic.plan_verifier import verify_plan

MAX_REQUEST_BYTES = 64 * 1024

app = FastAPI(
    title="RHNS AI",
    description="Recursive Hierarchical Network System — governed plan verification",
    version="1.2.0",
)

configured_origins = [
    item.strip() for item in os.getenv("RHNS_ALLOWED_ORIGINS", "").split(",")
    if item.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

rate_limiter = rate_limiter_from_env()

audit_database_url = os.getenv("RHNS_AUDIT_DATABASE_URL", "").strip()
audit_database_path = os.getenv("RHNS_AUDIT_DB_PATH", "").strip()
ledger = (
    PostgresAuditLedger(audit_database_url) if audit_database_url
    else SQLiteAuditLedger(audit_database_path) if audit_database_path
    else AuditLedger()
)


def _storage_ready() -> bool:
    if isinstance(ledger, PostgresAuditLedger):
        return True
    # Ephemeral Vercel filesystem is not a durable audit destination.
    return not os.getenv("VERCEL") and isinstance(ledger, SQLiteAuditLedger) and ledger.persistent


def _persistence_required() -> bool:
    # A public/stateless Vercel host may never override the durability gate.
    return bool(os.getenv("VERCEL")) or os.getenv(
        "RHNS_REQUIRE_PERSISTENT_AUDIT", "true"
    ).lower() not in {"0", "false", "no"}



@app.get("/")
def root() -> dict[str, Any]:
    return {
        "system": "RHNS AI",
        "version": app.version,
        "status": "available",
        "capabilities": {
            "plan_verification": True,
            "deterministic_policy_gate": True,
            "hash_chained_audit": True,
            "audit_storage": "postgres" if isinstance(ledger, PostgresAuditLedger) else "sqlite" if isinstance(ledger, SQLiteAuditLedger) else "in_memory",
            "plan_execution": False,
            "persistent_audit_storage": _storage_ready(),
            "authentication_configured": configured_tenant_count() > 0,
            "configured_tenants": configured_tenant_count(),
            "rate_limit_per_minute": int(rate_limiter.capacity),
        },
    }


@app.get("/health")
def health() -> dict[str, Any]:
    try:
        chain_valid = ledger.verify_chain()
    except Exception:
        chain_valid = False
    persistent_required = _persistence_required()
    storage_ready = _storage_ready()
    if not chain_valid or (persistent_required and not storage_ready):
        raise HTTPException(status_code=503, detail="RHNS audit subsystem is not ready.")
    return {
        "status": "healthy",
        "system": "RHNS AI",
        "audit_chain_valid": chain_valid,
        "persistent_audit": storage_ready,
    }


@app.get("/architecture")
def architecture() -> dict[str, Any]:
    return {
        "system": "RHNS AI",
        "implemented": [
            "typed plan validation",
            "deterministic allowlist and side-effect policy checks",
            "structured violation reports",
            "hash-chained audit ledger",
            "per-tenant bearer-token authentication on /reason",
            "SQLite-shared (single-host) token-bucket rate limiting on /reason"
            if isinstance(rate_limiter, SQLiteRateLimiter)
            else "per-process token-bucket rate limiting on /reason",
            "durable PostgreSQL audit storage" if isinstance(ledger, PostgresAuditLedger)
            else "SQLite persistent audit storage" if _storage_ready()
            else "in-memory or ephemeral audit storage",
        ],
        "not_implemented": [
            "LLM planning or generation",
            "persistent memory or graph retrieval",
            "plan execution",
            *([] if _storage_ready() else ["persistent audit storage"]),
            "cluster-wide rate limiting across hosts"
            + ("" if isinstance(rate_limiter, SQLiteRateLimiter) else " (limits are per process)"),
        ],
    }


def _authorize(request: Request) -> Principal:
    return require_principal(request)


async def _read_bounded_json(request: Request) -> Any:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json.")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                raise HTTPException(status_code=413, detail="Request body exceeds the 64 KiB limit.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.")

    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise HTTPException(status_code=413, detail="Request body exceeds the 64 KiB limit.")
        chunks.append(chunk)

    try:
        return json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.")


@app.post("/reason", dependencies=[Security(bearer_scheme)])
async def reason(request: Request) -> dict[str, Any]:
    enforce_rate_limit(rate_limiter, request, principal=authenticate(request))
    principal = _authorize(request)
    persistent_required = _persistence_required()
    storage_ready = _storage_ready()
    if persistent_required and not storage_ready:
        raise HTTPException(
            status_code=503,
            detail="Reasoning endpoint disabled: persistent audit storage is required.",
        )
    payload = await _read_bounded_json(request)
    result = verify_plan(payload)

    # Do not issue a decision if the existing audit history is already invalid.
    try:
        if not ledger.verify_chain():
            raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")
        audit_entry = ledger.record(
            "symbolic.plan_verifier",
            "plan_verification",
            {
                "tenant_id": principal.tenant_id,
                "status": result.status,
                "approved": result.approved,
                "violation_rule_ids": [item.rule_id for item in result.violations],
                "checked_actions": result.checked_actions,
            },
        )
        chain_valid = ledger.verify_chain()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Audit storage unavailable; request denied.")

    if not chain_valid:
        raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")

    return {
        "system": "RHNS AI",
        "tenant_id": principal.tenant_id,
        "verification": result.to_dict(),
        "approval_scope": "policy_validation_only_not_execution_authorization",
        "plan_summary": {
            "received": True,
            "action_count": result.checked_actions,
        },
        "execution": {
            "performed": False,
            "reason": "Verification endpoint never executes actions.",
        },
        "audit": {
            "index": audit_entry.index,
            "hash": audit_entry.hash,
            "chain_valid": chain_valid,
            "storage": "postgres" if isinstance(ledger, PostgresAuditLedger) else "sqlite" if isinstance(ledger, SQLiteAuditLedger) else "in_memory",
        },
    }
