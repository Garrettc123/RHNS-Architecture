"""Bearer-token authentication that fails closed when no token is configured.

There is no opt-out: every protected endpoint requires ``RHNS_API_TOKEN``.
For local development, generate a throwaway token instead of disabling auth.
"""
from __future__ import annotations

import hmac
import os
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.security import HTTPBearer

MIN_API_TOKEN_BYTES = 32

# Declares the bearer scheme in OpenAPI. auto_error=False: enforcement is done
# by require_bearer_token so the 503/401 semantics stay explicit.
bearer_scheme = HTTPBearer(auto_error=False, description="RHNS_API_TOKEN")


def _configured_token() -> Optional[str]:
    expected = os.getenv("RHNS_API_TOKEN", "")
    return expected if len(expected.encode("utf-8")) >= MIN_API_TOKEN_BYTES else None


def _supplied_token(request: Request) -> Optional[str]:
    """Token from ``Authorization: <scheme> <token>``; the scheme is case-insensitive (RFC 7235)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


def bearer_token_is_valid(request: Request) -> bool:
    """True only when the request carries the configured token (constant time)."""
    expected = _configured_token()
    supplied = _supplied_token(request)
    if expected is None or supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def require_bearer_token(request: Request) -> None:
    """Require ``Authorization: Bearer $RHNS_API_TOKEN``.

    Without a configured token of at least 32 UTF-8 bytes the endpoint is
    disabled (503). A missing or wrong token is rejected (401).
    """
    if _configured_token() is None:
        raise HTTPException(
            status_code=503,
            detail="Endpoint is disabled: RHNS_API_TOKEN must contain at least 32 UTF-8 bytes.",
        )
    if not bearer_token_is_valid(request):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
