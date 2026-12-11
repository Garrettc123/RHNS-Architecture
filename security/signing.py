"""Ed25519 signatures for approval grants and audit checkpoints.

Tokens use JWS compact serialization with ``alg: EdDSA`` (RFC 7515, RFC 8037),
so executors and auditors in any language can verify them with a standard JOSE
library and the public keys from ``GET /.well-known/jwks.json``. Verifiers hold
only public keys: they can check a grant but never mint one.

Configuration (fail closed: a set but unusable key disables signing):

* ``RHNS_SIGNING_KEY``: the active private key, as a 32-byte Ed25519 seed in
  base64url or hex, or a PKCS#8 PEM. ``RHNS_SIGNING_KEY_FILE`` reads the same
  value from a file. Set one, not both.
* ``RHNS_SIGNING_RETIRED_PUBLIC_KEYS``: comma-separated base64url (or hex)
  public keys that remain valid for verification after a rotation.

``cryptography`` is imported lazily, so the API still imports (and the
dependency-light policy-gate job still runs) where it is not installed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

ALG = "EdDSA"
TYP_APPROVAL_GRANT = "rhns-approval-grant+jws"
TYP_AUDIT_CHECKPOINT = "rhns-audit-checkpoint+jws"
MAX_TOKEN_BYTES = 8192
_B64URL = re.compile(r"^[A-Za-z0-9_-]*$")


class SigningUnavailable(RuntimeError):
    """No usable signing key (not configured, invalid, or library missing)."""


class SignatureInvalid(ValueError):
    """A token failed verification. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Strict, canonical base64url without padding (rejects malleable encodings)."""
    if not isinstance(text, str) or not _B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("invalid base64url")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64url_encode(data) != text:
        raise ValueError("non-canonical base64url")
    return data


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def key_id_for(public_raw: bytes) -> str:
    return "ed25519:" + hashlib.sha256(public_raw).hexdigest()[:16]


def _crypto():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
    except ImportError as exc:  # pragma: no cover - exercised only without the package
        raise SigningUnavailable("the 'cryptography' package is not installed") from exc
    return InvalidSignature, serialization, Ed25519PrivateKey, Ed25519PublicKey


def _decode_32(value: str, label: str) -> bytes:
    value = value.strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return bytes.fromhex(value)
    try:
        raw = b64url_decode(value.rstrip("="))
    except ValueError:
        raise SigningUnavailable(f"{label} is not base64url or hex") from None
    if len(raw) != 32:
        raise SigningUnavailable(f"{label} must decode to 32 bytes")
    return raw


def _private_seed(text: str) -> bytes:
    text = text.strip()
    if text.startswith("-----BEGIN"):
        _, serialization, Ed25519PrivateKey, _ = _crypto()
        try:
            key = serialization.load_pem_private_key(text.encode("ascii"), password=None)
        except (ValueError, TypeError):
            raise SigningUnavailable("signing key PEM could not be loaded") from None
        if not isinstance(key, Ed25519PrivateKey):
            raise SigningUnavailable("signing key PEM is not an Ed25519 key")
        return key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
    return _decode_32(text, "RHNS_SIGNING_KEY")


@dataclass(frozen=True)
class VerificationKey:
    kid: str
    public_raw: bytes
    status: str  # "active" or "retired"

    def jwk(self) -> dict[str, Any]:
        return {"kty": "OKP", "crv": "Ed25519", "alg": ALG, "use": "sig",
                "kid": self.kid, "x": b64url_encode(self.public_raw),
                "rhns_status": self.status}


def _verify_compact(token: Any, typ: str, keys: dict[str, VerificationKey]) -> dict[str, Any]:
    InvalidSignature, _, _, Ed25519PublicKey = _crypto()
    if not isinstance(token, str) or len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
        raise SignatureInvalid("malformed_token", "token must be a string of at most 8 KiB")
    parts = token.split(".")
    if len(parts) != 3:
        raise SignatureInvalid("malformed_token", "token must have three segments")
    try:
        header = json.loads(b64url_decode(parts[0]))
        payload_bytes = b64url_decode(parts[1])
        signature = b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise SignatureInvalid("malformed_token", "token segments are not canonical base64url JSON") from None
    if not isinstance(header, dict) or set(header) != {"alg", "kid", "typ"}:
        raise SignatureInvalid("malformed_token", "header must contain exactly alg, kid and typ")
    if header["alg"] != ALG:
        raise SignatureInvalid("unsupported_algorithm", "only EdDSA tokens are accepted")
    if header["typ"] != typ:
        raise SignatureInvalid("wrong_token_type", f"expected a {typ} token")
    key = keys.get(header["kid"]) if isinstance(header["kid"], str) else None
    if key is None:
        raise SignatureInvalid("unknown_key", "token was signed by an unknown key")
    if len(signature) != 64:
        raise SignatureInvalid("bad_signature", "signature must be 64 bytes")
    try:
        Ed25519PublicKey.from_public_bytes(key.public_raw).verify(
            signature, f"{parts[0]}.{parts[1]}".encode("ascii")
        )
    except InvalidSignature:
        raise SignatureInvalid("bad_signature", "signature does not verify") from None
    try:
        claims = json.loads(payload_bytes)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise SignatureInvalid("malformed_token", "payload is not JSON") from None
    if not isinstance(claims, dict):
        raise SignatureInvalid("malformed_token", "payload must be a JSON object")
    return claims


class Keyring:
    """The active signing key plus retired public keys still accepted for verification."""

    def __init__(self, private_seed: Optional[bytes] = None,
                 retired_public: tuple[bytes, ...] = ()):
        self._private = None
        keys: dict[str, VerificationKey] = {}
        if private_seed is not None:
            _, serialization, Ed25519PrivateKey, _ = _crypto()
            self._private = Ed25519PrivateKey.from_private_bytes(private_seed)
            public_raw = self._private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            active = VerificationKey(key_id_for(public_raw), public_raw, "active")
            keys[active.kid] = active
            self.active_kid: Optional[str] = active.kid
        else:
            self.active_kid = None
        for raw in retired_public:
            kid = key_id_for(raw)
            keys.setdefault(kid, VerificationKey(kid, raw, "retired"))
        self._keys = keys

    @property
    def can_sign(self) -> bool:
        return self._private is not None

    def sign(self, typ: str, claims: dict[str, Any]) -> str:
        if self._private is None:
            raise SigningUnavailable("no active signing key is configured (RHNS_SIGNING_KEY)")
        header = {"alg": ALG, "kid": self.active_kid, "typ": typ}
        signing_input = f"{b64url_encode(_canonical(header))}.{b64url_encode(_canonical(claims))}"
        signature = self._private.sign(signing_input.encode("ascii"))
        return f"{signing_input}.{b64url_encode(signature)}"

    def verify(self, token: Any, typ: str) -> dict[str, Any]:
        return _verify_compact(token, typ, self._keys)

    def jwks(self) -> dict[str, Any]:
        return {"keys": [key.jwk() for key in self._keys.values()]}

    @classmethod
    def from_env(cls) -> "Keyring":
        inline = os.getenv("RHNS_SIGNING_KEY", "").strip()
        path = os.getenv("RHNS_SIGNING_KEY_FILE", "").strip()
        if inline and path:
            raise SigningUnavailable("set RHNS_SIGNING_KEY or RHNS_SIGNING_KEY_FILE, not both")
        text = inline
        if path:
            try:
                text = Path(path).expanduser().read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise SigningUnavailable("RHNS_SIGNING_KEY_FILE is unreadable") from None
        seed = _private_seed(text) if text.strip() else None
        retired = tuple(
            _decode_32(item, "RHNS_SIGNING_RETIRED_PUBLIC_KEYS")
            for item in os.getenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS", "").split(",")
            if item.strip()
        )
        return cls(seed, retired)


def verify_with_jwks(token: Any, typ: str, jwks: dict[str, Any]) -> dict[str, Any]:
    """Offline verification against a published key set (for executors and auditors)."""
    keys: dict[str, VerificationKey] = {}
    for item in (jwks or {}).get("keys", []):
        if (isinstance(item, dict) and item.get("kty") == "OKP" and item.get("crv") == "Ed25519"
                and isinstance(item.get("x"), str) and isinstance(item.get("kid"), str)):
            try:
                raw = b64url_decode(item["x"])
            except ValueError:
                continue
            # A key is trusted under its own derived id only, never a relabelled one.
            if len(raw) == 32 and key_id_for(raw) == item["kid"]:
                keys[item["kid"]] = VerificationKey(item["kid"], raw, str(item.get("rhns_status", "")))
    return _verify_compact(token, typ, keys)


def generate_seed() -> bytes:
    """A new random Ed25519 private seed (32 bytes)."""
    _, serialization, Ed25519PrivateKey, _ = _crypto()
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


_keyring_lock = threading.Lock()
_keyring_cache: Optional[tuple[Any, Keyring]] = None


def current_keyring() -> Keyring:
    """Keyring for the current environment, cached until the configuration changes."""
    global _keyring_cache
    path = os.getenv("RHNS_SIGNING_KEY_FILE", "").strip()
    try:
        stamp = Path(path).expanduser().stat().st_mtime_ns if path else None
    except OSError:
        stamp = "missing"
    cache_key = (
        hashlib.sha256(os.getenv("RHNS_SIGNING_KEY", "").encode()).hexdigest(),
        path, stamp, os.getenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS", ""),
    )
    with _keyring_lock:
        if _keyring_cache is not None and _keyring_cache[0] == cache_key:
            return _keyring_cache[1]
    keyring = Keyring.from_env()
    with _keyring_lock:
        _keyring_cache = (cache_key, keyring)
    return keyring


def signing_summary() -> dict[str, Any]:
    """Non-secret description of the signing configuration (for /capabilities)."""
    try:
        keyring = current_keyring()
    except SigningUnavailable as exc:
        return {"state": "misconfigured", "reason": str(exc)}
    if not keyring.can_sign:
        return {"state": "not_configured", "verification_keys": len(keyring.jwks()["keys"])}
    return {"state": "active", "active_kid": keyring.active_kid,
            "verification_keys": len(keyring.jwks()["keys"])}
