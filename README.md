# RHNS Architecture

## Current implementation boundary (2026-12-08)

This repository contains an architecture publication and a **prototype**, not a verified autonomous production operating system. The diagnostic API performs local, bounded predicate extraction. It rejects predicates that conflict with each other through a fail-closed symbolic consistency gate, then ranks the rest with LATS. It **does not** validate factual truth, train a neural model, invoke tools, send messages, change production data, or observe business rewards. `consistency_checked` means "no internal conflict under the gate's rules", not "true". The `reward` field is `0.0` because no external reward is observed.

The experimental neural agent uses a pretrained encoder when **pre-provisioned locally**, plus untrained HRM and decoding heads. Its scores must not authorize business actions or be advertised as calibrated confidence. Episodic memory is durable and tenant-scoped only when `RHNS_MEMORY_DB_PATH` is set. Working memory and the knowledge graph are in-process.

### Local API (CPU only, no model download)

```bash
python -m pip install -r requirements.txt
export RHNS_API_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"

# Plan-verification API (POST /reason, bearer token required, durable audit by default)
RHNS_AUDIT_DB_PATH=./data/audit.db uvicorn main:app --host 127.0.0.1 --port 8090

# Diagnostic API (POST /run with {"goal":"fire causes smoke"}, bearer token required)
uvicorn api.main:app --host 127.0.0.1 --port 8091
```

`RHNS_API_TOKEN` is a single token for tenant `default`. For several tenants, set `RHNS_API_TOKENS_FILE` to a JSON file `{"acme": "<token>", "globex": "<token>"}`. The tenant is taken from the token and returned as `tenant_id`.

Both apps rate-limit each tenant (unauthenticated callers: each client host) with `RHNS_RATE_LIMIT_PER_MINUTE` (default 60). Set `RHNS_RATE_LIMIT_DB` to share the limit across worker processes on one host; otherwise it is per process.

Audit checkpoints: set `RHNS_AUDIT_CHECKPOINT_KEY` and `RHNS_AUDIT_ANCHOR_PATH`, then call `POST /audit/checkpoint`. After that, `/health` and `/reason` fail closed if the audit ledger is truncated or rewritten. For independent anchoring, copy each checkpoint to write-once storage.

Governance approvals (`rhns_adapter`) need reviewer credentials in `RHNS_REVIEWER_KEYS_FILE` and an HMAC signature per decision (see `rhns_adapter/reviewer_auth.py`). See `.env.example` for every setting.

### Evaluation harness

```bash
python -m evaluation.harness evaluation/cases/smoke.jsonl
```

This compares the gated LATS path with a single-pass baseline. The bundled fixture is a harness self-test, not a benchmark. See [evaluation/README.md](evaluation/README.md).

### Tests and optional modules

```bash
python -m pip install -r requirements-neural.txt pytest pytest-cov
python -m pytest tests/ -q
# Optional, separate provider packages: requirements-integrations.txt
```

For containerized diagnostics: `docker compose -f infra/docker-compose.yml up --build`. It binds `127.0.0.1:8090`, runs as a non-root user, and requires no external API keys. The built-in per-tenant token auth and single-host rate limit are not a substitute for a gateway with TLS, cluster-wide limits and monitoring before you expose endpoints publicly.

### Release gates

- Require successful GitHub Actions lint, API smoke, full Python 3.11/3.12 tests, and a reviewed PR.
- Provision neural weights and run measured evaluations before treating neural results as valid decisions.
- Implement per-tenant API credentials, approval binding, externally anchored receipts, external integrations, and service monitoring separately.
- Deploy only with explicit approval after provider credentials and deployment provenance are verified. The repository's release workflow is a **preflight only**, not an actual deployment.
- Fleet-wide automatic credential propagation has been retired; manage provider secrets in individually authorized GitHub environments.

See [implementation and gap status](docs/IMPLEMENTATION_STATUS.md).

---

RHNS (Recursive Hierarchical Network System) is a neuro-symbolic architecture for recursive, governed, multi-agent reasoning.

Created by **Garrett Carrol** at **Garcar Enterprise**, RHNS is designed as a cognitive substrate for agentic operating systems that need to plan, remember, adapt, and execute across multiple business and scientific domains. The architecture combines recursive goal trees, graph-grounded memory, skill synthesis, metacognitive control, and runtime policy enforcement.

**Prior art established: April 27, 2026**  
**Public IP metadata finalized: October 12, 2026** (`CITATION.cff` + `.zenodo.json` on main)

[![Zenodo](https://img.shields.io/badge/Zenodo-Prior%20Art%20Deposit-blue)](docs/zenodo-description.txt)
[![arXiv](https://img.shields.io/badge/arXiv-Preprint-red)](docs/arxiv-abstract.txt)
[![Defensive Publication](https://img.shields.io/badge/IP%20Commons-Defensive%20Publication-green)](docs/defensive-publication.txt)

---

## Core Claims

- Recursive decomposition of high-level goals into executable sub-goals via a hierarchical goal tree
- Federated memory and knowledge graph integration across deployments
- Symbolic governance layer for auditability and constraint enforcement at every reasoning step
- Skill synthesis loop (NSP) for converting execution traces into reusable procedural schemas
- Metacognitive controller (CMC) for oversight, retry, audit, and policy validation
- Designed for multi-domain agent orchestration — not single-task prompting

---

## Architecture Components

| Component | Role |
|-----------|------|
| Recursive Goal Tree (RGT) | Decomposes high-level objectives into hierarchical sub-goals |
| Federated Knowledge Graph | Persistent, cross-deployment graph memory |
| Skill Synthesis Protocol (NSP) | Converts execution traces into reusable schemas |
| Metacognitive Controller (CMC) | Oversight, retry, audit, and governance |
| Symbolic Constraint Engine | Enforces policies before, during, and after execution |
| Perceptual Fusion Layer | Integrates multi-modal inputs into structured representations |
| Recursive Self-Improvement Loop (RSI) | Compounds learning across deployments |

---

## Why Publish This Now

This repository exists to establish public technical prior art and document the original RHNS architecture in an open, timestamped form. Once published, this record prevents any later exclusive patent claims over the disclosed architecture components.

All documents in `/docs` were authored by Garrett Carrol and first published April 27, 2026.

---

## Repository Structure

```
RHNS-Architecture/
├── README.md                          # This file
├── CITATION.cff                       # GitHub citation metadata (CFF)
├── .zenodo.json                       # Zenodo archival metadata (takes precedence)
├── docs/
│   ├── rhns-whitepaper.txt            # Full technical whitepaper
│   ├── arxiv-abstract.txt             # arXiv submission abstract
│   ├── zenodo-description.txt         # Zenodo deposit description
│   ├── defensive-publication.txt      # IP Commons technical disclosure
│   └── researcher-endorsement-ask.txt # arXiv endorsement email templates
└── LICENSE                            # CC BY 4.0
```

---

## Author & Contact

**Garrett Carrol**  
Founder, Garcar Enterprise  
Grandview, Texas  
GitHub: [Garrettc123](https://github.com/Garrettc123)  

---

## License

This architecture documentation is published under [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/). You may share and adapt with attribution.
