"""Request authentication and rate limiting shared by the RHNS HTTP apps."""

from security.auth import (
    LEGACY_TENANT_ID,
    MIN_API_TOKEN_BYTES,
    Principal,
    TokenConfigError,
    authenticate,
    bearer_scheme,
    bearer_token_is_valid,
    configured_tenant_count,
    load_token_registry,
    require_bearer_token,
    require_principal,
)
from security.body_limit import BodySizeLimitMiddleware
from security.rate_limit import (
    RateLimiter,
    SQLiteRateLimiter,
    client_key,
    enforce_rate_limit,
    rate_limiter_from_env,
)

__all__ = [
    "BodySizeLimitMiddleware",
    "LEGACY_TENANT_ID",
    "MIN_API_TOKEN_BYTES",
    "Principal",
    "RateLimiter",
    "SQLiteRateLimiter",
    "TokenConfigError",
    "authenticate",
    "bearer_scheme",
    "bearer_token_is_valid",
    "client_key",
    "configured_tenant_count",
    "enforce_rate_limit",
    "load_token_registry",
    "rate_limiter_from_env",
    "require_bearer_token",
    "require_principal",
]
