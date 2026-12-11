"""No database access: control-plane migration inputs and schema contracts."""
import pytest

from governance.approvals import COLUMNS
from scripts import migrate_rhns_audit, migrate_rhns_control_plane


def test_same_least_privilege_runtime_role_as_the_audit_migration():
    assert migrate_rhns_control_plane.ROLE == migrate_rhns_audit.ROLE == "rhns_audit_runtime"


def test_migration_requires_explicit_admin_url():
    with pytest.raises(ValueError):
        migrate_rhns_control_plane.validated_environment({})
    assert migrate_rhns_control_plane.validated_environment(
        {"RHNS_AUDIT_MIGRATION_URL": "postgresql://host/db"}) == "postgresql://host/db"


def test_schema_installs_forward_only_protection_for_every_column():
    schema = migrate_rhns_control_plane.SCHEMA_FILE.read_text()
    for trigger in migrate_rhns_control_plane.EXPECTED_TRIGGERS:
        assert f"CREATE TRIGGER {trigger}" in schema
    assert "BEFORE TRUNCATE" in schema and "BEFORE DELETE" in schema
    for column in COLUMNS:
        assert f"{column} " in schema, column
        if column != "plan_json":
            assert f"OLD.{column}" in schema, column


def test_main_reports_failures_without_leaking_configuration(capsys, monkeypatch):
    monkeypatch.delenv("RHNS_AUDIT_MIGRATION_URL", raising=False)
    assert migrate_rhns_control_plane.main() == 2
    assert capsys.readouterr().err.strip() == "RHNS control-plane bootstrap blocked: invalid_configuration"
