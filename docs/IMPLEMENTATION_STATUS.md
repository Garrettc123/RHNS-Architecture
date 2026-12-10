# RHNS implementation coverage and open gates (2026-12-08)

This report describes **Garrettc123/RHNS-Architecture**, not every repository
in the Garcar RHNS ecosystem. It is a source-level status record, not a
production certification. Each "Verified by" entry names the tests that prove
that row. Anything without a named test is not claimed.

| Layer | Present in repository | Verified by | Limitations |
| --- | --- | --- | --- |
| Plan-verification API | `main.py` (`/reason`) | `tests/test_api_safety.py`, `tests/test_hosted_audit_contract.py`, `tests/test_auth_rate_limit.py` | Bearer token required (503 until a token of at least 32 bytes is configured), with no opt-out. Bounded 64 KiB JSON bodies. Validates plans and never executes them. |
| Diagnostic API | `api/main.py` (`/run`, `/run/batch`, `/reason`), `search/lats_controller.py` | `tests/test_api.py`, `tests/test_auth_rate_limit.py` | Bearer token required, with no opt-out. The scheme is case-insensitive and is declared in OpenAPI. Bodies over 64 KiB are rejected with 413 before parsing or authentication. This limit caps bytes, not read time: the middleware reads the body for every route, so slow-sending clients must be bounded by the ASGI server or the proxy (request timeouts, concurrency limits). Goal and context strings are capped at 2000 characters. `/health` and `/` are public. |
| Rate limiting | `security/rate_limit.py` | `tests/test_auth_rate_limit.py` | Token bucket per verified-credential fingerprint. Missing or invalid credentials share the client-host bucket, so rotating bogus headers does not reset the limit. Failed authentication attempts also count. Behind a reverse proxy, all unauthenticated callers share the proxy's host bucket. Batch requests are charged per goal. **Per process only**: replicas and workers multiply the effective limit, and a shared store is needed for a cluster-wide limit. |
| Symbolic consistency gate | `symbolic/verifier.py` (`ConsistencyGate`) | `tests/test_consistency_gate.py`, `tests/test_api.py` | Enforced in `/run`: candidates that fail rules R1 to R4 (reflexive relations, 2-cycles, mutually exclusive class membership including `implies` chains, implications between contradictions) never enter the LATS tree. The gate sees every parsed predicate, not just the 8-predicate search window. If every candidate is rejected, `best_state` is empty and the status is `rejected_by_verifier`. R3 indexes, for each subject, which memberships derive each class, so its cost grows with closure size rather than with pairs of closures. Checks **internal consistency only, not truth**. Longer cycles and non-binary relations are not checked. |
| LATS | `reasoning/lats.py` | `tests/test_lats_*.py`, `tests/test_consistency_gate.py` | Validator gate rejects candidates before the critic. The critic is still a heuristic (parser confidence), not a learned policy or factual verifier. |
| Symbolic parser and graph | `symbolic/parser.py`, `symbolic/knowledge_graph.py` | `tests/test_all.py` | Six regex patterns, single-word arguments. No proof engine, no distributed GraphRAG, graph is in-process. |
| Episodic memory | `memory/episodic.py`, `memory/store.py`, `memory/controller.py` | `tests/test_memory_store.py` | Durable across restarts and scoped by `tenant_id` when a `SQLiteMemoryStore` is supplied or `RHNS_MEMORY_DB_PATH` is set. Otherwise in-process. Episode IDs are unique per tenant. Cold slots (relevance below 0.25) leave working memory only after their archive write succeeds. Pending cold slots are archived before any new push, so a full deque cannot drop them. If that archive fails, the new observation is rejected. Hot slots are scratch space and are not archived: when the 16-slot deque is full, the oldest hot slot is dropped. Failed SQLite writes roll back, so they never hold the write lock. `observe()` is serialized per controller. `RHNSAgent(tenant_id=...)` passes the tenant through. In durable mode, `log` and recall return read-only snapshots, because rows are append-only. Isolation is logical (every query filters by tenant), not cryptographic, and file access exposes all tenants. Tenant IDs are not yet bound to API credentials. |
| Working and semantic memory | `memory/working.py`, `memory/semantic.py` | `tests/test_all.py` | In-process only, by design for working memory. |
| Audit | `audit/ledger.py` (in-memory, SQLite), `audit/postgres_ledger.py` | `tests/test_sqlite_audit_ledger.py`, `tests/test_governance_ledger_integrity.py`, `tests/test_audit_migration_contract.py` | Hash chain. SQLite uses append-only triggers, and `/health` and `/reason` verify the chain and fail closed. Not WORM storage, and no independent external anchoring. |
| Program search engine | `engine/` (`ops`, `policy`, `solver`, `skills`), `main.py` (`/engine/solve`) | `tests/test_engine.py`, `python -m engine.benchmark` | Grid tasks only (ARC format). 96.2% on 420 held-out generated tasks, **1.75% on the ARC-AGI-1 public evaluation set** (9.25% on the training set), with 0 to 3 wrong answers per run. Generated tasks use the engine's own operations, so they do not measure general reasoning. Answers are returned only after independent replay. See [ENGINE.md](ENGINE.md). |
| Goal planner | `engine/goals.py`, `main.py` (`/engine/plan`) | `tests/test_engine.py` | Recursive decomposition with backtracking, then uniform-cost state search, which proves when no permitted plan exists. Operators blocked by `symbolic/plan_verifier.py` are removed before planning. Produces plans only, never executes them. Correct only relative to the facts and operators supplied. |
| Evaluation harness | `evaluation/harness.py` | `tests/test_eval_harness.py` | Compares gated LATS with a single-pass baseline on accuracy, unsafe selections, latency and candidates scored. The bundled `smoke.jsonl` is a self-test written against the gate. **No held-out benchmark exists yet, and no accuracy claim is made.** |
| Neural | `perception/encoder.py`, `reasoning/h_module.py`, `reasoning/l_module.py`, `generation/decoder.py` | `tests/test_all.py` (shape and plumbing only) | Untrained recurrent and decoder weights. Model files must be pre-provisioned. |
| Metacognition | `metacognition/executive.py` | `tests/test_all.py` | Diagnostic decision classification. Not an enforcement boundary for external actions. |
| Causal | `rhns/core/causal.py` | `tests/test_causal.py` | Observational heuristic updates. Not causal identification. |
| Provider deployment | `Dockerfile`, `infra/docker-compose.yml`, `vercel.json` | `tests/test_railway_image_contract.py` (build contract only) | No verified production deployment in this report. |

## Open gates before production use

1. Bind API credentials to tenants (per-tenant tokens), so that `tenant_id` comes
   from authentication rather than from the caller.
2. Back rate limits with a shared store when running more than one process.
3. Anchor audit receipts externally (e.g. a transparency log or WORM bucket).
4. Build a held-out, independently labeled evaluation set for the diagnostic
   LATS path and report harness results on it. Until then, the smoke-fixture
   numbers describe only the fixture. (The engine has its own held-out
   benchmark; see `docs/ENGINE.md`.)
5. Obtain trained, version-pinned neural weights and evaluate them on held-out
   benchmarks. Never authorize actions from uncalibrated scores.
6. Add approvals, rollback and operations dashboards.
7. Perform an explicitly approved, provenance-verified deployment.

## CI status

Check the live GitHub Actions result for the pull request. This document does
not claim that an unobserved test or deployment has completed.
