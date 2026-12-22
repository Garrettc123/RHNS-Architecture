-- RHNS control-plane migration: approvals/grants and shared rate limits.
-- Run only with explicit infrastructure approval, through
-- scripts/migrate_rhns_control_plane.py, after scripts/migrate_rhns_audit.py.
-- The runtime role gets SELECT/INSERT/UPDATE on approvals (no DELETE, no
-- TRUNCATE) and read/write on rate-limit buckets. Idempotent.

CREATE TABLE IF NOT EXISTS rhns_approval_requests (
    request_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    requester_key_id TEXT NOT NULL,
    plan_digest TEXT NOT NULL,
    plan_json TEXT,
    gated_actions_json TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    decided_at DOUBLE PRECISION,
    approver_key_id TEXT,
    decision_reason TEXT,
    grant_id TEXT UNIQUE,
    grant_token TEXT,
    grant_sha256 TEXT,
    grant_expires_at DOUBLE PRECISION,
    grant_status TEXT CHECK (grant_status IS NULL OR grant_status IN ('active', 'consumed', 'revoked')),
    consumed_at DOUBLE PRECISION,
    consumer_key_id TEXT,
    revoked_at DOUBLE PRECISION,
    revoked_by_key_id TEXT,
    revoke_reason TEXT,
    -- A grant exists exactly when the request was approved, and a grant always
    -- has a status: no NULL state can hide an issued grant from revocation.
    CONSTRAINT rhns_approval_grant_shape CHECK ((grant_id IS NULL) = (grant_status IS NULL)),
    CONSTRAINT rhns_approval_grant_only_when_approved CHECK ((status = 'approved') = (grant_id IS NOT NULL))
);

-- Tables created by an earlier revision of this migration get the same constraints.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'rhns_approval_grant_shape') THEN
    ALTER TABLE rhns_approval_requests ADD CONSTRAINT rhns_approval_grant_shape
      CHECK ((grant_id IS NULL) = (grant_status IS NULL));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'rhns_approval_grant_only_when_approved') THEN
    ALTER TABLE rhns_approval_requests ADD CONSTRAINT rhns_approval_grant_only_when_approved
      CHECK ((status = 'approved') = (grant_id IS NOT NULL));
  END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS rhns_approval_requests_tenant_status
    ON rhns_approval_requests (tenant_id, status, created_at);

CREATE OR REPLACE FUNCTION rhns_approval_reject_removal()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'RHNS approval records are append-only';
END;
$$;

-- Records only move forward: what was requested and decided is immutable, a
-- grant can only go active -> consumed or active -> revoked, and the plan body
-- may only be cleared (retention) while its digest stays. "IS NOT TRUE" (not
-- "NOT"): a NULL anywhere in the condition blocks the update instead of
-- letting it through by three-valued logic.
CREATE OR REPLACE FUNCTION rhns_approval_forward_only()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (
    NEW.request_id IS NOT DISTINCT FROM OLD.request_id
    AND NEW.tenant_id IS NOT DISTINCT FROM OLD.tenant_id
    AND NEW.requester_key_id IS NOT DISTINCT FROM OLD.requester_key_id
    AND NEW.plan_digest IS NOT DISTINCT FROM OLD.plan_digest
    AND NEW.gated_actions_json IS NOT DISTINCT FROM OLD.gated_actions_json
    AND NEW.actions_json IS NOT DISTINCT FROM OLD.actions_json
    AND NEW.note IS NOT DISTINCT FROM OLD.note
    AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at
    AND NEW.expires_at IS NOT DISTINCT FROM OLD.expires_at
    AND (NEW.plan_json IS NOT DISTINCT FROM OLD.plan_json OR NEW.plan_json IS NULL)
    AND (NEW.status IS NOT DISTINCT FROM OLD.status
         OR (OLD.status IS NOT DISTINCT FROM 'pending'
             AND NEW.status IN ('approved', 'rejected')))
    AND (OLD.decided_at IS NULL OR NEW.decided_at IS NOT DISTINCT FROM OLD.decided_at)
    AND (OLD.approver_key_id IS NULL OR NEW.approver_key_id IS NOT DISTINCT FROM OLD.approver_key_id)
    AND (OLD.decision_reason IS NULL OR NEW.decision_reason IS NOT DISTINCT FROM OLD.decision_reason)
    AND (OLD.grant_id IS NULL OR NEW.grant_id IS NOT DISTINCT FROM OLD.grant_id)
    AND (OLD.grant_token IS NULL OR NEW.grant_token IS NOT DISTINCT FROM OLD.grant_token)
    AND (OLD.grant_sha256 IS NULL OR NEW.grant_sha256 IS NOT DISTINCT FROM OLD.grant_sha256)
    AND (OLD.grant_expires_at IS NULL OR NEW.grant_expires_at IS NOT DISTINCT FROM OLD.grant_expires_at)
    AND (NEW.grant_status IS NOT DISTINCT FROM OLD.grant_status
         OR (OLD.grant_status IS NULL AND NEW.grant_status IS NOT DISTINCT FROM 'active'
             AND NEW.status IS NOT DISTINCT FROM 'approved')
         OR (OLD.grant_status IS NOT DISTINCT FROM 'active'
             AND NEW.grant_status IS NOT NULL AND NEW.grant_status IN ('consumed', 'revoked')))
    AND (OLD.consumed_at IS NULL OR NEW.consumed_at IS NOT DISTINCT FROM OLD.consumed_at)
    AND (OLD.consumer_key_id IS NULL OR NEW.consumer_key_id IS NOT DISTINCT FROM OLD.consumer_key_id)
    AND (OLD.revoked_at IS NULL OR NEW.revoked_at IS NOT DISTINCT FROM OLD.revoked_at)
    AND (OLD.revoked_by_key_id IS NULL OR NEW.revoked_by_key_id IS NOT DISTINCT FROM OLD.revoked_by_key_id)
    AND (OLD.revoke_reason IS NULL OR NEW.revoke_reason IS NOT DISTINCT FROM OLD.revoke_reason)
  ) IS NOT TRUE THEN
    RAISE EXCEPTION 'RHNS approval records only move forward';
  END IF;
  RETURN NEW;
