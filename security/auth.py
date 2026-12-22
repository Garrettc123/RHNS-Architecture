"""Bearer authentication that fails closed and resolves every caller to a tenant.

There is no opt-out: every protected endpoint requires a credential from the
key registry (``RHNS_API_CREDENTIALS`` / ``RHNS_API_CREDENTIALS_FILE``) or the
legacy ``RHNS_API_TOKEN``. See :mod:`security.credentials`.

Status codes:

* 503 when no credential source is configured, or the registry is malformed;
* 401 for a missing, wrong, disabled or expired credential;
* 403 for a valid credential that lacks the endpoint's scope.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.security import HTTPBearer

from .credentials import (
    MIN_API_TOKEN_BYTES,
    CredentialConfigError,
    Principal,
    authenticate_token,
    credentials_configured,
)

__all__ = [
    "MIN_API_TOKEN_BYTES",
    "authenticate_request",
    "bearer_scheme",
    "bearer_token_is_valid",
    "require_bearer_token",
    "require_scope",
]

logger = logging.getLogger("rhns.security")

# Declares the bearer scheme in OpenAPI. auto_error=False: enforcement is done
# by require_scope so the 503/401/403 semantics stay explicit.
bearer_scheme = HTTPBearer(auto_error=False, description="RHNS API credential")


def _supplied_token(request: Request) -> Optional[str]:
    """Token from ``Authorization: <scheme> <token>``; the scheme is case-insensitive (RFC 7235)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


def authenticate_request(request: Request) -> Optional[Principal]:
    """The caller's principal, or None. Raises CredentialConfigError on bad configuration."""
    return authenticate_token(_supplied_token(request))


def bearer_token_is_valid(request: Request) -> bool:
    """True only when the request carries a usable credential (constant-time comparison)."""
    try:
        return authenticate_request(request) is not None
    except CredentialConfigError:
        return False


def require_bearer_token(request: Request) -> Principal:
    """Require any valid credential; return its principal (503/401 semantics)."""
    try:
        if not credentials_configured():
            raise HTTPException(
                status_code=503,
                detail=(
                    "Endpoint is disabled: configure RHNS_API_CREDENTIALS, "
                    "RHNS_API_CREDENTIALS_FILE, or an RHNS_API_TOKEN of at least "
                    "32 UTF-8 bytes."
                ),
            )
        principal = authenticate_request(request)
    except CredentialConfigError as exc:
        # The reason names key ids, so it goes to the server log, not the caller.
        logger.error("RHNS credential configuration rejected: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Endpoint is disabled: the API credential configuration is invalid.",
        ) from None
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def require_scope(request: Request, scope: str) -> Principal:
    """Require a valid credential holding ``scope``; return its principal."""
    principal = require_bearer_token(request)
    if not principal.has_scope(scope):
        raise HTTPException(
            status_code=403,
            detail=f"Credential '{principal.key_id}' lacks the '{scope}' scope.",
        )
    return principal
