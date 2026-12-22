"""RHNS API: reasoning requests are verified before any downstream execution.

The /reason endpoint validates a proposed plan and records the decision.
It does not execute actions.
"""
from __future__ import annotations

import json
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from audit.ledger import AuditLedger, SQLiteAuditLedger
from audit.postgres_ledger import PostgresAuditLedger
from governance.approvals import approval_store_config, approval_store_from_env
from governance.router import build_control_plane_router
from governance.service import ControlPlane
from security import (
    SCOPE_PLAN_VERIFY,
    CredentialConfigError,
    Principal,
    bearer_scheme,
    bearer_token_is_valid,
    enforce_rate_limit,
    rate_limiter_from_env,
    require_scope,
)
from security.body_limit import BodySizeLimitMiddleware
from security.credentials import credentials_configured
from security.credentials import summary as credential_summary
from security.signing import current_keyring, signing_summary
from symbolic.plan_verifier import verify_plan

MAX_REQUEST_BYTES = 64 * 1024

app = FastAPI(
    title="RHNS AI",
    description="Recursive Hierarchical Network System — governed plan verification",
    version="1.3.0",
)

configured_origins = [
    item.strip() for item in os.getenv("RHNS_ALLOWED_ORIGINS", "").split(",")
    if item.strip()
]
# Cap every body before routing, so no endpoint buffers more than 64 KiB.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BYTES)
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


def _storage_name() -> str:
    if isinstance(ledger, PostgresAuditLedger):
        return "postgres"
    return "sqlite" if isinstance(ledger, SQLiteAuditLedger) else "in_memory"


# Approvals, grants and signed audit evidence. Providers are looked up on every
# call, so the ledger, limiter and store can be swapped (tests, rotation).
control_plane = ControlPlane(
    ledger=lambda: ledger,
    store=approval_store_from_env,
    keyring=current_keyring,
    persistence_required=lambda: _persistence_required(),
    audit_storage_ready=lambda: _storage_ready(),
    audit_storage_name=lambda: _storage_name(),
    rate_limiter=lambda: rate_limiter,
)
app.include_router(build_control_plane_router(control_plane))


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
            "audit_storage": _storage_name(),
            "plan_execution": False,
            "plan_bound_approval_grants": True,
            "signed_audit_checkpoints": True,
            "program_search": True,
            "goal_planning": True,
            "persistent_audit_storage": _storage_ready(),
            "authentication_configured": _authentication_configured(),
            "tenant_bound_credentials": True,
            "rate_limit_per_minute": int(rate_limiter.capacity),
            "rate_limit_scope": getattr(rate_limiter, "scope", "process"),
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


def _approval_store_summary() -> dict[str, Any]:
    config = approval_store_config()
    if config["backend"] == "invalid":
        return {"state": "misconfigured", **config}
    ready = config["durable"] or not _persistence_required()
    return {"state": "configured" if ready else "not_durable", **config}


@app.get("/capabilities")
def capabilities() -> dict[str, Any]:
    """What is implemented, what is configured here, and what is unavailable.

    Configuration only: this public endpoint opens no database connection and
    reveals no secret, key id or tenant name.
    """
    signing = signing_summary()
    signing_public = {key: value for key, value in signing.items() if key != "active_kid"}
    approvals = _approval_store_summary()
    audit_ready = _storage_ready() or not _persistence_required()
    grants_state = (
        "configured"
        if signing["state"] == "active" and approvals["state"] == "configured" and audit_ready
        else "not_configured"
    )
    limiter_scope = getattr(rate_limiter, "scope", "process")
    return {
        "system": "RHNS AI",
        "version": app.version,
        "claims_boundary": (
            "Validates, authorizes and records. Never executes actions. Policy checks are "
            "deterministic rules, not proofs of factual truth. Signed checkpoints are "
            "tamper-evident only once exported somewhere the operator does not solely control."
        ),
        "capabilities": {
            "plan_verification": {"state": "active", "endpoint": "POST /reason",
                                  "verified_by": ["tests/test_plan_verifier.py", "tests/test_api_safety.py"]},
            "tenant_credentials": {**credential_summary(),
                                   "verified_by": ["tests/test_credentials.py"]},
            "audit_ledger": {"state": "active" if _storage_ready() else "not_durable",
                             "storage": _storage_name(),
                             "verified_by": ["tests/test_sqlite_audit_ledger.py",
                                             "tests/test_postgres_integration.py"]},
            "approval_store": {**approvals, "verified_by": ["tests/test_approvals.py",
                                                             "tests/test_postgres_integration.py"]},
            "signing_keys": {**signing_public, "jwks": "GET /.well-known/jwks.json"},
            "approval_grants": {"state": grants_state,
                                "endpoints": ["POST /approvals", "POST /approvals/{id}/decision",
                                              "POST /grants/redeem"],
                                "verified_by": ["tests/test_approvals.py",
                                                "tests/test_review_regressions.py"]},
            "signed_audit_checkpoints": {
                "state": "active" if signing["state"] == "active" else "not_configured",
                "endpoints": ["GET /audit/checkpoint", "GET /audit/consistency",
                              "GET /audit/receipts/{index}"],
                "verified_by": ["tests/test_merkle.py", "tests/test_audit_evidence.py"]},
            "external_anchoring": {
                "state": "operator_scheduled",
                "note": "Export checkpoints with tools/rhns_control.py; nothing is anchored automatically."},
            "rate_limiting": {"state": "active", "backend": getattr(rate_limiter, "backend", "memory"),
                              "scope": limiter_scope, "per_minute": int(rate_limiter.capacity),
                              "verified_by": ["tests/test_auth_rate_limit.py",
                                              "tests/test_shared_rate_limit.py"]},
            "plan_execution": {"state": "not_implemented",
                               "note": "Executors redeem single-use grants; RHNS never acts."},
            "neural_reasoning": {"state": "experimental",
                                 "note": "Untrained heads; scores must not authorize actions."},
        },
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
            "tenant-bound bearer credentials with explicit scopes",
            "plan-bound human approvals with signed, single-use execution grants",
            "signed RFC 9162 audit checkpoints, inclusion receipts and consistency proofs",
            f"{getattr(rate_limiter, 'scope', 'process')}-wide token-bucket rate limiting",
            "recursive program search with exact re-verification (/engine/solve)",
            "constraint-checked goal planning with an independent simulator (/engine/plan)",
            "durable PostgreSQL audit storage" if isinstance(ledger, PostgresAuditLedger)
            else "SQLite persistent audit storage" if _storage_ready()
            else "in-memory or ephemeral audit storage",
        ],
        "not_implemented": [
            "LLM planning or generation",
            "persistent memory or graph retrieval",
            "plan execution (executors redeem grants; RHNS never acts)",
            "automatic external anchoring of checkpoints",
            *([] if _storage_ready() else ["persistent audit storage"]),
            *([] if getattr(rate_limiter, "scope", "process") == "cluster"
              else ["cluster-wide rate limiting (set RHNS_RATE_LIMIT_BACKEND=postgres)"]),
        ],
    }