END;
$$;

-- Records are born pending, with no decision or grant. (Re-inserting an
-- existing id is a primary-key conflict; ON CONFLICT DO UPDATE goes through
-- the forward-only UPDATE trigger.)
CREATE OR REPLACE FUNCTION rhns_approval_born_pending()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (
    NEW.status IS NOT DISTINCT FROM 'pending' AND NEW.decided_at IS NULL
    AND NEW.approver_key_id IS NULL AND NEW.decision_reason IS NULL AND NEW.grant_id IS NULL
    AND NEW.grant_token IS NULL AND NEW.grant_sha256 IS NULL AND NEW.grant_expires_at IS NULL
    AND NEW.grant_status IS NULL AND NEW.consumed_at IS NULL AND NEW.consumer_key_id IS NULL
    AND NEW.revoked_at IS NULL AND NEW.revoked_by_key_id IS NULL AND NEW.revoke_reason IS NULL
  ) IS NOT TRUE THEN
    RAISE EXCEPTION 'RHNS approval records are born pending, without a decision or grant';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS rhns_approval_born_pending ON rhns_approval_requests;
CREATE TRIGGER rhns_approval_born_pending
BEFORE INSERT ON rhns_approval_requests
FOR EACH ROW EXECUTE FUNCTION rhns_approval_born_pending();

DROP TRIGGER IF EXISTS rhns_approval_no_delete ON rhns_approval_requests;
CREATE TRIGGER rhns_approval_no_delete
BEFORE DELETE ON rhns_approval_requests
FOR EACH ROW EXECUTE FUNCTION rhns_approval_reject_removal();

DROP TRIGGER IF EXISTS rhns_approval_no_truncate ON rhns_approval_requests;
CREATE TRIGGER rhns_approval_no_truncate
BEFORE TRUNCATE ON rhns_approval_requests
FOR EACH STATEMENT EXECUTE FUNCTION rhns_approval_reject_removal();

DROP TRIGGER IF EXISTS rhns_approval_forward_only ON rhns_approval_requests;
CREATE TRIGGER rhns_approval_forward_only
BEFORE UPDATE ON rhns_approval_requests
FOR EACH ROW EXECUTE FUNCTION rhns_approval_forward_only();

-- Shared token buckets (RHNS_RATE_LIMIT_BACKEND=postgres). Rows are disposable:
-- a missing bucket behaves like a full one, so idle rows are deleted.
CREATE TABLE IF NOT EXISTS rhns_rate_limits (
    bucket_key TEXT PRIMARY KEY,
    tokens DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
