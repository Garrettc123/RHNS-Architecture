"""Ed25519 JWS signing: key parsing, strict verification, rotation, offline JWKS checks."""
import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security import signing
from security.signing import (
    TYP_APPROVAL_GRANT,
    TYP_AUDIT_CHECKPOINT,
    Keyring,
    SignatureInvalid,
    SigningUnavailable,
    b64url_decode,
    b64url_encode,
    generate_seed,
    verify_with_jwks,
)


def seed_b64(seed):
    return b64url_encode(seed)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("RHNS_SIGNING_KEY", "RHNS_SIGNING_KEY_FILE", "RHNS_SIGNING_RETIRED_PUBLIC_KEYS"):
        monkeypatch.delenv(name, raising=False)


def test_round_trip_and_type_binding():
    keyring = Keyring(generate_seed())
    token = keyring.sign(TYP_APPROVAL_GRANT, {"a": 1, "text": "café"})
    assert keyring.verify(token, TYP_APPROVAL_GRANT) == {"a": 1, "text": "café"}
    with pytest.raises(SignatureInvalid) as error:
        keyring.verify(token, TYP_AUDIT_CHECKPOINT)
    assert error.value.code == "wrong_token_type"


@pytest.mark.parametrize("mutate,code", [
    (lambda t: t + "x", "malformed_token"),
    (lambda t: ".".join(t.split(".")[:2]), "malformed_token"),
    (lambda t: t.replace(t.split(".")[1], b64url_encode(b'{"a":2}')), "bad_signature"),
    (lambda t: t[:-4] + ("AAAA" if not t.endswith("AAAA") else "BBBB"), "bad_signature"),
    (lambda t: "x" * 9000, "malformed_token"),
])
def test_tampering_is_rejected(mutate, code):
    keyring = Keyring(generate_seed())
    token = keyring.sign(TYP_APPROVAL_GRANT, {"a": 1})
    with pytest.raises(SignatureInvalid) as error:
        keyring.verify(mutate(token), TYP_APPROVAL_GRANT)
    assert error.value.code in {code, "malformed_token"}


def test_alg_none_and_unknown_headers_are_rejected():
    keyring = Keyring(generate_seed())
    token = keyring.sign(TYP_APPROVAL_GRANT, {"a": 1})
    _, payload, sig = token.split(".")
    for header in ({"alg": "none", "kid": keyring.active_kid, "typ": TYP_APPROVAL_GRANT},
                   {"alg": "HS256", "kid": keyring.active_kid, "typ": TYP_APPROVAL_GRANT},
                   {"alg": "EdDSA", "kid": keyring.active_kid, "typ": TYP_APPROVAL_GRANT, "jku": "x"}):
        forged = f"{b64url_encode(json.dumps(header).encode())}.{payload}.{sig}"
        with pytest.raises(SignatureInvalid):
            keyring.verify(forged, TYP_APPROVAL_GRANT)


def test_a_different_key_cannot_mint_tokens():
    issuer, attacker = Keyring(generate_seed()), Keyring(generate_seed())
    forged = attacker.sign(TYP_APPROVAL_GRANT, {"a": 1})
    with pytest.raises(SignatureInvalid) as error:
        issuer.verify(forged, TYP_APPROVAL_GRANT)
    assert error.value.code == "unknown_key"


def test_strict_base64url():
    assert b64url_decode(b64url_encode(b"\xff\xfe")) == b"\xff\xfe"
    for bad in ("ab=", "a+b", "a/b", "a", "AB"):  # padding, wrong alphabet, impossible length, non-canonical bits
        with pytest.raises(ValueError):
            b64url_decode(bad)


def test_seed_formats_from_environment(monkeypatch, tmp_path):
    seed = generate_seed()
    expected_kid = Keyring(seed).active_kid
    monkeypatch.setenv("RHNS_SIGNING_KEY", seed_b64(seed))
    assert Keyring.from_env().active_kid == expected_kid
    monkeypatch.setenv("RHNS_SIGNING_KEY", seed.hex())
    assert Keyring.from_env().active_kid == expected_kid
    pem = Ed25519PrivateKey.from_private_bytes(seed).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    monkeypatch.delenv("RHNS_SIGNING_KEY")
    path = tmp_path / "key.pem"
    path.write_bytes(pem)
    monkeypatch.setenv("RHNS_SIGNING_KEY_FILE", str(path))
    assert Keyring.from_env().active_kid == expected_kid
    monkeypatch.setenv("RHNS_SIGNING_KEY", seed.hex())
    with pytest.raises(SigningUnavailable):
        Keyring.from_env()  # both set


