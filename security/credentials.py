"""Tenant-bound API credentials.

Every authenticated request resolves to a :class:`Principal`: a key id, the
tenant that key belongs to, and the explicit scopes it holds. The tenant always
comes from the credential, never from the request body.

Two credential sources, both optional, both fail closed:

* A key registry in ``RHNS_API_CREDENTIALS`` (inline JSON) or
  ``RHNS_API_CREDENTIALS_FILE`` (path to the same JSON)::

      {"version": 1,
       "keys": [{"key_id": "ops-1", "tenant_id": "garcar",
                 "token_sha256": "<64 hex>", "scopes": ["approval:decide"],
                 "not_after": "2027-06-30T00:00:00Z"}]}

  Only the SHA-256 digest of each token is stored. Tokens are random secrets of
  at least 32 bytes, so a fast digest is sufficient (they are not passwords).
* The legacy shared ``RHNS_API_TOKEN``. It maps to the tenant in
  ``RHNS_LEGACY_TENANT_ID`` (default ``default``) with :data:`LEGACY_SCOPES`
  only, so it can never decide approvals or redeem execution grants.

A registry that is set but malformed disables every protected endpoint (503)
instead of being ignored, so a typo cannot silently fall back to the legacy
token. A token that matches a disabled or expired registry key is rejected
even if it also equals the legacy token.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

MIN_API_TOKEN_BYTES = 32

SCOPE_PLAN_VERIFY = "plan:verify"
SCOPE_DIAGNOSTIC_RUN = "diagnostic:run"
SCOPE_APPROVAL_REQUEST = "approval:request"
SCOPE_APPROVAL_DECIDE = "approval:decide"
SCOPE_GRANT_REDEEM = "grant:redeem"
SCOPE_AUDIT_READ = "audit:read"

KNOWN_SCOPES = frozenset({
    SCOPE_PLAN_VERIFY,
    SCOPE_DIAGNOSTIC_RUN,
    SCOPE_APPROVAL_REQUEST,
    SCOPE_APPROVAL_DECIDE,
    SCOPE_GRANT_REDEEM,
    SCOPE_AUDIT_READ,
})

# The shared legacy token keeps what it could do before (verify plans, run
# diagnostics) plus low-risk reads and requests. Deciding approvals and
# redeeming grants always need a registry key.
LEGACY_SCOPES = frozenset({
    SCOPE_PLAN_VERIFY,
    SCOPE_DIAGNOSTIC_RUN,
    SCOPE_APPROVAL_REQUEST,
    SCOPE_AUDIT_READ,
})

# Same alphabet as memory.store.TENANT_ID_PATTERN (a test keeps them equal);
# defined here so the security package has no dependency on memory/.
TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
LEGACY_KEY_ID = "legacy"
MAX_REGISTRY_BYTES = 256 * 1024
MAX_KEYS = 1000

_ENTRY_FIELDS = frozenset({
    "key_id", "tenant_id", "token_sha256", "scopes",
    "not_after", "disabled", "description",
})


class CredentialConfigError(ValueError):
    """The configured credentials are unusable; protected endpoints must close."""


@dataclass(frozen=True)
class Principal:
    key_id: str
    tenant_id: str
    scopes: frozenset
    source: str  # "registry" or "legacy"

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def describe(self) -> dict[str, Any]:
        return {"key_id": self.key_id, "tenant_id": self.tenant_id, "source": self.source}


@dataclass(frozen=True)
class _Key:
    key_id: str
    tenant_id: str
    digest: bytes
    scopes: frozenset
    not_after: Optional[float]
    disabled: bool


def token_digest(token: str) -> str:
    """Hex SHA-256 of a token as stored in the registry."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_tenant_id(tenant_id: Any) -> str:
    if not isinstance(tenant_id, str) or not TENANT_ID_PATTERN.fullmatch(tenant_id):
        raise CredentialConfigError(
            "tenant_id must be 1-128 characters of letters, digits, '_', '.', ':' or '-'"
        )
    return tenant_id


