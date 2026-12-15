# RHNS implementation coverage and open gates (2026-12-15)

This report describes **Garrettc123/RHNS-Architecture**, not every repository
in the Garcar RHNS ecosystem. It is a source-level status record, not a
production certification. Each "Verified by" entry names the tests that prove
that row. Anything without a named test is not claimed.

| Layer | Present in repository | Verified by | Limitations |
| --- | --- | --- | --- |
| Authentication | `security/auth.py` | `tests/test_tenant_auth.py`, `tests/test_auth_rate_limit.py` | Per-tenant bearer tokens from `RHNS_API_TOKENS` (JSON `{"tenant": "token"}`) or `RHNS_API_TOKENS_FILE`; the legacy `RHNS_API_TOKEN` is tenant `default`. The tenant comes from the token, never from the request body, and is returned in responses and written into `/reason` audit entries. Tokens must be at least 32 bytes and unique; any invalid entry disables the endpoints (503) instead of running with a partial set. Tokens are held only as SHA-256 digests and compared against every entry. No token expiry or revocation list: rotate by editing the map and restarting. |
| Plan-verification API | `main.py` (`/reason`, `/audit/checkpoint`) | `tests/test_api_safety.py`, `tests/test_hosted_audit_contract.py`, `tests/test_auth_rate_limit.py`, `tests/test_audit_checkpoint.py` | Bearer token required (503 until a token of at least 32 bytes is configured), with no opt-out. Bounded 64 KiB JSON bodies. Validates plans and never executes them. |
| Diagnostic API | `api/main.py` (`/run`, `/run/batch`, `/reason`), `search/lats_controller.py` | `tests/test_api.py`, `tests/test_auth_rate_limit.py` | Bearer token required, with no opt-out. The scheme is case-insensitive and is declared in OpenAPI. Bodies over 64 KiB are rejected with 413 before parsing or authentication. This limit caps bytes, not read time: the middleware reads the body for every route, so slow-sending clients must be bounded by the ASGI server or the proxy (request timeouts, concurrency limits). Goal and context strings are capped at 2000 characters. `/health` and `/` are public. |
| Rate limiting | `security/rate_limit.py` | `tests/test_auth_rate_limit.py`, `tests/test_tenant_auth.py` | Token bucket per authenticated tenant. Missing or invalid credentials share the client-host bucket, so rotating bogus headers does not reset the limit. Failed authentication attempts also count. Behind a reverse proxy, all unauthenticated callers share the proxy's host bucket. Batch requests are charged per goal. With `RHNS_RATE_LIMIT_DB` set, buckets live in one SQLite file and are shared by every worker process on that host (a 4-process test grants only the bucket's capacity). Without it, limits are per process. **Not cluster-wide**: SQLite locking is not reliable over network filesystems, so replicas on different hosts still need a networked store. |
| Governance approvals | `rhns_adapter/supernova_mount.py`, `rhns_adapter/reviewer_auth.py`, `rhns_adapter/ledger.py` | `tests/test_governance_approvals.py`, `rhns_adapter/test_approval_mount.py`, `tests/test_governance_ledger_integrity.py` | Every `/v1/governance/*` route is authenticated: `/evaluate` and `/ledger/verify` take an RHNS API token, and `/approve` takes a reviewer credential (`RHNS_REVIEWER_KEYS` or `RHNS_REVIEWER_KEYS_FILE`). The body's `reviewer_id` must match the authenticated reviewer. `signature_hex` is required: an HMAC-SHA256 with the reviewer's secret over the proposal ID, escalated entry hash, reviewer, verdict and justification, so it cannot be replayed on another proposal or flip the verdict. Each escalation can be decided once, checked inside the write transaction (tested with 8 concurrent reviewers). HMAC is shared-secret, so it is not non-repudiation against the operator, which would need reviewer-held asymmetric keys. Governance proposals are not tenant-scoped. There is no rollback or revocation of a recorded decision. |
| Symbolic consistency gate | `symbolic/verifier.py` (`ConsistencyGate`) | `tests/test_consistency_gate.py`, `tests/test_api.py` | Enforced in `/run`: candidates that fail rules R1 to R4 (reflexive relations, 2-cycles, mutually exclusive class membership including `implies` chains, implications between contradictions) never enter the LATS tree. The gate sees every parsed predicate, not just the 8-predicate search window. If every candidate is rejected, `best_state` is empty and the status is `rejected_by_verifier`. R3 indexes, for each subject, which memberships derive each class, so its cost grows with closure size rather than with pairs of closures. Checks **internal consistency only, not truth**. Longer cycles and non-binary relations are not checked. |
| LATS | `reasoning/lats.py` | `tests/test_lats_*.py`, `tests/test_consistency_gate.py` | Validator gate rejects candidates before the critic. The critic is still a heuristic (parser confidence), not a learned policy or factual verifier. |
| Symbolic parser and graph | `symbolic/parser.py`, `symbolic/knowledge_graph.py` | `tests/test_all.py` | Six regex patterns, single-word arguments. No proof engine, no distributed GraphRAG, graph is in-process. |
| Episodic memory | `memory/episodic.py`, `memory/store.py`, `memory/controller.py` | `tests/test_memory_store.py` | Durable across restarts and scoped by `tenant_id` when a `SQLiteMemoryStore` is supplied or `RHNS_MEMORY_DB_PATH` is set. Otherwise in-process. Episode IDs are unique per tenant. Cold slots (relevance below 0.25) leave working memory only after their archive write succeeds. Pending cold slots are archived before any new push, so a full deque cannot drop them. If that archive fails, the new observation is rejected. Hot slots are scratch space and are not archived: when the 16-slot deque is full, the oldest hot slot is dropped. Failed SQLite writes roll back, so they never hold the write lock. `observe()` is serialized per controller. `RHNSAgent(tenant_id=...)` passes the tenant through. In durable mode, `log` and recall return read-only snapshots, because rows are append-only. Isolation is logical (every query filters by tenant), not cryptographic, and file access exposes all tenants. API credentials now carry a tenant, but the HTTP endpoints do not read or write episodic memory yet. |
| Working and semantic memory | `memory/working.py`, `memory/semantic.py` | `tests/test_all.py` | In-process only, by design for working memory. |
| Audit | `audit/ledger.py` (in-memory, SQLite), `audit/postgres_ledger.py` | `tests/test_sqlite_audit_ledger.py`, `tests/test_governance_ledger_integrity.py`, `tests/test_audit_migration_contract.py` | Hash chain. SQLite uses append-only triggers, and `/health` and `/reason` verify the chain and fail closed. `audit/checkpoint.py` signs the chain head (count, index, hash) with `RHNS_AUDIT_CHECKPOINT_KEY` and appends it to a linked anchor log (`RHNS_AUDIT_ANCHOR_PATH`, via `POST /audit/checkpoint`). With an anchor log configured, `/health` and `/reason` fail closed if the ledger no longer contains the last checkpointed prefix, which catches truncation and whole-chain rewrites that the chain alone cannot see (tested). The anchor log sits on the same host, so an attacker holding both the host and the key can rewrite both. **Independent anchoring still requires copying checkpoints to storage the operator cannot rewrite** (WORM bucket, transparency log). Not done here. |
| Evaluation harness | `evaluation/harness.py` | `tests/test_eval_harness.py` | Compares gated LATS with a single-pass baseline on accuracy, unsafe selections, latency and candidates scored. The bundled `smoke.jsonl` is a self-test written against the gate. **No held-out benchmark exists yet, and no accuracy claim is made.** |
| Neural | `perception/encoder.py`, `reasoning/h_module.py`, `reasoning/l_module.py`, `generation/decoder.py` | `tests/test_all.py` (shape and plumbing only) | Untrained recurrent and decoder weights. Model files must be pre-provisioned. |
| Metacognition | `metacognition/executive.py` | `tests/test_all.py` | Diagnostic decision classification. Not an enforcement boundary for external actions. |
| Causal | `rhns/core/causal.py` | `tests/test_causal.py` | Observational heuristic updates. Not causal identification. |
| Provider deployment | `Dockerfile`, `infra/docker-compose.yml`, `vercel.json` | `tests/test_railway_image_contract.py` (build contract only) | No verified production deployment in this report. |