@pytest.mark.parametrize("value", ["short", b64url_encode(b"x" * 31), "-----BEGIN PRIVATE KEY-----\nnope\n"])
def test_invalid_keys_fail_closed(monkeypatch, value):
    monkeypatch.setenv("RHNS_SIGNING_KEY", value)
    with pytest.raises(SigningUnavailable):
        Keyring.from_env()
    assert signing.signing_summary()["state"] == "misconfigured"


def test_no_key_means_verify_only_with_retired_keys(monkeypatch):
    old = Keyring(generate_seed())
    token = old.sign(TYP_APPROVAL_GRANT, {"a": 1})
    public = old.jwks()["keys"][0]["x"]
    monkeypatch.setenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS", public)
    keyring = Keyring.from_env()
    assert keyring.can_sign is False
    assert keyring.verify(token, TYP_APPROVAL_GRANT) == {"a": 1}
    with pytest.raises(SigningUnavailable):
        keyring.sign(TYP_APPROVAL_GRANT, {})


def test_rotation_keeps_old_tokens_valid_until_retired_key_is_removed(monkeypatch):
    old_seed, new_seed = generate_seed(), generate_seed()
    token = Keyring(old_seed).sign(TYP_APPROVAL_GRANT, {"a": 1})
    old_public = Keyring(old_seed).jwks()["keys"][0]["x"]
    monkeypatch.setenv("RHNS_SIGNING_KEY", seed_b64(new_seed))
    monkeypatch.setenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS", old_public)
    rotated = signing.current_keyring()
    assert rotated.verify(token, TYP_APPROVAL_GRANT) == {"a": 1}
    statuses = {key["rhns_status"] for key in rotated.jwks()["keys"]}
    assert statuses == {"active", "retired"}
    monkeypatch.delenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS")
    with pytest.raises(SignatureInvalid):
        signing.current_keyring().verify(token, TYP_APPROVAL_GRANT)


def test_jwks_has_no_private_material_and_offline_verification_works():
    keyring = Keyring(generate_seed())
    jwks = keyring.jwks()
    assert all("d" not in key for key in jwks["keys"])
    token = keyring.sign(TYP_APPROVAL_GRANT, {"a": 1})
    assert verify_with_jwks(token, TYP_APPROVAL_GRANT, json.loads(json.dumps(jwks))) == {"a": 1}


def test_offline_verifier_ignores_relabelled_keys():
    issuer, attacker = Keyring(generate_seed()), Keyring(generate_seed())
    forged = attacker.sign(TYP_APPROVAL_GRANT, {"a": 1})
    jwks = issuer.jwks()
    # Attacker publishes its own key under the issuer's kid: must not be trusted.
    relabelled = dict(attacker.jwks()["keys"][0], kid=issuer.active_kid)
    forged_header = json.loads(base64.urlsafe_b64decode(forged.split(".")[0] + "=="))
    forged_header["kid"] = issuer.active_kid
    forged = ".".join([b64url_encode(json.dumps(forged_header, separators=(",", ":"), sort_keys=True).encode()),
                       *forged.split(".")[1:]])
    with pytest.raises(SignatureInvalid):
        verify_with_jwks(forged, TYP_APPROVAL_GRANT, {"keys": [relabelled] + jwks["keys"]})


def test_header_must_name_eddsa_even_when_the_signature_is_valid():
    keyring = Keyring(generate_seed())
    header = b64url_encode(json.dumps({"alg": "HS256", "kid": keyring.active_kid,
                                       "typ": TYP_APPROVAL_GRANT}).encode())
    payload = b64url_encode(b'{"a":1}')
    signature = keyring._private.sign(f"{header}.{payload}".encode())
    with pytest.raises(SignatureInvalid) as error:
        keyring.verify(f"{header}.{payload}.{b64url_encode(signature)}", TYP_APPROVAL_GRANT)
    assert error.value.code == "unsupported_algorithm"
