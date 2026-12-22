"""HTTP routes for approvals, execution grants and signed audit evidence.

Every protected route rate-limits first (so failed authentication is bounded),
then authenticates and checks scope, and only then reads the body, the query
string or a numeric path value. Nothing an unauthenticated caller sends is
parsed, validated or echoed beyond the 64 KiB body cap. Bodies are validated
strictly (exact JSON types, no unknown fields), and errors never echo input.

Rate limiting, authentication and every store or ledger call can block on
I/O, so they run in the threadpool, never on the event loop.
"""
from __future__ import annotations

import re
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from governance.approvals import ApprovalStoreError
from governance.service import (
    GRANT_TTL_DEFAULT,
    GRANT_TTL_MAX,
    GRANT_TTL_MIN,
    REQUEST_TTL_DEFAULT,
    REQUEST_TTL_MAX,
    REQUEST_TTL_MIN,
    ApprovalService,
    ControlPlane,
    GovernanceError,
)
from security.auth import bearer_scheme, bearer_token_is_valid, require_bearer_token
from security.body_limit import read_bounded_json
from security.credentials import (
    SCOPE_APPROVAL_DECIDE,
    SCOPE_APPROVAL_REQUEST,
    SCOPE_AUDIT_READ,
    SCOPE_GRANT_REDEEM,
    Principal,
)
from security.rate_limit import enforce_rate_limit
from security.signing import MAX_TOKEN_BYTES, SigningUnavailable

_STRICT = ConfigDict(extra="forbid", strict=True)
_STATUSES = frozenset({"pending", "approved", "rejected", "expired"})
_NON_NEGATIVE = re.compile(r"[0-9]{1,10}")


class ApprovalRequestBody(BaseModel):
    model_config = _STRICT
    plan: dict[str, Any]
    ttl_seconds: int = Field(default=REQUEST_TTL_DEFAULT, ge=REQUEST_TTL_MIN, le=REQUEST_TTL_MAX)
    note: Optional[str] = Field(default=None, max_length=500)


class DecisionBody(BaseModel):
    model_config = _STRICT
    decision: Literal["approve", "reject"]
    plan_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    reason: str = Field(min_length=3, max_length=1000)
    grant_ttl_seconds: int = Field(default=GRANT_TTL_DEFAULT, ge=GRANT_TTL_MIN, le=GRANT_TTL_MAX)


class RevokeBody(BaseModel):
    model_config = _STRICT
    reason: str = Field(min_length=3, max_length=1000)


class RedeemBody(BaseModel):
    model_config = _STRICT
    grant: str = Field(min_length=1, max_length=MAX_TOKEN_BYTES)
    plan: dict[str, Any]
    consume: bool = True


class CheckpointVerifyBody(BaseModel):
    model_config = _STRICT
    checkpoint: str = Field(min_length=1, max_length=MAX_TOKEN_BYTES)


def _documented(model: type[BaseModel]) -> dict[str, Any]:
    """Describe a body in OpenAPI without letting FastAPI parse it before auth."""
    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": model.model_json_schema()}}}}


def _query(*params: tuple[str, dict[str, Any], bool]) -> dict[str, Any]:
    """Document query parameters that are parsed by hand after authentication."""
    return {"parameters": [{"name": name, "in": "query", "required": required, "schema": schema}
                           for name, schema, required in params]}


def _non_negative(value: Optional[str]) -> Optional[int]:
    return int(value) if value is not None and _NON_NEGATIVE.fullmatch(value) else None


_SECURED = [Security(bearer_scheme)]


