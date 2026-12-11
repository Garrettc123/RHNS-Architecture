"""HTTP routes for approvals, execution grants and signed audit evidence.

Every protected route rate-limits first (so failed authentication is bounded),
then authenticates and checks scope, and only then reads the body. Bodies are
capped at 64 KiB and validated strictly (exact JSON types, no unknown fields).
Validation errors never echo submitted values.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Security
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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


_SECURED = [Security(bearer_scheme)]


def build_control_plane_router(control_plane: ControlPlane) -> APIRouter:
    service = ApprovalService(control_plane)
    router = APIRouter(tags=["rhns-control-plane"])

    def guard(request: Request, *scopes: str) -> Principal:
        enforce_rate_limit(control_plane.rate_limiter(), request,
                           authenticated=bearer_token_is_valid(request))
        principal = require_bearer_token(request)
        if not any(principal.has_scope(scope) for scope in scopes):
            raise HTTPException(
                status_code=403,
                detail=f"Credential '{principal.key_id}' lacks the {' or '.join(scopes)} scope.",
            )
        return principal

    async def body(request: Request, model: type[BaseModel]) -> Any:
        raw = await read_bounded_json(request)
        try:
            return model.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=[
                {"loc": list(item["loc"]), "msg": item["msg"], "type": item["type"]}
                for item in exc.errors(include_url=False, include_input=False)
            ]) from None

    def answer(call):
        try:
            return call()
        except GovernanceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail()) from None

    @router.post("/approvals", status_code=201, dependencies=_SECURED,
                 openapi_extra=_documented(ApprovalRequestBody))
    async def create_approval(request: Request) -> dict[str, Any]:
        """Ask a human to authorize a plan that policy alone may not approve."""
        principal = guard(request, SCOPE_APPROVAL_REQUEST)
        data = await body(request, ApprovalRequestBody)
        return answer(lambda: service.request(principal, plan=data.plan,
                                              ttl_seconds=data.ttl_seconds, note=data.note))

    @router.get("/approvals", dependencies=_SECURED)
    def list_approvals(request: Request,
                       status: Optional[Literal["pending", "approved", "rejected", "expired"]] = None,
                       limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        principal = guard(request, SCOPE_APPROVAL_REQUEST, SCOPE_APPROVAL_DECIDE)
        return answer(lambda: service.list(principal, status=status, limit=limit))

    @router.get("/approvals/{request_id}", dependencies=_SECURED)
    def get_approval(request_id: str, request: Request) -> dict[str, Any]:
        principal = guard(request, SCOPE_APPROVAL_REQUEST, SCOPE_APPROVAL_DECIDE)
        return answer(lambda: service.get(principal, request_id))

    @router.post("/approvals/{request_id}/decision", dependencies=_SECURED,
                 openapi_extra=_documented(DecisionBody))
    async def decide_approval(request_id: str, request: Request) -> dict[str, Any]:
        """Approve or reject. Approving returns a signed, single-use, short-lived grant."""
        principal = guard(request, SCOPE_APPROVAL_DECIDE)
        data = await body(request, DecisionBody)
        return answer(lambda: service.decide(
            principal, request_id, decision=data.decision, digest=data.plan_digest,
            reason=data.reason, grant_ttl_seconds=data.grant_ttl_seconds))

    @router.post("/approvals/{request_id}/revoke", dependencies=_SECURED,
                 openapi_extra=_documented(RevokeBody))
    async def revoke_grant(request_id: str, request: Request) -> dict[str, Any]:
        principal = guard(request, SCOPE_APPROVAL_DECIDE)
        data = await body(request, RevokeBody)
        return answer(lambda: service.revoke(principal, request_id, reason=data.reason))

    @router.post("/grants/redeem", dependencies=_SECURED, openapi_extra=_documented(RedeemBody))
    async def redeem_grant(request: Request) -> dict[str, Any]:
        """Verify a grant against the exact plan; with consume=true, use it up (once)."""
        principal = guard(request, SCOPE_GRANT_REDEEM)
        data = await body(request, RedeemBody)
        return answer(lambda: service.redeem(principal, token=data.grant, plan=data.plan,
                                             consume=data.consume))

    @router.get("/audit/checkpoint", dependencies=_SECURED)
    def audit_checkpoint(request: Request) -> dict[str, Any]:
        """A signed statement of the ledger's current size, Merkle root and chain tip."""
        guard(request, SCOPE_AUDIT_READ)
        return answer(service.checkpoint)

    @router.post("/audit/checkpoint/verify", dependencies=_SECURED,
                 openapi_extra=_documented(CheckpointVerifyBody))
    async def audit_checkpoint_verify(request: Request) -> dict[str, Any]:
        """Is the live ledger an append-only extension of this earlier checkpoint?"""
        guard(request, SCOPE_AUDIT_READ)
        data = await body(request, CheckpointVerifyBody)
        return answer(lambda: service.verify_checkpoint(data.checkpoint))

    @router.get("/audit/consistency", dependencies=_SECURED)
    def audit_consistency(request: Request,
                          from_size: int = Query(ge=0, le=10**9)) -> dict[str, Any]:
        """RFC 9162 consistency proof from an earlier size to a fresh signed checkpoint."""
        guard(request, SCOPE_AUDIT_READ)
        return answer(lambda: service.consistency(from_size))

    @router.get("/audit/receipts/{index}", dependencies=_SECURED)
    def audit_receipt(index: int, request: Request) -> dict[str, Any]:
        """A self-verifying receipt for one of the caller's tenant's audit entries."""
        principal = guard(request, SCOPE_AUDIT_READ)
        return answer(lambda: service.receipt(principal, index))

    @router.get("/.well-known/jwks.json")
    def jwks() -> dict[str, Any]:
        """Public verification keys for grants and checkpoints (no private material)."""
        try:
            return control_plane.keyring().jwks()
        except SigningUnavailable:
            raise HTTPException(status_code=503, detail="Signing keys are misconfigured.") from None

    return router
