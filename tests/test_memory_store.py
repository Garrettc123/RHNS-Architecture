"""Durable, tenant-scoped episodic memory."""
import pytest

from memory.controller import MemoryController
from memory.episodic import EpisodicMemory
from memory.store import SQLiteMemoryStore


def test_episodes_survive_restart(tmp_path):
    path = str(tmp_path / "memory.db")
    store = SQLiteMemoryStore(path)
    memory = EpisodicMemory(store=store, tenant_id="acme")
    first = memory.record("act", "obs", "success", {"k": 1})
    memory.record("act2", "obs2", "failure")
    store.close()

    reopened = EpisodicMemory(store=SQLiteMemoryStore(path), tenant_id="acme")
    assert reopened.persistent is True
    assert [e.episode_id for e in reopened.log][0] == first.episode_id
    assert reopened.log[0].metadata == {"k": 1}
    assert [e.outcome for e in reopened.recall_recent(1)] == ["failure"]


def test_tenants_are_isolated(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    acme = EpisodicMemory(store=store, tenant_id="acme")
    globex = EpisodicMemory(store=store, tenant_id="globex")
    acme.record("a", "secret acme observation", "success")
    globex.record("b", "globex observation", "success")

    assert [e.observation for e in acme.log] == ["secret acme observation"]
    assert [e.observation for e in globex.recall_by_outcome("success")] == ["globex observation"]
    assert store.count("acme") == 1

    assert store.delete_tenant("acme") == 1
    assert acme.log == []
    assert len(globex.log) == 1


def test_recall_by_outcome_treats_wildcards_literally(tmp_path):
    memory = EpisodicMemory(store=SQLiteMemoryStore(":memory:"), tenant_id="t1")
    memory.record("a", "o", "done_ok")
    memory.record("a", "o", "doneXok")
    assert [e.outcome for e in memory.recall_by_outcome("done_ok")] == ["done_ok"]
    assert memory.recall_by_outcome("%") == []


def test_recall_recent_matches_in_memory_semantics(tmp_path):
    durable = EpisodicMemory(store=SQLiteMemoryStore(":memory:"))
    local = EpisodicMemory()
    for i in range(5):
        durable.record("a", str(i), "ok")
        local.record("a", str(i), "ok")
    for n in (0, 1, 3, 10):
        assert [e.observation for e in durable.recall_recent(n)] == [
            e.observation for e in local.recall_recent(n)
        ]
    with pytest.raises(ValueError):
        durable.recall_recent(-1)


@pytest.mark.parametrize("tenant_id", ["", " ", "a/b", "x" * 129, "../etc", None])
def test_invalid_tenant_ids_are_rejected(tenant_id):
    with pytest.raises(ValueError):
        EpisodicMemory(tenant_id=tenant_id)


def test_non_json_metadata_is_rejected():
    memory = EpisodicMemory(store=SQLiteMemoryStore(":memory:"))
    with pytest.raises(ValueError):
        memory.record("a", "o", "ok", {"bad": float("nan")})
    assert memory.log == []


def test_controller_uses_durable_store_from_environment(tmp_path, monkeypatch):
    path = str(tmp_path / "env.db")
    monkeypatch.setenv("RHNS_MEMORY_DB_PATH", path)
    controller = MemoryController(tenant_id="acme")
    controller.observe("cold fact", relevance=0.1)
    assert controller.episodic.persistent is True

    again = MemoryController(tenant_id="acme")
    assert [e.observation for e in again.episodic.log] == ["cold fact"]
    assert MemoryController(tenant_id="other").episodic.log == []


def test_controller_defaults_to_in_process(monkeypatch):
    monkeypatch.delenv("RHNS_MEMORY_DB_PATH", raising=False)
    controller = MemoryController()
    assert controller.episodic.persistent is False
    assert controller.tenant_id == "default"


def test_recall_by_outcome_is_unicode_case_insensitive_like_in_process():
    durable = EpisodicMemory(store=SQLiteMemoryStore(":memory:"))
    local = EpisodicMemory()
    for memory in (durable, local):
        memory.record("a", "o", "ÉCHEC total")
        memory.record("a", "o", "success")
    for keyword in ("échec", "ÉCHEC", "", "SUCC"):
        assert [e.outcome for e in durable.recall_by_outcome(keyword)] == [
            e.outcome for e in local.recall_by_outcome(keyword)
        ]
    assert len(durable.recall_by_outcome("échec")) == 1


def test_episode_ids_are_unique_per_tenant_not_globally():
    store = SQLiteMemoryStore(":memory:")
    store.append("acme", "ep_same", 1.0, "a", "o", "ok", {})
    store.append("globex", "ep_same", 1.0, "a", "o", "ok", {})
    assert store.count("acme") == store.count("globex") == 1
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        store.append("acme", "ep_same", 2.0, "a", "o", "ok", {})


@pytest.mark.parametrize("n", [-1, -100, 1.5, "3"])
def test_store_recent_rejects_invalid_limits(n):
    store = SQLiteMemoryStore(":memory:")
    for i in range(3):
        store.append("t", f"ep{i}", float(i), "a", "o", "ok", {})
    with pytest.raises(ValueError):
        store.recent("t", n)
    assert store.recent("t", 0) == []


def test_failed_archive_keeps_slots_in_working_memory():
    class FailingStore(SQLiteMemoryStore):
        def append(self, *args, **kwargs):
            raise RuntimeError("disk full")

    controller = MemoryController(store=FailingStore(":memory:"))
    with pytest.raises(RuntimeError):
        controller.observe("cold fact", relevance=0.1)
    assert [s.content for s in controller.working.slots] == ["cold fact"]
    assert controller.episodic.log == []


def test_partial_archive_failure_evicts_only_archived_slots():
    class FlakyStore(SQLiteMemoryStore):
        calls = 0

        def append(self, *args, **kwargs):
            FlakyStore.calls += 1
            if FlakyStore.calls == 2:
                raise RuntimeError("transient")
            return super().append(*args, **kwargs)

    controller = MemoryController(store=FlakyStore(":memory:"))
    controller.working.push("cold-1", relevance=0.1)
    with pytest.raises(RuntimeError):
        controller.observe("cold-2", relevance=0.1)
    assert [e.observation for e in controller.episodic.log] == ["cold-1"]
    assert [s.content for s in controller.working.slots] == ["cold-2"]


def test_concurrent_observe_loses_nothing():
    import threading

    controller = MemoryController(store=SQLiteMemoryStore(":memory:"))
    controller.working.capacity = 10_000
    from collections import deque
    controller.working.slots = deque(maxlen=10_000)

    def worker(tag):
        for i in range(200):
            controller.observe(f"{tag}-{i}", relevance=0.1 if i % 2 else 0.9)

    threads = [threading.Thread(target=worker, args=(t,)) for t in "abcd"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    hot = {s.content for s in controller.working.slots}
    cold = {e.observation for e in controller.episodic.log}
    expected = {f"{t}-{i}" for t in "abcd" for i in range(200)}
    assert hot | cold == expected
    assert not hot & cold


def test_agent_passes_tenant_to_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("RHNS_MEMORY_DB_PATH", str(tmp_path / "agent.db"))
    from core.agent import RHNSAgent
    a = RHNSAgent(hrm_hidden=32, hrm_input=32, hrm_T=1, vocab_size=16, tenant_id="acme")
    b = RHNSAgent(hrm_hidden=32, hrm_input=32, hrm_T=1, vocab_size=16, tenant_id="globex")
    a.memory.observe("acme secret", relevance=0.1)
    assert a.memory.tenant_id == "acme"
    assert b.memory.episodic.log == []


def test_failed_write_rolls_back_and_releases_the_write_lock(tmp_path):
    import sqlite3
    path = str(tmp_path / "memory.db")
    first = SQLiteMemoryStore(path)
    first.append("acme", "ep1", 1.0, "a", "o", "ok", {})
    with pytest.raises(sqlite3.IntegrityError):
        first.append("acme", "ep1", 2.0, "a", "o", "ok", {})
    assert first._connection.in_transaction is False
    second = SQLiteMemoryStore(path)
    second._connection.execute("PRAGMA busy_timeout = 200")
    second.append("acme", "ep2", 3.0, "a", "o", "ok", {})  # must not hit "database is locked"
    assert second.count("acme") == 2


def test_pending_cold_slots_survive_a_full_deque_after_recovery():
    class RecoveringStore(SQLiteMemoryStore):
        failing = True

        def append(self, *args, **kwargs):
            if RecoveringStore.failing:
                raise RuntimeError("disk full")
            return super().append(*args, **kwargs)

    controller = MemoryController(store=RecoveringStore(":memory:"))
    capacity = controller.working.capacity
    pending = [f"cold-{i}" for i in range(capacity)]
    # A full deque of cold slots whose archives failed (reachable before this
    # fix by repeated failing observe() calls).
    for content in pending:
        controller.working.push(content, relevance=0.1)
    assert [s.content for s in controller.working.slots] == pending

    RecoveringStore.failing = False
    controller.observe("hot", relevance=1.0)
    assert [e.observation for e in controller.episodic.log] == pending
    assert [s.content for s in controller.working.slots] == ["hot"]


def test_failed_pending_archive_rejects_new_observation_and_keeps_slots():
    class FailingStore(SQLiteMemoryStore):
        def append(self, *args, **kwargs):
            raise RuntimeError("disk full")

    controller = MemoryController(store=FailingStore(":memory:"))
    with pytest.raises(RuntimeError):
        controller.observe("cold", relevance=0.1)
    with pytest.raises(RuntimeError):
        controller.observe("next", relevance=1.0)
    assert [s.content for s in controller.working.slots] == ["cold"]
