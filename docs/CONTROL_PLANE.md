# RHNS control plane: identity, approvals, grants and evidence (v1.3.0)

RHNS still never executes anything. This release lets it **authorize** an
action a person has reviewed, exactly once, and prove afterwards what was
authorized. It closes open gates 1 and 2 from
[IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) and most of gates 3 and 6.

| Capability | Endpoints | Scope |
| --- | --- | --- |
| Tenant-bound credentials | every protected route | (per key) |
| Approval requests | `POST /approvals`, `GET /approvals`, `GET /approvals/{id}` | `approval:request` (reads also `approval:decide`) |
| Human decisions | `POST /approvals/{id}/decision`, `POST /approvals/{id}/revoke` | `approval:decide` |
| Grant redemption | `POST /grants/redeem` | `grant:redeem` |
| Signed audit evidence | `GET /audit/checkpoint`, `POST /audit/checkpoint/verify`, `GET /audit/consistency`, `GET /audit/receipts/{index}` | `audit:read` |
| Public keys | `GET /.well-known/jwks.json` | public |
| Honest status | `GET /capabilities` | public |

Nothing here is live because it was merged. See [Rollout](#7-rollout-on-the-existing-railway-stack).

## 1. Identity: every caller resolves to a tenant

Keys live in a registry, `RHNS_API_CREDENTIALS` (inline JSON) or
`RHNS_API_CREDENTIALS_FILE`:

```json
{"version": 1, "keys": [
  {"key_id": "mars-agent", "tenant_id": "garcar", "token_sha256": "<64 hex>",
   "scopes": ["plan:verify", "approval:request"]},
  {"key_id": "garrett-approver", "tenant_id": "garcar", "token_sha256": "<64 hex>",
   "scopes": ["approval:decide", "audit:read"], "not_after": "2027-06-30T00:00:00Z"},
  {"key_id": "governed-worker", "tenant_id": "garcar", "token_sha256": "<64 hex>",
   "scopes": ["grant:redeem"]}
]}
```

Mint a key with `python -m tools.rhns_control new-credential --key-id garrett-approver --tenant garcar --scope approval:decide --scope audit:read`.
It prints the token once (prefixed `rhns_` so secret scanners recognise it) and
the registry entry, which holds only the token's SHA-256.

| Scope | Allows |
| --- | --- |
| `plan:verify` | `POST /reason` |
| `diagnostic:run` | `/run`, `/run/batch` and legacy `/reason` on the diagnostic app |
| `approval:request` | create, list and read approval requests |
| `approval:decide` | approve, reject, revoke; list and read |
| `grant:redeem` | verify and consume grants |
| `audit:read` | checkpoints, consistency proofs, the caller's tenant's receipts |

Rules:

- The tenant always comes from the credential. Bodies cannot name one (the plan
  schema rejects unknown fields), and every store query filters by it. Another
  tenant's record answers 404, not 403.
- The legacy shared `RHNS_API_TOKEN` keeps working as tenant
  `RHNS_LEGACY_TENANT_ID` (default `default`) with `plan:verify`,
  `diagnostic:run`, `approval:request` and `audit:read` only. It can never
  decide approvals or redeem grants.
- A registry that is set but malformed closes every protected endpoint (503);
  the reason goes to the server log, never to the caller. A token matching a
  disabled or expired key is refused even if it equals the legacy token.
- Status codes: 503 no credentials configured or registry invalid, 401 missing,
  wrong, disabled or expired credential, 403 missing scope.
- Rotation: add the new key, move the caller to it, then set `"disabled": true`
  on the old one. A registry file is re-read when it changes.

## 2. Approvals and single-use execution grants

```mermaid
sequenceDiagram
  participant Agent as Agent (approval:request)
  participant RHNS
  participant Human as Approver (approval:decide)
  participant Exec as Executor (grant:redeem)
  Agent->>RHNS: POST /approvals {plan}
  RHNS-->>Agent: 201 request_id, plan_digest (audited)
  Human->>RHNS: GET /approvals/{id} (reviews the exact plan)
  Human->>RHNS: POST /approvals/{id}/decision {approve, plan_digest, reason}
  RHNS-->>Human: grant (EdDSA JWS, 15 min, single use)
  Agent->>Exec: plan + grant
  Exec->>RHNS: POST /grants/redeem {grant, plan, consume: true}
  RHNS-->>Exec: 200 authorized_once (audited)
  Exec->>Exec: performs exactly this plan, once
```

**What a person can approve.** Actions that `POST /reason` rejects only
because they need a human: `requires_human_approval: true` (POLICY-005),
`external_effect: true` (POLICY-004), or the operations `send_sms`,
`send_email`, `publish` and `write_external` (POLICY-002). **What no approval
unlocks:** `charge`, `transfer`, `purchase`, `deploy`, `delete`, `execute`,
unknown operations and schema errors. Widening this is a code change with
review (`governance/policy.py`), never configuration. A plan that needs no
approval is refused here (`approval_not_required`): send it to `POST /reason`.

**Controls**, each enforced and tested in `tests/test_approvals.py`:

| Control | Behaviour |
| --- | --- |
| Separation of duties | The key that requested an approval cannot decide it (403 `separation_of_duties`). |
| Digest attestation | The approver sends the `plan_digest` they reviewed; a mismatch is 409. |
| Expiry | Requests: 24 h default (5 min to 7 days). Grants: 15 min default (1 min to 24 h). |
| Single use | Redemption with `consume: true` succeeds once, even under concurrent attempts (row-level conditional update; tested with 8 parallel replicas on PostgreSQL). |
| Revocation | `POST /approvals/{id}/revoke` kills an unused grant. |
| Plan binding | Redemption recomputes the presented plan's digest; any change is 403 `grant_plan_mismatch`. It also re-checks policy, so a never-approvable plan is refused even with a grant. |
| Request integrity | Before a decision, the stored plan must hash to the stored digest, still be approvable, and match an `approval_requested` audit entry. A row written straight into the store cannot be decided. |
| Token visibility | Only the key that requested an approval can read its grant token, through `GET /approvals/{id}`. Approvers receive it once in the decision response. Lists never include tokens. |
| Audit first | Every transition is written to the verified hash chain **before** the store changes. No audit, no change. |
| Audited grants only | A grant is honoured only if its issuance (grant id and token hash) is in the verified ledger. |
| Forward-only records | SQLite and PostgreSQL triggers forbid deletes, rewrites of what was requested or decided, and any grant transition other than active to consumed or revoked, even for the table owner. |
| No PII in the ledger | The ledger stores plan digests, operations and SHA-256 of reasons, never plan targets or reason text. Plans stay in the approval store, where `plan_json` may be cleared for retention. |

**Grant format.** JWS compact serialization, header
`{"alg":"EdDSA","kid":"ed25519:<16 hex>","typ":"rhns-approval-grant+jws"}`,
claims:

| Claim | Meaning |
| --- | --- |
| `iss`, `aud` | `RHNS_ISSUER` (default `rhns-governance`), `rhns-executor` |
| `jti`, `sub` | grant id, approval request id |
| `tenant_id` | the tenant the grant is valid for |
| `plan_digest` | `sha256:` + hex SHA-256 of the canonical plan JSON (sorted keys, no whitespace, UTF-8). For the plan schema (no numbers) this equals RFC 8785, so any language can recompute it. It binds every action, so the grant does not list them and its size stays under 2 KiB for any valid plan. |
| `action_count` | number of actions in the approved plan |
| `approver`, `requester` | key ids |
| `iat`, `exp` | Unix seconds |

## 3. Executor contract (the signed approval-dispatch contract)

For `rhns-agent-core`'s governed worker or any executor:

1. Receive `plan` and `grant` from the agent.
2. Optionally pre-check offline against `/.well-known/jwks.json`
   (`python -m tools.rhns_control verify-grant`). This proves signature and plan
   only, not single use, revocation or expiry.
3. Call `POST /grants/redeem` with `{"grant", "plan", "consume": true}` using a
   `grant:redeem` key **of the same tenant**. Act only on HTTP 200 with
   `consumed: true`. Any other answer means do not act.
4. Perform exactly `plan.actions`, once, and reference `grant_id` in your own
   receipts.
5. Never retry a consumed grant. If execution fails, request a new approval.

Approval does not establish legal compliance. For SMS and email to leads,
consent, quiet hours and opt-out handling (TCPA, CAN-SPAM, state law) remain
the executor's and the approver's responsibility.

## 4. Signed audit evidence

The existing ledger is a SHA-256 hash chain. This release adds an RFC 9162
(Certificate Transparency v2) Merkle tree over the entry hashes and signs it.

- `GET /audit/checkpoint` signs `{iss, ledger, size, root, tip, iat}`.
- `POST /audit/checkpoint/verify` answers whether the live ledger is an
  append-only extension of an earlier checkpoint: `ledger_truncated` and
  `history_rewritten` are reported, not hidden.
- `GET /audit/consistency?from_size=n` returns a consistency proof from size
  `n` to a fresh checkpoint, verifiable with no ledger access.
- `GET /audit/receipts/{index}` returns one entry of the caller's tenant with
  an inclusion proof and a checkpoint. It discloses no other entry's content.
  It does include `prev_hash`, the hash of the preceding entry, which may belong
  to another tenant. That hash commits to the entry's content and a precise
  timestamp; it reveals neither.

All of it verifies offline with the public keys
(`audit/checkpoint.py: verify_*_offline`, or `tools/rhns_control.py`).

**Anchoring.** A checkpoint is only tamper-evident once a copy sits somewhere
the operator does not control alone. Run on a schedule (daily is a sensible
start) and commit the directory to a separate repository or a WORM bucket:

```bash
RHNS_ANCHOR_TOKEN=<audit:read key> python -m tools.rhns_control anchor \
  --url https://<governance-api> --dir anchors/
```

Each file holds a signed checkpoint and the consistency proof from the previous
file. If the server's ledger does not extend the last anchor, the command
writes nothing and exits 2: that is the tamper alarm. **Nothing is anchored
automatically by this repository.**

What this proves: once a checkpoint is anchored, no one can rewrite or truncate
the first `size` entries without detection. What it does not prove: that
entries were true, or that a server holding the signing key and database admin
did not misbehave **before** the first anchor.

## 5. Shared rate limiting

| `RHNS_RATE_LIMIT_BACKEND` | Store | Scope |
| --- | --- | --- |
| `memory` (default) | process memory | per process |
| `sqlite` | `RHNS_RATE_LIMIT_DB_PATH` | every process on one host |
| `postgres` | `RHNS_RATE_LIMIT_DATABASE_URL` (`rhns_rate_limits`) | every replica |

The PostgreSQL backend row-locks each bucket and refills with the database
clock, so replica clock skew cannot mint tokens. It reuses pooled connections:
at most 8 open per process, with idle connections re-checked before reuse. It
runs in the threadpool, so a slow database never stalls the event loop. Shared
stores fail closed (503) when unreachable or when the pool is exhausted. Idle buckets are deleted every 1,000 requests. The
limit is per credential (or per client host for unauthenticated calls), not per
tenant.

## 6. Configuration reference

| Variable | Purpose |
| --- | --- |
| `RHNS_API_CREDENTIALS` / `RHNS_API_CREDENTIALS_FILE` | key registry (one of them) |
| `RHNS_API_TOKEN`, `RHNS_LEGACY_TENANT_ID` | legacy shared token and its tenant |
| `RHNS_SIGNING_KEY` / `RHNS_SIGNING_KEY_FILE` | Ed25519 seed (base64url or hex) or PKCS#8 PEM |
| `RHNS_SIGNING_RETIRED_PUBLIC_KEYS` | comma-separated public keys still accepted after rotation |
| `RHNS_ISSUER`, `RHNS_LEDGER_ID` | names bound into grants and checkpoints |
| `RHNS_APPROVALS_DATABASE_URL` / `RHNS_APPROVALS_DB_PATH` | approval store (PostgreSQL or SQLite file) |
| `RHNS_RATE_LIMIT_BACKEND`, `RHNS_RATE_LIMIT_DB_PATH`, `RHNS_RATE_LIMIT_DATABASE_URL` | shared rate limiting |
| `RHNS_ADAPTER_TENANT_ID` | the one tenant `rhns_adapter`'s ledger serves |

`rhns_adapter`'s `/v1/governance/approve` now needs an `approval:decide` key of
that tenant. `reviewer_id` must equal the key id, the key that submitted the
proposal cannot approve it, and each escalation resolves once.

With `RHNS_REQUIRE_PERSISTENT_AUDIT` on (the default), approvals refuse to run
on an in-memory store or ledger (503).

## 7. Rollout on the existing Railway stack

1. Merge after review. Deploying changes nothing for current callers: `/reason`
   accepts the legacy token as tenant `default`, and every new endpoint answers
   503 until configured.
2. `python -m tools.rhns_control new-signing-key` and `new-credential` (one key
   per agent, per person, per executor). Store the outputs in Railway variables.
3. Run `scripts/migrate_rhns_control_plane.py` once as a one-shot service with
   `RHNS_AUDIT_MIGRATION_URL` (after the audit migration, which already ran).
   It grants the existing `rhns_audit_runtime` role SELECT/INSERT/UPDATE on
   approvals and read/write on rate-limit buckets, and verifies that the role
   cannot delete approval records.
4. On `rhns-governance-api`, set `RHNS_API_CREDENTIALS`, `RHNS_SIGNING_KEY`,
   and `RHNS_APPROVALS_DATABASE_URL` (the same runtime DSN as the audit).
   Optionally set `RHNS_RATE_LIMIT_BACKEND=postgres`.
5. Check `GET /capabilities` (`approval_grants: configured`), then run one
   approval with `consume: false` so nothing is used up.
6. Start the anchoring schedule.
7. Move callers to registry keys, then unset `RHNS_API_TOKEN`.

## 8. Threat model and limits

Protects against: an agent approving its own action; replaying a grant;
swapping the plan after approval; cross-tenant reads, decisions, redemptions
and receipts; a self-asserted approver name; an unaudited grant; silent
rewriting or truncation of anchored history; a typo in the credential registry
silently weakening auth.

Does not protect against:

- A compromise of the API host that holds `RHNS_SIGNING_KEY` **and** database
  admin rights: it can mint grants and rewrite unanchored history. Anchor often,
  keep the signing key in a secret manager, and rotate it on suspicion.
- An executor that ignores the contract in section 3.
- An approver who does not read the plan. A credential is not a verified human:
  there is no SSO or MFA here. Give each person their own key with a short
  `not_after`.
- Separation of duties is per key. Giving one person (or one agent) both a
  requesting key and an approving key defeats it; issue them to different
  holders.
- Content risk inside an approved plan (wording, consent, legality). The policy
  is a fixed operation allowlist, not a content reviewer.
- Ledger verification is O(n) per write, as before this release: every audited
  write re-verifies the whole chain before and after appending, and deciding or
  redeeming also scans for the matching audit entry. Measured in the development
  sandbox with a 20,000-entry SQLite ledger, `POST /approvals` took about 0.8 s.
  That work runs in the threadpool, so other requests keep flowing (the longest
  event-loop stall measured was 28 ms). A 0.125 vCPU Railway service will be
  several times slower. Incremental verification, with a periodic full pass and
  anchoring, should land before the ledger reaches a few thousand entries.

**A leaked runtime database credential** (`rhns_audit_runtime`, without the
signing key) cannot mint a grant, change a decision, move a grant backwards or
delete anything: the triggers and `CHECK` constraints forbid it, even when
`NULL` is involved. A row inserted directly into the approval store cannot be
decided. Before a decision, the server re-derives the request from its stored
plan (digest, approvability, action summary) and requires the matching
`approval_requested` audit entry. Redemption re-checks policy on the presented
plan, so no grant ever authorizes `charge`, `transfer`, `purchase`, `deploy`,
`delete` or `execute`. What that credential **can** do: read approval data,
create pending requests (a person still reviews the real plan), and append
well-formed entries to the hash chain, which needs no key. Anchored checkpoints
detect rewrites of anchored history, not appends.

## Verification

`tests/test_credentials.py`, `test_signing.py`, `test_approvals.py`,
`test_review_regressions.py` (one test per finding of an independent security
review),
`test_merkle.py` (exhaustive proofs for every tree up to 33 leaves),
`test_audit_evidence.py`, `test_shared_rate_limit.py` (including a
multi-process SQLite run), `test_adapter_auth.py`, `test_rhns_control.py`, and
`test_postgres_integration.py`. The last runs against PostgreSQL 16 in the CI
job `postgres-integration`: migrations, least-privilege grants, triggers that
bind even the table owner, exactly-once redemption under concurrency, a
cluster-wide rate limit and the full flow in production mode.
