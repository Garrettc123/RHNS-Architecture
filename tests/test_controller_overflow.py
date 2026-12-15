from memory.controller import MemoryController


def test_overflow_is_archived_to_episodic():
    mc = MemoryController()
    cap = mc.working.capacity
    for i in range(cap + 3):
        mc.observe(f"item{i}", relevance=1.0)
    archived = [e.observation for e in mc.episodic.recall_by_outcome("archived")]
    assert archived == ["item0", "item1", "item2"]
    assert len(mc.working.slots) == cap


def test_failed_hot_overflow_preserves_existing_slots():
    import pytest
    from memory.store import SQLiteMemoryStore

    class FailingStore(SQLiteMemoryStore):
        def append(self, *args, **kwargs):
            raise RuntimeError("disk full")

    store = FailingStore(":memory:")
    try:
        mc = MemoryController(store=store)
        cap = mc.working.capacity
        for i in range(cap):
            mc.observe(str(i))
        with pytest.raises(RuntimeError, match="disk full"):
            mc.observe("rejected")
        assert [s.content for s in mc.working.slots] == [str(i) for i in range(cap)]
        assert mc.episodic.log == []
    finally:
        store.close()


def test_durable_overflow_reopens(tmp_path):
    from memory.store import SQLiteMemoryStore
    path = str(tmp_path / "episodes.db")
    store = SQLiteMemoryStore(path)
    try:
        mc = MemoryController(store=store, tenant_id="acme")
        for i in range(mc.working.capacity + 1):
            mc.observe(str(i))
    finally:
        store.close()
    reopened = SQLiteMemoryStore(path)
    try:
        assert [r["observation"] for r in reopened.all("acme")] == ["0"]
        assert reopened.all("other") == []
    finally:
        reopened.close()


def test_zero_capacity_archives_directly():
    from memory.working import WorkingMemory
    mc = MemoryController()
    mc.working = WorkingMemory(capacity=0)
    mc.observe("direct")
    assert [e.observation for e in mc.episodic.log] == ["direct"]
    assert not mc.working.slots
