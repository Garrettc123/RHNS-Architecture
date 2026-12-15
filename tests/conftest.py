"""Keep the developer's shell configuration out of the test run."""
import pytest

_ISOLATED_ENV = (
    "RHNS_API_TOKENS",
    "RHNS_API_TOKENS_FILE",
    "RHNS_REVIEWER_KEYS",
    "RHNS_REVIEWER_KEYS_FILE",
    "RHNS_AUDIT_CHECKPOINT_KEY",
)


@pytest.fixture(autouse=True)
def _isolate_auth_env(monkeypatch):
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