def build_control_plane_router(control_plane: ControlPlane) -> APIRouter:
    service = ApprovalService(control_plane)
    router = APIRouter(tags=["rhns-control-plane"])

    def guard_sync(request: Request, scopes: tuple[str, ...]) -> Principal:
        enforce_rate_limit(control_plane.rate_limiter(), request,
                           authenticated=bearer_token_is_valid(request))
        principal = require_bearer_token(request)
        if not any(principal.has_scope(scope) for scope in scopes):
            raise HTTPException(
                status_code=403,
                detail=f"Credential '{principal.key_id}' lacks the {' or '.join(scopes)} scope.",
            )
        return principal

    async def guard(request: Request, *scopes: str) -> Principal:
        return await run_in_threadpool(guard_sync, request, scopes)

    async def body(request: Request, model: type[BaseModel]) -> Any:
        raw = await read_bounded_json(request)
        try:
            return model.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=[
                {"loc": list(item["loc"]), "msg": item["msg"], "type": item["type"]}
                for item in exc.errors(include_url=False, include_input=False)
            ]) from None

    def answer_sync(call):
        try:
            return call()
        except GovernanceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail()) from None
        except ApprovalStoreError:
            raise HTTPException(status_code=503, detail={
                "code": "approval_store_unavailable",
                "message": "The approval store is unavailable; retry later."}) from None

    async def answer(call):
        return await run_in_threadpool(answer_sync, call)

    @router.post("/approvals", status_code=201, dependencies=_SECURED,
                 openapi_extra=_documented(ApprovalRequestBody))
    async def create_approval(request: Request) -> dict[str, Any]:
        """Ask a human to authorize a plan that policy alone may not approve."""
        principal = await guard(request, SCOPE_APPROVAL_REQUEST)
        data = await body(request, ApprovalRequestBody)
        return await answer(lambda: service.request(principal, plan=data.plan,
                                                    ttl_seconds=data.ttl_seconds, note=data.note))

    @router.get("/approvals", dependencies=_SECURED, openapi_extra=_query(
        ("status", {"type": "string", "enum": sorted(_STATUSES)}, False),
        ("limit", {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}, False)))
    async def list_approvals(request: Request) -> dict[str, Any]:
        principal = await guard(request, SCOPE_APPROVAL_REQUEST, SCOPE_APPROVAL_DECIDE)
        status = request.query_params.get("status")
        raw_limit = request.query_params.get("limit")
        limit = 50 if raw_limit is None else _non_negative(raw_limit)
        if (status is not None and status not in _STATUSES) or limit is None or not 1 <= limit <= 200:
            raise HTTPException(status_code=422, detail=(
                "status must be pending, approved, rejected or expired; limit must be 1 to 200."))
        return await answer(lambda: service.list(principal, status=status, limit=limit))

    @router.get("/approvals/{request_id}", dependencies=_SECURED)
    async def get_approval(request_id: str, request: Request) -> dict[str, Any]:
        principal = await guard(request, SCOPE_APPROVAL_REQUEST, SCOPE_APPROVAL_DECIDE)
        return await answer(lambda: service.get(principal, request_id))

    @router.post("/approvals/{request_id}/decision", dependencies=_SECURED,
                 openapi_extra=_documented(DecisionBody))
    async def decide_approval(request_id: str, request: Request) -> dict[str, Any]:
        """Approve or reject. Approving returns a signed, single-use, short-lived grant."""
        principal = await guard(request, SCOPE_APPROVAL_DECIDE)
        data = await body(request, DecisionBody)
        return await answer(lambda: service.decide(
            principal, request_id, decision=data.decision, digest=data.plan_digest,
            reason=data.reason, grant_ttl_seconds=data.grant_ttl_seconds))

    @router.post("/approvals/{request_id}/revoke", dependencies=_SECURED,
                 openapi_extra=_documented(RevokeBody))
    async def revoke_grant(request_id: str, request: Request) -> dict[str, Any]:
        principal = await guard(request, SCOPE_APPROVAL_DECIDE)
        data = await body(request, RevokeBody)
        return await answer(lambda: service.revoke(principal, request_id, reason=data.reason))

    @router.post("/grants/redeem", dependencies=_SECURED, openapi_extra=_documented(RedeemBody))
    async def redeem_grant(request: Request) -> dict[str, Any]:
        """Verify a grant against the exact plan; with consume=true, use it up (once)."""
        principal = await guard(request, SCOPE_GRANT_REDEEM)
        data = await body(request, RedeemBody)
        return await answer(lambda: service.redeem(principal, token=data.grant, plan=data.plan,
                                                   consume=data.consume))

    @router.get("/audit/checkpoint", dependencies=_SECURED)
    async def audit_checkpoint(request: Request) -> dict[str, Any]:
        """A signed statement of the ledger's current size, Merkle root and chain tip."""
        await guard(request, SCOPE_AUDIT_READ)
        return await answer(service.checkpoint)

    @router.post("/audit/checkpoint/verify", dependencies=_SECURED,
                 openapi_extra=_documented(CheckpointVerifyBody))
    async def audit_checkpoint_verify(request: Request) -> dict[str, Any]:
        """Is the live ledger an append-only extension of this earlier checkpoint?"""
        await guard(request, SCOPE_AUDIT_READ)
        data = await body(request, CheckpointVerifyBody)
        return await answer(lambda: service.verify_checkpoint(data.checkpoint))

    @router.get("/audit/consistency", dependencies=_SECURED, openapi_extra=_query(
        ("from_size", {"type": "integer", "minimum": 0}, True)))
    async def audit_consistency(request: Request) -> dict[str, Any]:
        """RFC 9162 consistency proof from an earlier size to a fresh signed checkpoint."""
        await guard(request, SCOPE_AUDIT_READ)
        from_size = _non_negative(request.query_params.get("from_size"))
        if from_size is None:
            raise HTTPException(status_code=422, detail="from_size must be a non-negative integer.")
        return await answer(lambda: service.consistency(from_size))

    @router.get("/audit/receipts/{index}", dependencies=_SECURED)
    async def audit_receipt(index: str, request: Request) -> dict[str, Any]:
        """A self-verifying receipt for one of the caller's tenant's audit entries."""
        principal = await guard(request, SCOPE_AUDIT_READ)
        position = _non_negative(index)
        if position is None:
            raise HTTPException(status_code=404, detail={
                "code": "receipt_not_found", "message": "No audit entry with that index for this tenant."})
        return await answer(lambda: service.receipt(principal, position))

    @router.get("/.well-known/jwks.json")
    def jwks() -> dict[str, Any]:
        """Public verification keys for grants and checkpoints (no private material)."""
        try:
            return control_plane.keyring().jwks()
        except SigningUnavailable:
            raise HTTPException(status_code=503, detail="Signing keys are misconfigured.") from None

    return router
