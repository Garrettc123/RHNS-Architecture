from __future__ import annotations

import os
import re

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status

from security.auth import require_scope
from security.credentials import (
    SCOPE_APPROVAL_DECIDE,
    SCOPE_AUDIT_READ,
    SCOPE_PLAN_VERIFY,
    Principal,
)

from .compute_governance import ComputeGovernor, ComputePolicy, build_compute_governance_router
from .gate import GatePolicy, evaluate_proposal
from .ledger import GovernanceLedger
from .normalizer import normalize_proposal
from .schemas import ApprovalRequest, GovernanceReceipt, IngressProposalRequest

FORBIDDEN_PORT = 8000
DEFAULT_SUPERNOVA_PORT = 8090
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def adapter_tenant_id() -> str:
    """The one tenant this adapter's single-tenant ledger serves (RHNS_ADAPTER_TENANT_ID)."""
    tenant = os.getenv("RHNS_ADAPTER_TENANT_ID", "").strip() or "default"
    if not _TENANT.fullmatch(tenant):
        raise HTTPException(status_code=503, detail="RHNS_ADAPTER_TENANT_ID is invalid.")
    return tenant


def _principal(scope: str):
    """Authenticate with the shared credential registry; one ledger serves one tenant."""

    def dependency(request: Request) -> Principal:
        principal = require_scope(request, scope)
        if principal.tenant_id != adapter_tenant_id():
            raise HTTPException(status_code=403,
                                detail="Credential belongs to a different tenant than this ledger.")
        return principal

    return dependency


def build_governance_router(
    ledger: GovernanceLedger,
    policy: GatePolicy,
) -> APIRouter:
    router = APIRouter(prefix="/v1/governance", tags=["rhns-governance"])

    @router.post(
        "/evaluate",
        response_model=GovernanceReceipt,
        status_code=status.HTTP_200_OK,
    )
    def evaluate_endpoint(
        req: IngressProposalRequest,
        principal: Principal = Depends(_principal(SCOPE_PLAN_VERIFY)),
    ) -> GovernanceReceipt:
        try:
            canonical = normalize_proposal(req)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Normalization failed: {exc}",
            ) from exc

        decision, violations = evaluate_proposal(canonical, policy)
        try:
            return ledger.append(canonical, decision, violations, submitted_by=principal.key_id)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Ledger commit failed: {exc}",
            ) from exc

    @router.post(
        "/approve/{proposal_id}",
        response_model=GovernanceReceipt,
        status_code=status.HTTP_200_OK,
    )
    def approve_endpoint(
        proposal_id: str,
        approval: ApprovalRequest,
        principal: Principal = Depends(_principal(SCOPE_APPROVAL_DECIDE)),
    ) -> GovernanceReceipt:
        # The reviewer is the authenticated credential, never a self-asserted name.
        if approval.reviewer_id != principal.key_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="reviewer_id must equal the authenticated credential's key_id.",
            )
        try:
            return ledger.record_approval_override(
                proposal_id=proposal_id,
                reviewer_id=approval.reviewer_id,
                verdict=approval.verdict.value,
                justification=approval.justification,
                signature_hex=approval.signature_hex,
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Approval ledger write failed: {exc}",
            ) from exc

    @router.get("/ledger/verify")
    def verify_endpoint(
        principal: Principal = Depends(_principal(SCOPE_AUDIT_READ)),
    ) -> dict[str, object]:
        result = ledger.verify_chain()
        if not result["valid"]:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=result,
            )
        return result

    return router


def mount_into_supernova_os(
    supernova_app: FastAPI,
    *,
    db_path: str | None = None,
    policy: GatePolicy | None = None,
    compute_policy: ComputePolicy | None = None,
) -> FastAPI:
    resolved_db = db_path or os.getenv("RHNS_LEDGER_DB", "rhns_governance_ledger.db")
    ledger = GovernanceLedger(resolved_db)
    active_policy = policy or GatePolicy()
    supernova_app.include_router(build_governance_router(ledger, active_policy))
    active_compute_policy = compute_policy if compute_policy is not None else ComputePolicy.from_environment()
    supernova_app.include_router(build_compute_governance_router(ComputeGovernor(resolved_db, active_compute_policy)))
    return supernova_app


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("SUPERNOVA_PORT", str(DEFAULT_SUPERNOVA_PORT)))
    if port == FORBIDDEN_PORT:
        raise RuntimeError("Port 8000 is prohibited in Garcar Sovereign One.")

    # Replace with `from garcar_supernova_os.main import app as supernova_app` in production
    supernova_app = FastAPI(title="Garcar Sovereign One (garcar-supernova-os)")
    mount_into_supernova_os(supernova_app)
    uvicorn.run(supernova_app, host="0.0.0.0", port=port, reload=False)
