"""Episode history. In-memory by default; durable when db_path is given (SQLite, stdlib only)."""

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Episode:
    episode_id: str
    timestamp: float
    action: str
    observation: str
    outcome: str
    metadata: Dict = field(default_factory=dict)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id TEXT NOT NULL UNIQUE,
    timestamp REAL NOT NULL,
    action TEXT NOT NULL,
    observation TEXT NOT NULL,
    outcome TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
)
"""


class EpisodicMemory:
    def __init__(self, db_path: Optional[str] = None):
        self.log: List[Episode] = []
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        if db_path:
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(_SCHEMA)
            self._conn.commit()
            self._load()

    def _load(self) -> None:
        rows = self._conn.execute(
            "SELECT episode_id, timestamp, action, observation, outcome, metadata "
            "FROM episodes ORDER BY seq"
        ).fetchall()
        self.log = [Episode(r[0], r[1], r[2], r[3], r[4], json.loads(r[5])) for r in rows]

    def record(self, action: str, observation: str, outcome: str, metadata: Dict = None) -> Episode:
        ep = Episode(
            episode_id=f"ep_{uuid.uuid4().hex}",
            timestamp=time.time(),
            action=action,
            observation=observation,
            outcome=outcome,
            metadata=metadata or {},
        )
        with self._lock:
            if self._conn is not None:
                self._conn.execute(
                    "INSERT INTO episodes (episode_id, timestamp, action, observation, outcome, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (ep.episode_id, ep.timestamp, ep.action, ep.observation, ep.outcome,
                     json.dumps(ep.metadata, default=str)),
                )
                self._conn.commit()
            self.log.append(ep)
        return ep

    def recall_recent(self, n: int = 10) -> List[Episode]:
        if type(n) is not int or n < 0:
            raise ValueError("n must be a non-negative integer")
        return self.log[-n:] if n else []

    def recall_by_outcome(self, outcome_keyword: str) -> List[Episode]:
        return [e for e in self.log if outcome_keyword.lower() in e.outcome.lower()]

    def export(self) -> str:
        return json.dumps([e.__dict__ for e in self.log], indent=2)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