def _authentication_configured() -> bool:
    try:
        return credentials_configured()
    except CredentialConfigError:
        return False


def _authorize(request: Request, scope: str = SCOPE_PLAN_VERIFY) -> Principal:
    """Authenticate the caller; the tenant comes from the credential, never the body."""
    return require_scope(request, scope)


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
    except RecursionError:
        raise HTTPException(status_code=400, detail="Request body nests too deeply.") from None


def _guard_reason(request: Request) -> Principal:
    enforce_rate_limit(rate_limiter, request, authenticated=bearer_token_is_valid(request))
    return _authorize(request)


def _record_decision(result: Any, principal: Principal) -> tuple[Any, bool]:
    """Append one plan decision to a verified chain; 503 rather than an unaudited answer."""
    try:
        if not ledger.verify_chain():
            raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")
        audit_entry = ledger.record(
            "symbolic.plan_verifier",
            "plan_verification",
            {
                "status": result.status,
                "approved": result.approved,
                "violation_rule_ids": [item.rule_id for item in result.violations],
                "checked_actions": result.checked_actions,
                "tenant_id": principal.tenant_id,
                "key_id": principal.key_id,
            },
        )
        chain_valid = ledger.verify_chain()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Audit storage unavailable; request denied.")
    if not chain_valid:
        raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")
    return audit_entry, chain_valid


@app.post("/reason", dependencies=[Security(bearer_scheme)])
async def reason(request: Request) -> dict[str, Any]:
    # Limiter, credential lookup and ledger I/O can block: keep them off the event loop.
    principal = await run_in_threadpool(_guard_reason, request)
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
    audit_entry, chain_valid = await run_in_threadpool(_record_decision, result, principal)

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
                "storage": _storage_name(),
        },
    }


def _storage_name() -> str:
    if isinstance(ledger, PostgresAuditLedger):
        return "postgres"
    return "sqlite" if isinstance(ledger, SQLiteAuditLedger) else "in_memory"


def _audit(module: str, event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Record a decision; no answer leaves the server without an intact audit entry."""
    try:
        if not ledger.verify_chain():
            raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")
        entry = ledger.record(module, event, payload)
        chain_valid = ledger.verify_chain()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Audit storage unavailable; request denied.")
    if not chain_valid:
        raise HTTPException(status_code=503, detail="Audit integrity check failed; request denied.")
    return {"index": entry.index, "hash": entry.hash, "chain_valid": chain_valid, "storage": _storage_name()}


async def _engine_call(request: Request, handler) -> dict[str, Any]:
    enforce_rate_limit(rate_limiter, request, authenticated=bearer_token_is_valid(request))
    _authorize(request)
    if _persistence_required() and not _storage_ready():
        raise HTTPException(status_code=503, detail="Engine disabled: persistent audit storage is required.")
    payload = await _read_bounded_json(request)
    try:
        return await run_in_threadpool(handler, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _engine():
    """Import the engine on first use, so /reason and /health run without numpy."""
    from engine import service

    return service


@app.post("/engine/solve", dependencies=[Security(bearer_scheme)])
async def engine_solve(request: Request) -> dict[str, Any]:
    """Find a grid program that reproduces every example, then answer the test grids."""
    result = await _engine_call(request, lambda raw: _engine().solve(raw))
    audit = _audit("engine.solver", "solve", {
        "verdict": result["verdict"],
        "steps": result["steps"],
        "budget": result["budget"],
        "agreement": result["agreement"],
        "fingerprint": result["fingerprint"],
        "program_sha256": result["program_sha256"],
    })
    return {"system": "RHNS AI", **result,
            "execution": {"performed": False, "reason": "The engine computes answers; it never acts."},
            "audit": audit}


@app.post("/engine/plan", dependencies=[Security(bearer_scheme)])
async def engine_plan(request: Request) -> dict[str, Any]:
    """Plan from facts to a goal with permitted operators, checked by a simulator and the policy gate."""
    result = await _engine_call(request, lambda raw: _engine().plan(raw))
    audit = _audit("engine.planner", "plan", {
        "verdict": result["verdict"],
        "method": result["method"],
        "actions": [a["operator"] for a in result["plan"]],
        "excluded_operators": [o["id"] for o in result["excluded_operators"]],
    })
    return {"system": "RHNS AI", **result,
            "approval_scope": "plan_only_not_execution_authorization",
            "audit": audit}