## Closed in this revision (tested)

- API credentials are bound to tenants (`tests/test_tenant_auth.py`).
- Rate limits can be shared across worker processes on one host (`tests/test_tenant_auth.py`).
- Governance approvals are authenticated, signed and single-use (`tests/test_governance_approvals.py`).
- Signed audit checkpoints detect truncation and rewrites (`tests/test_audit_checkpoint.py`).
- Runtime dependencies upgraded past known advisories. `pip-audit -r requirements.txt`
  reported no known vulnerabilities on 2026-12-15. Re-run it, because new advisories appear.

## Open gates before production use

1. Copy audit checkpoints to independent write-once storage (WORM bucket or
   transparency log) and verify against that copy. That needs the operator's storage choice.
2. A cluster-wide rate limit across hosts (Redis or similar) if more than one host serves traffic.
3. Build a held-out, independently labeled evaluation set and report harness
   results on it. Until then, the smoke-fixture numbers describe only the fixture.
   This needs labeled cases that were not written against the gate.
4. Obtain trained, version-pinned neural weights and evaluate them on held-out
   benchmarks. Never authorize actions from uncalibrated scores.
5. Rollback or revocation of governance decisions, reviewer-held asymmetric
   signing keys, token expiry, and operations dashboards.
6. Perform an explicitly approved, provenance-verified deployment.

## CI status

Check the live GitHub Actions result for the pull request. This document does
not claim that an unobserved test or deployment has completed.
