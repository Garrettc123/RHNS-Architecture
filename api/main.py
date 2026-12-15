"""Public RHNS API: bounded and explicit about unverified reasoning results."""

import logging
import os
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, StringConstraints

from search.lats_controller import LATSController
from security import (
    BodySizeLimitMiddleware,
    Principal,
    authenticate,
    bearer_scheme,
    configured_tenant_count,
    enforce_rate_limit,
    rate_limiter_from_env,
    require_principal,
)

logger = logging.getLogger(__name__)

app = FastAPI(
    title="RHNS Symbolic Diagnostic API",
    description=(
        "Local, read-only symbolic extraction, fail-closed consistency gate and "
        "bounded LATS ranking. Not an autonomous executor."
    ),
    version="2.2.0",
)

allowed_origins = [
    origin.strip()
    for origin in os.environ.get("RHNS_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
# Cap bodies before FastAPI parses them, so unauthenticated or rate-limited
# callers cannot make the server buffer or decode arbitrarily large payloads.
MAX_REQUEST_BYTES = 64 * 1024
app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BYTES)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

_controller = LATSController()
rate_limiter = rate_limiter_from_env()


def _guard(request: Request, cost: int = 1) -> Principal:
    """Rate-limit first (so failed auth attempts are also bounded), then authenticate.

    Returns the authenticated principal; its tenant comes from the token.
    """
    enforce_rate_limit(rate_limiter, request, cost, principal=authenticate(request))
    return require_principal(request)


# Documents the bearer requirement in OpenAPI; enforcement is _guard().
_bearer_doc = [Security(bearer_scheme)]

MAX_GOAL_CHARS = 2000
Goal = Annotated[str, StringConstraints(min_length=1, max_length=MAX_GOAL_CHARS)]


class RunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000)
    schema: Literal["general_reasoning"] = "general_reasoning"


class Rejection(BaseModel):
    state: str
    reason: str


class RunResponse(BaseModel):
    frame_id: str
    verifier_status: str
    operator_history: list[str]
    subgoal_stack: list[str]
    rejected: list[Rejection]
    reward: float
    depth_reached: int
    tree_size: int
    execution_mode: Literal["analysis_only"]
    best_state: str
    tenant_id: str | None = None


@app.get("/")
def root():
    return {
        "system": "RHNS",
        "version": app.version,
        "mode": "analysis_only",
        "capabilities": [
            "predicate_extraction",
            "symbolic_consistency_gate",
            "bounded_lats_ranking",
        ],
        "external_execution": False,
        "authentication": "per_tenant_bearer_token",
        "configured_tenants": configured_tenant_count(),
        "rate_limit_scope": type(rate_limiter).__name__,
        "max_request_bytes": MAX_REQUEST_BYTES,
        "rate_limit_per_minute": int(rate_limiter.capacity),
    }


@app.get("/health")
def health():
    return {"status": "healthy", "mode": "analysis_only"}


def _diagnose(goal: str, schema: str = "general_reasoning",
              tenant_id: str | None = None) -> RunResponse:
    try:
        return RunResponse(**_controller.run(goal=goal, schema=schema), tenant_id=tenant_id)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("RHNS diagnostic failed")
        raise HTTPException(status_code=500, detail="Internal diagnostic error") from error


@app.post("/run", response_model=RunResponse, dependencies=_bearer_doc)
def run_agent(body: RunRequest, request: Request):
    principal = _guard(request)
    return _diagnose(body.goal, body.schema, tenant_id=principal.tenant_id)


@app.post("/run/batch", dependencies=_bearer_doc)
def run_batch(goals: list[Goal], request: Request):
    if not 1 <= len(goals) <= 20:
        raise HTTPException(status_code=422, detail="batch must contain 1 to 20 goals")
    # Each goal is charged against the caller's rate limit.
    principal = _guard(request, cost=len(goals))
    return {
        "results": [
            _diagnose(goal, tenant_id=principal.tenant_id).model_dump() for goal in goals
        ],
        "count": len(goals),
    }


@app.post("/reason", dependencies=_bearer_doc)
def reason(request: Request, goal: str = Query(min_length=1, max_length=MAX_GOAL_CHARS),
           context: str | None = Query(default=None, max_length=MAX_GOAL_CHARS)):
    """Legacy query interface. Context is returned, not silently interpreted."""
    principal = _guard(request)
    return {
        "goal_received": goal,
        "context": context,
        "context_used": False,
        "status": "completed",
        "result": _diagnose(goal, tenant_id=principal.tenant_id).model_dump(),
    }
