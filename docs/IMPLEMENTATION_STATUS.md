# RHNS implementation coverage and open gates (2027-01-01, v1.3.0 + engine)

This report describes **Garrettc123/RHNS-Architecture**, not every repository
in the Garcar RHNS ecosystem. It is a source-level status record, not a
production certification. Each "Verified by" entry names the tests that prove
that row. Anything without a named test is not claimed.

| Layer | Present in repository | Verified by | Limitations |
| --- | --- | --- | --- |
| Plan-verification API | `main.py` (`/reason`) | `tests/test_api_safety.py`, `tests/test_hosted_audit_contract.py`, `tests/test_auth_rate_limit.py`, `tests/test_credentials.py` | Requires a credential with the `plan:verify` scope (503 until credentials are configured), with no opt-out. The tenant comes from the credential and is recorded with the key id in every audit entry. Bodies are capped at 64 KiB for every route. Validates plans and never executes them. |
| Tenant-bound credentials | `security/credentials.py`, `security/auth.py` | `tests/test_credentials.py`, `tests/test_adapter_auth.py` | Registry of hashed keys, each bound to one tenant with explicit scopes, optional expiry and disable flag. A malformed registry closes every protected endpoint. The legacy `RHNS_API_TOKEN` maps to one tenant and can never decide approvals or redeem grants. A credential identifies a key, not a verified human: no SSO or MFA. |
| Approvals and execution grants | `governance/` (`/approvals`, `/grants/redeem`), `security/signing.py` | `tests/test_approvals.py`, `tests/test_signing.py`, `tests/test_review_regressions.py`, `tests/test_postgres_integration.py` | Human approval for `send_sms`, `send_email`, `publish`, `write_external` and actions flagged `external_effect` or `requires_human_approval` only. Money movement, deletion, deployment and `execute` stay blocked. Separation of duties, digest attestation, Ed25519 single-use grants (15 min default), revocation, audit-first transitions, forward-only database triggers. RHNS authorizes; an executor must redeem and act (see `docs/CONTROL_PLANE.md`). No rollback of actions an executor performed. |
| Diagnostic API | `api/main.py` (`/run`, `/run/batch`, `/reason`), `search/lats_controller.py` | `tests/test_api.py`, `tests/test_auth_rate_limit.py`, `tests/test_credentials.py` | Requires a credential with the `diagnostic:run` scope, with no opt-out. The scheme is case-insensitive and is declared in OpenAPI. Bodies over 64 KiB are rejected with 413 before parsing or authentication. This limit caps bytes, not read time: the middleware reads the body for every route, so slow-sending clients must be bounded by the ASGI server or the proxy (request timeouts, concurrency limits). Goal and context strings are capped at 2000 characters. `/health` and `/` are public. |
| Rate limiting | `security/rate_limit.py` | `tests/test_auth_rate_limit.py`, `tests/test_shared_rate_limit.py`, `tests/test_postgres_integration.py` | Token bucket per verified-credential fingerprint. Missing or invalid credentials share the client-host bucket, so rotating bogus headers does not reset the limit. Failed authentication attempts also count. Batch requests are charged per goal. `RHNS_RATE_LIMIT_BACKEND` selects the store: `memory` (per process, the default), `sqlite` (every process on one host) or `postgres` (every replica, refilled with the database clock). Shared stores fail closed. The limit is per credential, not per tenant. |
| Symbolic consistency gate | `symbolic/verifier.py` (`ConsistencyGate`) | `tests/test_consistency_gate.py`, `tests/test_api.py` | Enforced in `/run`: candidates that fail rules R1 to R4 (reflexive relations, 2-cycles, mutually exclusive class membership including `implies` chains, implications between contradictions) never enter the LATS tree. The gate sees every parsed predicate, not just the 8-predicate search window. If every candidate is rejected, `best_state` is empty and the status is `rejected_by_verifier`. R3 indexes, for each subject, which memberships derive each class, so its cost grows with closure size rather than with pairs of closures. Checks **internal consistency only, not truth**. Longer cycles and non-binary relations are not checked. |
| LATS | `reasoning/lats.py` | `tests/test_lats_*.py`, `tests/test_consistency_gate.py` | Validator gate rejects candidates before the critic. The critic is still a heuristic (parser confidence), not a learned policy or factual verifier. |
| Symbolic parser and graph | `symbolic/parser.py`, `symbolic/knowledge_graph.py` | `tests/test_all.py` | Six regex patterns, single-word arguments. No proof engine, no distributed GraphRAG, graph is in-process. |
| Episodic memory | `memory/episodic.py`, `memory/store.py`, `memory/controller.py` | `tests/test_memory_store.py` | Durable across restarts and scoped by `tenant_id` when a `SQLiteMemoryStore` is supplied or `RHNS_MEMORY_DB_PATH` is set. Otherwise in-process. Episode IDs are unique per tenant. Cold slots (relevance below 0.25) leave working memory only after their archive write succeeds. Pending cold slots are archived before any new push, so a full deque cannot drop them. If that archive fails, the new observation is rejected. Hot slots are scratch space and are not archived: when the 16-slot deque is full, the oldest hot slot is dropped. Failed SQLite writes roll back, so they never hold the write lock. `observe()` is serialized per controller. `RHNSAgent(tenant_id=...)` passes the tenant through. In durable mode, `log` and recall return read-only snapshots, because rows are append-only. Isolation is logical (every query filters by tenant), not cryptographic, and file access exposes all tenants. Tenant IDs are not yet bound to API credentials. |
| Working and semantic memory | `memory/working.py`, `memory/semantic.py` | `tests/test_all.py` | In-process only, by design for working memory. |
| Audit | `audit/ledger.py` (in-memory, SQLite), `audit/postgres_ledger.py`, `audit/merkle.py`, `audit/checkpoint.py` | `tests/test_sqlite_audit_ledger.py`, `tests/test_governance_ledger_integrity.py`, `tests/test_audit_migration_contract.py`, `tests/test_merkle.py`, `tests/test_audit_evidence.py`, `tests/test_rhns_control.py` | Hash chain. SQLite uses append-only triggers, and `/health` and `/reason` verify the chain and fail closed. Signed RFC 9162 checkpoints, tenant-scoped inclusion receipts and consistency proofs verify offline. Tamper evidence depends on exporting checkpoints off-host (`tools/rhns_control.py anchor`); nothing is anchored automatically, and history before the first anchor is not protected against a privileged rewrite. Every audited write re-verifies the full chain (O(n)): about 0.8 s per approval request at 20,000 entries in the development sandbox. Incremental verification is still to do. Not WORM storage. |
| Puzzle-solving engine | `engine/` (`pieces`, `native/pieces.c`, `ops`, `policy`, `solver`, `skills`, `rules`, `objects`, `tiles`), `main.py` (`/engine/solve`) | `tests/test_pieces.py`, `tests/fuzz_pieces.c`, `tests/test_engine.py`, `python -m engine.benchmark` | Grid tasks only (ARC format). **ARC-AGI-1 public evaluation set: 141 of 400 (35.3%) with its best guess at the standard setting, 165 (41.3%) at the deep setting;** 137 and 163 answers approved, 125 and 147 of them right. ARC-AGI-2 public evaluation set: 3 of 120. Self-reported, not verified on a private set. Scored after the design was frozen, and again after a code review fixed bugs. The picture search needs its C core to be built; without it the engine falls back to program search and learned rules (32 of 400). Answers are returned only after independent replay. See [ENGINE.md](ENGINE.md). |
| Goal planner | `engine/goals.py`, `main.py` (`/engine/plan`) | `tests/test_engine.py` | Recursive decomposition with backtracking, then uniform-cost state search, which proves when no permitted plan exists. Operators blocked by `symbolic/plan_verifier.py` are removed before planning. Produces plans only, never executes them. Correct only relative to the facts and operators supplied. |
| Evaluation harness | `evaluation/harness.py` | `tests/test_eval_harness.py` | Compares gated LATS with a single-pass baseline on accuracy, unsafe selections, latency and candidates scored. The bundled `smoke.jsonl` is a self-test written against the gate. **No held-out benchmark exists yet, and no accuracy claim is made.** |
| Neural | `perception/encoder.py`, `reasoning/h_module.py`, `reasoning/l_module.py`, `generation/decoder.py` | `tests/test_all.py` (shape and plumbing only) | Untrained recurrent and decoder weights. Model files must be pre-provisioned. |
| Metacognition | `metacognition/executive.py` | `tests/test_all.py` | Diagnostic decision classification. Not an enforcement boundary for external actions. |
| Causal | `rhns/core/causal.py` | `tests/test_causal.py` | Observational heuristic updates. Not causal identification. |
| Provider deployment | `Dockerfile`, `infra/docker-compose.yml`, `vercel.json` | `tests/test_railway_image_contract.py` (build contract only) | No verified production deployment in this report. |

