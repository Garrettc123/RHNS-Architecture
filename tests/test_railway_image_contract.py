"""Guard against shipping an RHNS image without its audit package/migrator.

Offline build-contract checks; live PostgreSQL integration remains separate.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def test_docker_image_contains_runtime_audit_dependencies():
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    main = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "from audit.ledger import" in main
    assert "from audit.postgres_ledger import" in main
    assert "from security import" in main
    for directive in (
        "COPY main.py .",
        "COPY audit/ ./audit/",
        "COPY infra/postgres_audit_schema.sql ./infra/postgres_audit_schema.sql",
        "COPY scripts/migrate_rhns_audit.py ./scripts/migrate_rhns_audit.py",
        "COPY security/ ./security/",
        "COPY governance/ ./governance/",
        "COPY infra/postgres_control_plane_schema.sql ./infra/postgres_control_plane_schema.sql",
        "COPY scripts/migrate_rhns_control_plane.py ./scripts/migrate_rhns_control_plane.py",
    ):
        assert directive in docker
    assert (ROOT / "scripts/migrate_rhns_audit.py").is_file()
    assert (ROOT / "infra/postgres_audit_schema.sql").is_file()


def test_every_package_main_imports_is_in_the_image():
    """main.py's import graph must be fully copied, or the container crashes at boot."""
    import ast

    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    seen, pending = set(), [ROOT / "main.py"]
    while pending:
        tree = ast.parse(pending.pop().read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module and node.level == 0
                     else [])
            for name in names:
                package = name.split(".")[0]
                if (ROOT / package).is_dir() and package not in seen:
                    seen.add(package)
                    pending.extend((ROOT / package).glob("*.py"))
    for package in seen:
        assert f"COPY {package}/ ./{package}/" in docker, package
