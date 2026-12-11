"""Request authentication, tenant-bound credentials and rate limiting shared by the RHNS HTTP apps."""

from security.auth import (
    MIN_API_TOKEN_BYTES,
    authenticate_request,
    bearer_scheme,
    bearer_token_is_valid,
    require_bearer_token,
    require_scope,
)
from security.body_limit import BodySizeLimitMiddleware
from security.credentials import (
    KNOWN_SCOPES,
    LEGACY_SCOPES,
    SCOPE_APPROVAL_DECIDE,
    SCOPE_APPROVAL_REQUEST,
    SCOPE_AUDIT_READ,
    SCOPE_DIAGNOSTIC_RUN,
    SCOPE_GRANT_REDEEM,
    SCOPE_PLAN_VERIFY,
    CredentialConfigError,
    Principal,
)
from security.rate_limit import (
    PostgresRateLimiter,
    RateLimitBackendError,
    RateLimiter,
    SQLiteRateLimiter,
    client_key,
    enforce_rate_limit,
    rate_limiter_from_env,
)

__all__ = [
    "BodySizeLimitMiddleware",
    "CredentialConfigError",
    "KNOWN_SCOPES",
    "LEGACY_SCOPES",
    "MIN_API_TOKEN_BYTES",
    "PostgresRateLimiter",
    "Principal",
    "RateLimitBackendError",
    "RateLimiter",
    "SCOPE_APPROVAL_DECIDE",
    "SCOPE_APPROVAL_REQUEST",
    "SCOPE_AUDIT_READ",
    "SCOPE_DIAGNOSTIC_RUN",
    "SCOPE_GRANT_REDEEM",
    "SCOPE_PLAN_VERIFY",
    "SQLiteRateLimiter",
    "authenticate_request",
    "bearer_scheme",
    "bearer_token_is_valid",
    "client_key",
    "enforce_rate_limit",
    "rate_limiter_from_env",
    "require_bearer_token",
    "require_scope",
]