def _parse_timestamp(value: Any, key_id: str) -> float:
    if not isinstance(value, str):
        raise CredentialConfigError(f"key {key_id}: not_after must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CredentialConfigError(f"key {key_id}: not_after is not ISO 8601") from exc
    if parsed.tzinfo is None:
        raise CredentialConfigError(f"key {key_id}: not_after must include a timezone")
    return parsed.timestamp()


class CredentialRegistry:
    """Validated, immutable set of registry keys."""

    def __init__(self, keys: list[_Key]):
        self._keys = tuple(keys)

    @classmethod
    def from_json(cls, text: str) -> "CredentialRegistry":
        if len(text.encode("utf-8")) > MAX_REGISTRY_BYTES:
            raise CredentialConfigError("credential registry exceeds 256 KiB")
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise CredentialConfigError("credential registry is not valid JSON") from exc
        if not isinstance(document, dict) or set(document) != {"version", "keys"}:
            raise CredentialConfigError(
                'credential registry must be {"version": 1, "keys": [...]}'
            )
        if document["version"] != 1 or type(document["version"]) is not int:
            raise CredentialConfigError("credential registry version must be 1")
        entries = document["keys"]
        if not isinstance(entries, list) or len(entries) > MAX_KEYS:
            raise CredentialConfigError(f"keys must be a list of at most {MAX_KEYS} entries")

        keys: list[_Key] = []
        seen_ids: set[str] = set()
        seen_digests: set[str] = set()
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise CredentialConfigError(f"key at index {position} must be an object")
            unknown = set(entry) - _ENTRY_FIELDS
            if unknown:
                raise CredentialConfigError(
                    f"key at index {position} has unsupported fields: "
                    + ", ".join(sorted(map(str, unknown)))
                )
            key_id = entry.get("key_id")
            if not isinstance(key_id, str) or not KEY_ID_PATTERN.fullmatch(key_id):
                raise CredentialConfigError(f"key at index {position} has an invalid key_id")
            if key_id == LEGACY_KEY_ID:
                raise CredentialConfigError(f"key_id '{LEGACY_KEY_ID}' is reserved for RHNS_API_TOKEN")
            if key_id in seen_ids:
                raise CredentialConfigError(f"duplicate key_id: {key_id}")
            seen_ids.add(key_id)
            tenant_id = validate_tenant_id(entry.get("tenant_id"))
            digest = entry.get("token_sha256")
            if not isinstance(digest, str) or not DIGEST_PATTERN.fullmatch(digest):
                raise CredentialConfigError(
                    f"key {key_id}: token_sha256 must be 64 lowercase hex characters"
                )
            if digest in seen_digests:
                raise CredentialConfigError(f"key {key_id}: token is shared with another key")
            seen_digests.add(digest)
            scopes = entry.get("scopes")
            if (not isinstance(scopes, list) or not scopes
                    or not all(isinstance(item, str) for item in scopes)):
                raise CredentialConfigError(f"key {key_id}: scopes must be a non-empty list")
            unknown_scopes = set(scopes) - KNOWN_SCOPES
            if unknown_scopes:
                raise CredentialConfigError(
                    f"key {key_id}: unknown scopes: " + ", ".join(sorted(unknown_scopes))
                )
            disabled = entry.get("disabled", False)
            if type(disabled) is not bool:
                raise CredentialConfigError(f"key {key_id}: disabled must be a boolean")
            description = entry.get("description")
            if description is not None and (
                not isinstance(description, str) or len(description) > 200
            ):
                raise CredentialConfigError(f"key {key_id}: description must be at most 200 characters")
            not_after = (
                _parse_timestamp(entry["not_after"], key_id) if "not_after" in entry else None
            )
            keys.append(_Key(key_id, tenant_id, bytes.fromhex(digest),
                             frozenset(scopes), not_after, disabled))
        return cls(keys)

    def __len__(self) -> int:
        return len(self._keys)

    @property
    def tenants(self) -> frozenset:
        return frozenset(key.tenant_id for key in self._keys)

    def match(self, token: str, now: float) -> tuple[bool, Optional[Principal]]:
        """Return (digest matched a key, principal if that key is usable).

        Every key is compared in constant time; the loop does not stop early.
        """
        supplied = hashlib.sha256(token.encode("utf-8")).digest()
        found: Optional[_Key] = None
        for key in self._keys:
            if hmac.compare_digest(supplied, key.digest):
                found = key
        if found is None:
            return False, None
        if found.disabled or (found.not_after is not None and now >= found.not_after):
            return True, None
        return True, Principal(found.key_id, found.tenant_id, found.scopes, "registry")


_cache_lock = threading.Lock()
_cache: Optional[tuple[Any, Optional[CredentialRegistry]]] = None


def _source_key() -> tuple[Any, ...]:
    """Identify the configured registry source cheaply. Raises on bad configuration."""
    inline = os.getenv("RHNS_API_CREDENTIALS", "").strip()
    path = os.getenv("RHNS_API_CREDENTIALS_FILE", "").strip()
    if inline and path:
        raise CredentialConfigError(
            "set RHNS_API_CREDENTIALS or RHNS_API_CREDENTIALS_FILE, not both"
        )
    if inline:
        return ("inline", inline)
    if path:
        file_path = Path(path).expanduser()
        try:
            stat = file_path.stat()
        except OSError as exc:
            raise CredentialConfigError("credential registry file is unreadable") from exc
        if stat.st_size > MAX_REGISTRY_BYTES:
            raise CredentialConfigError("credential registry exceeds 256 KiB")
        return ("file", str(file_path), stat.st_mtime_ns, stat.st_size)
    return ("none",)


def _load_text(key: tuple[Any, ...]) -> Optional[str]:
    if key[0] == "inline":
        return key[1]
    if key[0] == "file":
        try:
            return Path(key[1]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CredentialConfigError("credential registry file is unreadable") from exc
    return None


def load_registry() -> Optional[CredentialRegistry]:
    """The configured registry, None when no registry is configured.

    Parsed once per source: inline JSON is keyed by its value, a file by its
    path, mtime and size, so an edited file is picked up without a restart.
    """
    global _cache
    key = _source_key()
    with _cache_lock:
        if _cache is not None and _cache[0] == key:
            return _cache[1]
    text = _load_text(key)
    registry = CredentialRegistry.from_json(text) if text is not None else None
    with _cache_lock:
        _cache = (key, registry)
    return registry


def legacy_token() -> Optional[str]:
    token = os.getenv("RHNS_API_TOKEN", "")
    return token if len(token.encode("utf-8")) >= MIN_API_TOKEN_BYTES else None


def legacy_tenant_id() -> str:
    return validate_tenant_id(os.getenv("RHNS_LEGACY_TENANT_ID", "").strip() or "default")


def credentials_configured() -> bool:
    """True when at least one usable credential source exists. May raise on bad config."""
    registry = load_registry()
    return bool(registry) or legacy_token() is not None


def authenticate_token(token: Optional[str], now: Optional[float] = None) -> Optional[Principal]:
    """Resolve a presented token to a principal. Raises CredentialConfigError."""
    registry = load_registry()
    legacy = legacy_token()
    if token is None or len(token.encode("utf-8")) < MIN_API_TOKEN_BYTES:
        return None
    current = time.time() if now is None else now
    if registry is not None:
        matched, principal = registry.match(token, current)
        if matched:
            return principal
    if legacy is not None and hmac.compare_digest(token.encode("utf-8"), legacy.encode("utf-8")):
        return Principal(LEGACY_KEY_ID, legacy_tenant_id(), LEGACY_SCOPES, "legacy")
    return None


def summary() -> dict[str, Any]:
    """Non-secret description of the credential configuration (for /capabilities)."""
    try:
        registry = load_registry()
        legacy = legacy_token() is not None
        if legacy:
            legacy_tenant_id()  # validate; the name itself is not published
    except CredentialConfigError:
        # Details (key ids) are logged by security.auth, never published here.
        return {"state": "misconfigured"}
    keys = len(registry) if registry is not None else 0
    if keys and legacy:
        state = "registry_and_legacy"
    elif keys:
        state = "registry"
    elif legacy:
        state = "legacy_only"
    else:
        state = "not_configured"
    return {
        "state": state,
        "registry_keys": keys,
        "registry_tenants": len(registry.tenants) if registry is not None else 0,
        "legacy_token": legacy,
        "legacy_scopes": sorted(LEGACY_SCOPES) if legacy else [],
    }
