"""Bearer-token authentication bound to tenants, failing closed when unconfigured.

Tokens are configured per tenant, so the tenant a request acts for comes from
the credential and not from anything the caller writes in the body:

* ``RHNS_API_TOKENS``: a JSON object ``{"<tenant_id>": "<token>", ...}``.
* ``RHNS_API_TOKENS_FILE``: path to a file holding the same JSON object
  (preferred: keeps tokens out of the process environment).
* ``RHNS_API_TOKEN``: a single legacy token, bound to the tenant ``default``.

There is no opt-out: without at least one valid token every protected
endpoint answers 503. For local development, generate a throwaway token.

Each token must be at least 32 UTF-8 bytes and unique across tenants. An
invalid configuration (bad JSON, short token, duplicate token, malformed
tenant id) is rejected as a whole: the endpoints stay disabled rather than
running with a partial credential set.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from fastapi import HTTPException, Request
from fastapi.security import HTTPBearer

MIN_API_TOKEN_BYTES = 32
LEGACY_TENANT_ID = "default"

# Same rule as memory.store.TENANT_ID_PATTERN, kept local so the security
# package does not import the memory package.
_TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

# Declares the bearer scheme in OpenAPI. auto_error=False: enforcement is done
# by require_principal so the 503/401 semantics stay explicit.
bearer_scheme = HTTPBearer(auto_error=False, description="Per-tenant RHNS API token")

Registry = Tuple[Tuple[bytes, str], ...]


class TokenConfigError(ValueError):
    """The configured token set is invalid; protected endpoints stay disabled."""


@dataclass(frozen=True)
class Principal:
    """The authenticated caller: the tenant its token is bound to."""

    tenant_id: str
    token_fingerprint: str  # first 16 hex chars of SHA-256(token); never the token


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def _raw_token_map() -> Dict[str, str]:
    """Read the configured tenant->token map. Raises TokenConfigError if invalid."""
    path = os.getenv("RHNS_API_TOKENS_FILE", "").strip()
    raw = os.getenv("RHNS_API_TOKENS", "").strip()
    if path and raw:
        raise TokenConfigError("set only one of RHNS_API_TOKENS and RHNS_API_TOKENS_FILE")
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read().strip()
        except OSError as exc:
            raise TokenConfigError(f"cannot read RHNS_API_TOKENS_FILE: {exc.strerror}") from None
        if not raw:
            raise TokenConfigError("RHNS_API_TOKENS_FILE is empty")
    tokens: Dict[str, str] = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise TokenConfigError("API token map is not valid JSON") from None
        if not isinstance(parsed, dict) or not parsed:
            raise TokenConfigError("API token map must be a non-empty JSON object")
        for tenant_id, token in parsed.items():
            if not _TENANT_ID_PATTERN.match(tenant_id):
                raise TokenConfigError("API token map has a malformed tenant id")
            if not isinstance(token, str):
                raise TokenConfigError(f"token for tenant {tenant_id!r} must be a string")
            tokens[tenant_id] = token
    legacy = os.getenv("RHNS_API_TOKEN", "")
    if legacy:
        if LEGACY_TENANT_ID in tokens:
            raise TokenConfigError(
                f"RHNS_API_TOKEN conflicts with tenant {LEGACY_TENANT_ID!r} in the token map"
            )
        tokens[LEGACY_TENANT_ID] = legacy
    return tokens


def load_token_registry() -> Registry:
    """Validated ``(sha256(token), tenant_id)`` pairs. Raises TokenConfigError."""
    entries = []
    seen = set()
    for tenant_id, token in _raw_token_map().items():
        if len(token.encode("utf-8")) < MIN_API_TOKEN_BYTES:
            raise TokenConfigError(
                f"token for tenant {tenant_id!r} must contain at least "
                f"{MIN_API_TOKEN_BYTES} UTF-8 bytes"
            )
        digest = _digest(token)
        if digest in seen:
            raise TokenConfigError("the same token is configured for more than one tenant")
        seen.add(digest)
        entries.append((digest, tenant_id))
    return tuple(entries)


def configured_tenant_count() -> int:
    """Number of tenants with a valid token; 0 when the configuration is invalid."""
    try:
        return len(load_token_registry())
    except TokenConfigError:
        return 0


def _supplied_token(request: Request) -> Optional[str]:
    """Token from ``Authorization: <scheme> <token>``; the scheme is case-insensitive (RFC 7235)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


def _match(registry: Registry, supplied: Optional[str]) -> Optional[Principal]:
    if supplied is None:
        return None
    supplied_digest = _digest(supplied)
    matched: Optional[str] = None
    # Compare against every entry without early exit, so timing does not
    # reveal which entry matched.
    for digest, tenant_id in registry:
        if hmac.compare_digest(supplied_digest, digest):
            matched = tenant_id
    if matched is None:
        return None
    return Principal(tenant_id=matched, token_fingerprint=supplied_digest.hex()[:16])


def authenticate(request: Request) -> Optional[Principal]:
    """The principal for a valid bearer token, else None (also None if unconfigured)."""
    try:
        registry = load_token_registry()
    except TokenConfigError:
        return None
    return _match(registry, _supplied_token(request))


def require_principal(request: Request) -> Principal:
    """Authenticate the request or raise 503 (unconfigured/invalid config) or 401."""
    try:
        registry = load_token_registry()
    except TokenConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Endpoint is disabled: invalid API token configuration ({exc}).",
        ) from None
    if not registry:
        raise HTTPException(
            status_code=503,
            detail=(
                "Endpoint is disabled: configure RHNS_API_TOKENS, RHNS_API_TOKENS_FILE "
                f"or RHNS_API_TOKEN (each token at least {MIN_API_TOKEN_BYTES} UTF-8 bytes)."
            ),
        )
    principal = _match(registry, _supplied_token(request))
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def bearer_token_is_valid(request: Request) -> bool:
    """True only when the request carries a configured token (constant time)."""
    return authenticate(request) is not None


def require_bearer_token(request: Request) -> Principal:
    """Backward-compatible alias of :func:`require_principal`."""
    return require_principal(request)
