from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .schemas import (
    GateDecision,
    GovernanceReceipt,
    LedgerRecordType,
    ProviderType,
)

GENESIS_HASH = "0" * 64


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class GovernanceLedger:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS governance_ledger (
                    seq INTEGER PRIMARY KEY,
                    proposal_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    violated_rules_json TEXT NOT NULL,
                    canonical_payload_json TEXT NOT NULL,
                    canonical_hash TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def _compute_entry_hash(
        self,
        *,
        seq: int,
        proposal_id: str,
        trace_id: str,
        decision: str,
        canonical_hash: str,
        prev_hash: str,
        recorded_at_utc: str,
    ) -> str:
        payload = f"{seq}|{proposal_id}|{trace_id}|{decision}|{canonical_hash}|{prev_hash}|{recorded_at_utc}"
        return sha256_hex(payload.encode("utf-8"))

    def get_latest_proposal_record(self, proposal_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT * FROM governance_ledger
                WHERE proposal_id = ? AND record_type = 'PROPOSAL_DECISION'
                ORDER BY seq DESC LIMIT 1;
                """,
                (proposal_id,),
            ).fetchone()

    def record_approval_override(
        self,
        *,
        proposal_id: str,
        reviewer_id: str,
        verdict: str,
        justification: str,
        signature_hex: str,
        expected_target_entry_hash: str | None = None,
        reviewer_authenticated: bool = False,
    ) -> GovernanceReceipt:
        """Append the reviewer's verdict on an ESCALATE_HUMAN proposal.

        Each escalation can be decided once. ``expected_target_entry_hash``
        pins the decision to the exact ledger entry the reviewer signed.
        """
        recorded_at = datetime.now(timezone.utc).isoformat()
        resolved_decision = (
            GateDecision.ALLOW.value if verdict == "APPROVE" else GateDecision.DENY.value
        )

        conn = self._connect()
        try:
            # The state checks run inside the write lock, so two concurrent
            # reviewers cannot both decide the same escalation.
            conn.execute("BEGIN IMMEDIATE;")
            prior = conn.execute(
                """
                SELECT * FROM governance_ledger
                WHERE proposal_id = ? AND record_type = 'PROPOSAL_DECISION'
                ORDER BY seq DESC LIMIT 1;
                """,
                (proposal_id,),
            ).fetchone()
            if prior is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            if str(prior["decision"]) != GateDecision.ESCALATE_HUMAN.value:
                raise ValueError(
                    f"Proposal {proposal_id} is in state '{prior['decision']}', not ESCALATE_HUMAN"
                )
            if (expected_target_entry_hash is not None
                    and str(prior["entry_hash"]) != expected_target_entry_hash):
                raise ValueError(
                    f"Proposal {proposal_id} changed since the approval was signed"
                )
            already = conn.execute(
                """
                SELECT seq FROM governance_ledger
                WHERE proposal_id = ? AND record_type = 'APPROVAL_OVERRIDE' AND seq > ?
                LIMIT 1;
                """,
                (proposal_id, int(prior["seq"])),
            ).fetchone()
            if already is not None:
                raise ValueError(
                    f"Proposal {proposal_id} was already decided at ledger seq {already['seq']}"
                )

            override_payload = {
                "record_type": LedgerRecordType.APPROVAL_OVERRIDE.value,
                "target_proposal_id": proposal_id,
                "target_entry_hash": str(prior["entry_hash"]),
                "reviewer_id": reviewer_id,
                "verdict": verdict,
                "justification": justification,
                "signature_hex": signature_hex,
                "trace_id": str(prior["trace_id"]),
                "provider": str(prior["provider"]),
                "model": str(prior["model"]),
            }
            if reviewer_authenticated:
                override_payload["reviewer_authenticated"] = True
            canonical_bytes = canonical_json_bytes(override_payload)
            canonical_hash = sha256_hex(canonical_bytes)

            row = conn.execute(
                "SELECT seq, entry_hash FROM governance_ledger ORDER BY seq DESC LIMIT 1;"
            ).fetchone()
            next_seq = 1 if row is None else int(row["seq"]) + 1
            prev_hash = GENESIS_HASH if row is None else str(row["entry_hash"])

            entry_hash = self._compute_entry_hash(
                seq=next_seq,
                proposal_id=proposal_id,
                trace_id=str(prior["trace_id"]),
                decision=f"{LedgerRecordType.APPROVAL_OVERRIDE.value}:{resolved_decision}",
                canonical_hash=canonical_hash,
                prev_hash=prev_hash,
                recorded_at_utc=recorded_at,
            )

            conn.execute(
                """
                INSERT INTO governance_ledger (
                    seq, proposal_id, trace_id, provider, model, decision,
                    record_type, violated_rules_json, canonical_payload_json,
                    canonical_hash, prev_hash, entry_hash, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_seq,
                    proposal_id,
                    str(prior["trace_id"]),
                    str(prior["provider"]),
                    str(prior["model"]),
                    resolved_decision,
                    LedgerRecordType.APPROVAL_OVERRIDE.value,
                    "[]",
                    canonical_bytes.decode("utf-8"),
                    canonical_hash,
                    prev_hash,
                    entry_hash,
                    recorded_at,
                ),
            )
            conn.execute("COMMIT;")

            return GovernanceReceipt(
                ledger_seq=next_seq,
                proposal_id=proposal_id,
                trace_id=str(prior["trace_id"]),
                provider=ProviderType(str(prior["provider"])),
                model=str(prior["model"]),
                decision=GateDecision(resolved_decision),
                violated_rules=[f"OVERRIDE_BY:{reviewer_id}:{verdict}"],
                canonical_hash=canonical_hash,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_at_utc=recorded_at,
            )
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def append(self, canonical: dict[str, Any], decision: GateDecision, violations: list[str]) -> GovernanceReceipt:
        # Minimal append for PROPOSAL_DECISION so the approval path can be exercised.
        proposal_id = canonical.get("id") or canonical.get("proposal_id") or "unknown"
        trace_id = canonical.get("trace_id", "trace")
        provider = canonical.get("provider", "other")
        model = canonical.get("model", "unknown")

        payload = {
            "record_type": LedgerRecordType.PROPOSAL_DECISION.value,
            "proposal_id": proposal_id,
            "decision": decision.value,
            "violations": violations,
            "trace_id": trace_id,
            "provider": provider,
            "model": model,
        }
        canonical_bytes = canonical_json_bytes(payload)
        canonical_hash = sha256_hex(canonical_bytes)
        recorded_at = datetime.now(timezone.utc).isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT seq, entry_hash FROM governance_ledger ORDER BY seq DESC LIMIT 1;"
            ).fetchone()
            next_seq = 1 if row is None else int(row["seq"]) + 1
            prev_hash = GENESIS_HASH if row is None else str(row["entry_hash"])

            entry_hash = self._compute_entry_hash(
                seq=next_seq,
                proposal_id=proposal_id,
                trace_id=trace_id,
                decision=decision.value,
                canonical_hash=canonical_hash,
                prev_hash=prev_hash,
                recorded_at_utc=recorded_at,
            )

            conn.execute(
                """
                INSERT INTO governance_ledger (
                    seq, proposal_id, trace_id, provider, model, decision,
                    record_type, violated_rules_json, canonical_payload_json,
                    canonical_hash, prev_hash, entry_hash, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_seq,
                    proposal_id,
                    trace_id,
                    provider,
                    model,
                    decision.value,
                    LedgerRecordType.PROPOSAL_DECISION.value,
                    json.dumps(violations),
                    canonical_bytes.decode("utf-8"),
                    canonical_hash,
                    prev_hash,
                    entry_hash,
                    recorded_at,
                ),
            )
            conn.execute("COMMIT;")

            return GovernanceReceipt(
                ledger_seq=next_seq,
                proposal_id=proposal_id,
                trace_id=trace_id,
                provider=ProviderType(provider) if provider in ProviderType._value2member_map_ else ProviderType.OTHER,
                model=model,
                decision=decision,
                violated_rules=violations,
                canonical_hash=canonical_hash,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_at_utc=recorded_at,
            )
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def verify_chain(self) -> dict[str, object]:
        """Recalculate every stored digest, link and covered payload field.

        Historical rows may not include provider/model in their signed payload.
        External anchoring is still required to detect full-chain rewrites/truncation.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM governance_ledger ORDER BY seq ASC;"
            ).fetchall()
        prev = GENESIS_HASH
        for expected_seq, row in enumerate(rows, 1):
            try:
                payload = json.loads(row["canonical_payload_json"])
                violations = json.loads(row["violated_rules_json"])
                canonical_bytes = canonical_json_bytes(payload)
                canonical_hash = sha256_hex(canonical_bytes)
                record_type = str(row["record_type"])
                expected_decision = str(row["decision"])
                if record_type == LedgerRecordType.PROPOSAL_DECISION.value:
                    consistent = (
                        payload["record_type"] == record_type
                        and payload["proposal_id"] == row["proposal_id"]
                        and payload["decision"] == expected_decision
                        and payload["violations"] == violations
                    )
                elif record_type == LedgerRecordType.APPROVAL_OVERRIDE.value:
                    consistent = (
                        payload["record_type"] == record_type
                        and payload["target_proposal_id"] == row["proposal_id"]
                        and expected_decision == (
                            GateDecision.ALLOW.value if payload["verdict"] == "APPROVE"
                            else GateDecision.DENY.value if payload["verdict"] == "REJECT"
                            else "INVALID"
                        )
                    )
                else:
                    consistent = False
                for field in ("trace_id", "provider", "model"):
                    if field in payload and payload[field] != row[field]:
                        consistent = False
                hash_decision = (
                    f"{LedgerRecordType.APPROVAL_OVERRIDE.value}:{expected_decision}"
                    if record_type == LedgerRecordType.APPROVAL_OVERRIDE.value
                    else expected_decision
                )
                entry_hash = self._compute_entry_hash(
                    seq=int(row["seq"]), proposal_id=str(row["proposal_id"]),
                    trace_id=str(row["trace_id"]), decision=hash_decision,
                    canonical_hash=str(row["canonical_hash"]), prev_hash=str(row["prev_hash"]),
                    recorded_at_utc=str(row["recorded_at_utc"]),
                )
                valid = (
                    row["seq"] == expected_seq and str(row["prev_hash"]) == prev
                    and row["canonical_hash"] == canonical_hash
                    and row["canonical_payload_json"] == canonical_bytes.decode("utf-8")
                    and row["entry_hash"] == entry_hash
                    and consistent
                )
            except (ValueError, TypeError, KeyError):
                valid = False
            if not valid:
                return {"valid": False, "entries_verified": expected_seq - 1,
                        "failed_seq": expected_seq}
            prev = str(row["entry_hash"])
        return {"valid": True, "entries_verified": len(rows),
                "tip_hash": prev, "externally_anchored": False}