## Open gates before production use

1. ~~Bind API credentials to tenants.~~ Implemented in v1.3.0
   (`security/credentials.py`). Remaining: approver identity is a key, not an
   SSO or MFA-verified person.
2. ~~Back rate limits with a shared store.~~ Implemented in v1.3.0
   (`RHNS_RATE_LIMIT_BACKEND=postgres`). Not yet enabled on any deployment.
3. Anchor audit receipts externally. Signed checkpoints, consistency proofs and
   the `anchor` command exist; a schedule and an independent destination (a
   separate repository or WORM bucket) still have to be set up.
4. Build a held-out, independently labeled evaluation set for the diagnostic
   LATS path and report harness results on it. Until then, the smoke-fixture
   numbers describe only the fixture. (The engine has its own held-out
   benchmark; see `docs/ENGINE.md`.)
5. Obtain trained, version-pinned neural weights and evaluate them on held-out
   benchmarks. Never authorize actions from uncalibrated scores.
6. ~~Add approvals~~ (implemented in v1.3.0: plan-bound, single-use, revocable
   grants). Still open: rollback of actions an executor performed, an executor
   that redeems grants (rhns-agent-core), and operations dashboards.
7. Perform an explicitly approved, provenance-verified deployment, including
   the control-plane migration (`scripts/migrate_rhns_control_plane.py`).

## CI status

Check the live GitHub Actions result for the pull request. This document does
not claim that an unobserved test or deployment has completed.
