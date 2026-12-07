import pytest

from memory.episodic import EpisodicMemory


def test_in_memory_default_unchanged():
    m = EpisodicMemory()
    m.record("a", "obs", "ok")
    assert len(m.recall_recent(5)) == 1


def test_persists_across_restart(tmp_path):
    db = str(tmp_path / "ep.db")
    m = EpisodicMemory(db_path=db)
    first = m.record("act1", "obs1", "archived", {"k": 1})
    m.record("act2", "obs2", "failed")
    m.close()
    m2 = EpisodicMemory(db_path=db)
    assert [e.action for e in m2.recall_recent(10)] == ["act1", "act2"]
    assert m2.log[0].episode_id == first.episode_id
    assert m2.log[0].metadata == {"k": 1}
    assert len(m2.recall_by_outcome("FAIL")) == 1
    m2.close()


def test_appends_after_reload_keep_order(tmp_path):
    db = str(tmp_path / "ep.db")
    m = EpisodicMemory(db_path=db)
    m.record("a", "o", "x")
    m.close()
    m2 = EpisodicMemory(db_path=db)
    m2.record("b", "o", "x")
    m2.close()
    m3 = EpisodicMemory(db_path=db)
    assert [e.action for e in m3.log] == ["a", "b"]
    m3.close()


def test_invalid_n_still_rejected(tmp_path):
    m = EpisodicMemory(db_path=str(tmp_path / "e.db"))
    with pytest.raises(ValueError):
        m.recall_recent(-1)
    m.close()
