"""One-shot, separately permissioned migration for the RHNS control-plane tables.

Run after ``scripts/migrate_rhns_audit.py``: it reuses that migration's admin
URL (``RHNS_AUDIT_MIGRATION_URL``) and grants the existing least-privilege
runtime role (``rhns_audit_runtime``) exactly what the control plane needs:

* ``rhns_approval_requests``: SELECT, INSERT, UPDATE. No DELETE or TRUNCATE;
  forward-only triggers block every illegal transition even for UPDATE.
* ``rhns_rate_limits``: SELECT, INSERT, UPDATE, DELETE (disposable buckets).

Not imported by the web API. Changes no approval records.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# Same runtime role as scripts/migrate_rhns_audit.py (a test keeps them equal).
# Not imported from there, so this file also runs as a plain script.
ROLE = "rhns_audit_runtime"
SCHEMA_FILE = Path(__file__).resolve().parents[1] / "infra" / "postgres_control_plane_schema.sql"
LOCK_KEY = 628183024
EXPECTED_TRIGGERS = ("rhns_approval_forward_only", "rhns_approval_no_delete", "rhns_approval_no_truncate",
                     "rhns_approval_born_pending")
EXPECTED_CONSTRAINTS = ("rhns_approval_grant_shape", "rhns_approval_grant_only_when_approved")


def validated_environment(env: dict[str, str]) -> str:
    admin_url = env.get("RHNS_AUDIT_MIGRATION_URL", "")
    if not admin_url.startswith(("postgres://", "postgresql://")):
        raise ValueError("PostgreSQL migration URL is not configured")
    return admin_url


def migrate(admin_url: str, *, attempts: int = 12, role: str = ROLE) -> None:
    import psycopg
    from psycopg import sql

    schema = SCHEMA_FILE.read_text(encoding="utf-8")
    if ("CREATE TABLE IF NOT EXISTS rhns_approval_requests" not in schema
            or "rhns_approval_forward_only" not in schema):
        raise RuntimeError("Expected control-plane schema missing")
    last = None
    for retry in range(attempts):
        try:
            with psycopg.connect(admin_url, connect_timeout=5) as db, db.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                if cur.fetchone() is None:
                    raise RuntimeError("runtime role missing: run scripts/migrate_rhns_audit.py first")
                cur.execute(schema)
                identifier = sql.Identifier(role)
                cur.execute("REVOKE ALL ON TABLE public.rhns_approval_requests FROM PUBLIC")
                cur.execute("REVOKE ALL ON TABLE public.rhns_rate_limits FROM PUBLIC")
                cur.execute(sql.SQL("REVOKE ALL ON TABLE public.rhns_approval_requests FROM {}").format(identifier))
                cur.execute(sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE ON public.rhns_approval_requests TO {}").format(identifier))
                cur.execute(sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON public.rhns_rate_limits TO {}").format(identifier))
                for function in ("rhns_approval_reject_removal()", "rhns_approval_forward_only()",
                                 "rhns_approval_born_pending()"):
                    cur.execute(f"REVOKE ALL ON FUNCTION public.{function} FROM PUBLIC")
                cur.execute(
                    "SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = "
                    "'public.rhns_approval_requests'::regclass AND tgname = ANY(%s) "
                    "AND NOT tgisinternal",
                    (list(EXPECTED_TRIGGERS),),
                )
                if cur.fetchone()[0] != len(EXPECTED_TRIGGERS):
                    raise RuntimeError("Approval forward-only protection missing")
                cur.execute(
                    "SELECT COUNT(*) FROM pg_constraint WHERE conrelid = "
                    "'public.rhns_approval_requests'::regclass AND conname = ANY(%s)",
                    (list(EXPECTED_CONSTRAINTS),),
                )
                if cur.fetchone()[0] != len(EXPECTED_CONSTRAINTS):
                    raise RuntimeError("Approval grant-shape constraints missing")
                cur.execute(
                    "SELECT has_table_privilege(%s, 'public.rhns_approval_requests', 'DELETE'), "
                    "has_table_privilege(%s, 'public.rhns_approval_requests', 'TRUNCATE')",
                    (role, role),
                )
                if any(cur.fetchone()):
                    raise RuntimeError("Runtime role can delete approval records")
            print("RHNS control-plane schema and least-privilege grants verified; "
                  "no approval records changed.")
            return
        except psycopg.OperationalError:
            last = "postgres_unavailable"
            if retry < attempts - 1:
                time.sleep(5)
    raise RuntimeError(last or "postgres_unavailable")


def main() -> int:
    try:
        migrate(validated_environment(dict(os.environ)))
    except (ValueError, OSError, RuntimeError) as exc:
        # Never print connection URLs or database error details in provider logs.
        reason = ("invalid_configuration" if isinstance(exc, ValueError)
                  else "runtime_role_missing" if "runtime role missing" in str(exc)
                  else "migration_unavailable")
        print("RHNS control-plane bootstrap blocked: " + reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
