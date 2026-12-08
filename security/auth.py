"""Bearer-token authentication that fails closed when no token is configured."""
from __future__ import annotations

import hmac
import os

from fastapi import HTTPException, Request

MIN_API_TOKEN_BYTES = 32


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes"}


def bearer_token_is_valid(request: Request) -> bool:
    """True only when the request carries the configured token (constant time)."""
    expected = os.getenv("RHNS_API_TOKEN", "")
    if len(expected.encode("utf-8")) < MIN_API_TOKEN_BYTES:
        return False
    supplied = request.headers.get("authorization", "")
    return hmac.compare_digest(
        supplied.encode("utf-8"), f"Bearer {expected}".encode("utf-8")
    )


def require_bearer_token(request: Request, *, allow_disable: bool = False) -> None:
    """Require ``Authorization: Bearer $RHNS_API_TOKEN``.

    Without a configured token of at least 32 UTF-8 bytes the endpoint is
    disabled (503). When ``allow_disable`` is True, a local developer may set
    ``RHNS_API_AUTH_DISABLED=true`` to skip the check; that switch is always
    ignored on Vercel so a public deployment cannot opt out.
    """
    if allow_disable and not os.getenv("VERCEL") and _truthy(
        os.getenv("RHNS_API_AUTH_DISABLED", "")
    ):
        return
    expected = os.getenv("RHNS_API_TOKEN", "")
    if len(expected.encode("utf-8")) < MIN_API_TOKEN_BYTES:
        raise HTTPException(
            status_code=503,
            detail="Endpoint is disabled: RHNS_API_TOKEN must contain at least 32 UTF-8 bytes.",
        )
    supplied = request.headers.get("authorization", "")
    if not hmac.compare_digest(
        supplied.encode("utf-8"), f"Bearer {expected}".encode("utf-8")
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
