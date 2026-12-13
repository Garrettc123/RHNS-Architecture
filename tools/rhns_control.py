"""Operator CLI for the RHNS control plane.

    python -m tools.rhns_control new-credential --key-id ops-1 --tenant garcar \\
        --scope approval:decide --scope audit:read [--not-after 2027-06-30T00:00:00Z]
    python -m tools.rhns_control new-signing-key
    python -m tools.rhns_control verify-grant  --grant grant.txt --plan plan.json --jwks jwks.json
    python -m tools.rhns_control verify-receipt --receipt receipt.json --jwks jwks.json
    RHNS_ANCHOR_TOKEN=... python -m tools.rhns_control anchor --url https://rhns.example --dir anchors/

Secrets are printed once, to stdout, for you to move into a secret manager.
Nothing here deploys, sends or changes a remote system: ``anchor`` only reads
(GET) and writes local files.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from audit.checkpoint import (
    verify_checkpoint_offline,
    verify_consistency_offline,
    verify_receipt_offline,
)
from governance.policy import plan_digest
from security.credentials import (
    KEY_ID_PATTERN,
    KNOWN_SCOPES,
    CredentialConfigError,
    _parse_timestamp,
    token_digest,
    validate_tenant_id,
)
from security.signing import (
    TYP_APPROVAL_GRANT,
    Keyring,
    SignatureInvalid,
    b64url_encode,
    generate_seed,
    verify_with_jwks,
)

TOKEN_PREFIX = "rhns_"  # lets secret scanners recognise leaked RHNS credentials


def new_credential(key_id: str, tenant: str, scopes: list[str],
                   not_after: Optional[str] = None) -> dict[str, Any]:
    if not KEY_ID_PATTERN.fullmatch(key_id) or key_id == "legacy":
        raise ValueError("key_id must be 1-64 letters, digits, '_', '.', ':' or '-'")
    validate_tenant_id(tenant)
    unknown = set(scopes) - KNOWN_SCOPES
    if not scopes or unknown:
        raise ValueError("choose scopes from: " + ", ".join(sorted(KNOWN_SCOPES)))
    if not_after:
        try:
            _parse_timestamp(not_after, key_id)
        except CredentialConfigError as exc:
            raise ValueError(str(exc)) from None
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    entry: dict[str, Any] = {"key_id": key_id, "tenant_id": tenant,
                             "token_sha256": token_digest(token), "scopes": sorted(set(scopes))}
    if not_after:
        entry["not_after"] = not_after
    return {"token": token, "registry_entry": entry,
            "note": "Store the token in the caller's secret manager now; it is not recoverable. "
                    "Add registry_entry to RHNS_API_CREDENTIALS keys."}


def new_signing_key() -> dict[str, Any]:
    seed = generate_seed()
    keyring = Keyring(seed)
    public = keyring.jwks()["keys"][0]
    return {"RHNS_SIGNING_KEY": b64url_encode(seed), "kid": keyring.active_kid,
            "public_key": public["x"],
            "note": "Set RHNS_SIGNING_KEY in the API's secret manager. On rotation, add the old "
                    "public_key to RHNS_SIGNING_RETIRED_PUBLIC_KEYS until its grants expire."}


def verify_grant(token: str, plan: Any, jwks: dict[str, Any],
                 now: Optional[float] = None) -> dict[str, Any]:
    """Offline grant pre-check for executors: signature, audience, expiry and plan.

    Single use and revocation can only be checked live, by POST /grants/redeem.
    """
    claims = verify_with_jwks(token, TYP_APPROVAL_GRANT, jwks)
    if claims.get("aud") != "rhns-executor":
        raise SignatureInvalid("wrong_audience", "grant is not addressed to rhns-executor")
    expires = claims.get("exp")
    if type(expires) is not int or expires <= (time.time() if now is None else now):
        raise SignatureInvalid("grant_expired", "grant has expired")
    if claims.get("plan_digest") != plan_digest(plan):
        raise SignatureInvalid("grant_plan_mismatch", "plan differs from the approved plan")
    return {"valid": True, "grant_id": claims.get("jti"), "tenant_id": claims.get("tenant_id"),
            "expires": expires, "offline_only": True,
            "still_required": "POST /grants/redeem with consume=true (single use, revocation)"}


def anchor(fetch_json: Callable[[str], Any], directory: Path) -> dict[str, Any]:
    """Save a new signed checkpoint, proven consistent with the previous saved one.

    Refuses to write (raises) if the server's ledger is not an append-only
    extension of the last anchor: that is the tamper alarm.
    """
    directory.mkdir(parents=True, exist_ok=True)
    jwks = fetch_json("/.well-known/jwks.json")
    anchors = sorted(directory.glob("checkpoint-*.json"))
    previous = json.loads(anchors[-1].read_text(encoding="utf-8")) if anchors else None
    if previous is None:
        token = fetch_json("/audit/checkpoint")["checkpoint"]
        link = None
    else:
        old_size = previous["claims"]["size"]
        proof = fetch_json(f"/audit/consistency?from_size={old_size}")
        # Verify against the previous anchor's own keys too, so a key rotation
        # on the server cannot silently re-root the chain.
        keys = {"keys": previous["jwks"]["keys"] + jwks["keys"]}
        result = verify_consistency_offline(previous["checkpoint"], proof["checkpoint"],
                                            proof["proof"], keys)
        if not result["consistent"]:
            raise SignatureInvalid("ledger_not_append_only",
                                   f"ledger does not extend the anchor of size {old_size}")
        token = proof["checkpoint"]
        link = {"file": anchors[-1].name, "size": old_size, "proof": proof["proof"]}
    record = {"checkpoint": token, "claims": verify_checkpoint_offline(token, jwks),
              "jwks": jwks, "previous": link}
    size = record["claims"]["size"]
    path = directory / f"checkpoint-{size:012d}-{record['claims']['iat']}.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"written": str(path), "size": size,
            "previous_size": link["size"] if link else None,
            "consistent_with_previous": True if link else None}


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would replay the Authorization header to the redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused: the bearer token "
                                     "is never forwarded", headers, fp)


def _http_fetcher(base_url: str, token: str) -> Callable[[str], Any]:
    parsed = urllib.parse.urlparse(base_url)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("--url must be https (plain http is allowed only for localhost)")
    opener = urllib.request.build_opener(_RefuseRedirects)

    def fetch(path: str) -> Any:
        request = urllib.request.Request(base_url.rstrip("/") + path, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json"})
        with opener.open(request, timeout=15) as response:
            return json.loads(response.read())

    return fetch


def _load(path: str) -> Any:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return text.strip()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="rhns_control", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cred = sub.add_parser("new-credential", help="mint an API credential and its registry entry")
    cred.add_argument("--key-id", required=True)
    cred.add_argument("--tenant", required=True)
    cred.add_argument("--scope", action="append", default=[], choices=sorted(KNOWN_SCOPES))
    cred.add_argument("--not-after")
    sub.add_parser("new-signing-key", help="generate an Ed25519 signing key")
    grant = sub.add_parser("verify-grant", help="offline grant check (signature and plan)")
    grant.add_argument("--grant", required=True)
    grant.add_argument("--plan", required=True)
    grant.add_argument("--jwks", required=True)
    receipt = sub.add_parser("verify-receipt", help="offline audit receipt check")
    receipt.add_argument("--receipt", required=True)
    receipt.add_argument("--jwks", required=True)
    anchor_cmd = sub.add_parser("anchor", help="save a consistency-checked checkpoint")
    anchor_cmd.add_argument("--url", required=True)
    anchor_cmd.add_argument("--dir", required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "new-credential":
            result = new_credential(args.key_id, args.tenant, args.scope, args.not_after)
        elif args.command == "new-signing-key":
            result = new_signing_key()
        elif args.command == "verify-grant":
            result = verify_grant(_load(args.grant), _load(args.plan), _load(args.jwks))
        elif args.command == "verify-receipt":
            result = verify_receipt_offline(_load(args.receipt), _load(args.jwks))
        else:
            token = os.getenv("RHNS_ANCHOR_TOKEN", "")
            if not token:
                raise ValueError("set RHNS_ANCHOR_TOKEN to a credential with the audit:read scope")
            result = anchor(_http_fetcher(args.url, token), Path(args.dir))
    except SignatureInvalid as exc:
        print(json.dumps({"valid": False, "reason": exc.code, "message": str(exc)}), file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"rhns_control: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
