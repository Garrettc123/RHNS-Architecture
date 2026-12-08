"""Episode history: in-process by default, durable and tenant-scoped with a store.

``EpisodicMemory()`` keeps the original process-local behaviour. Passing a
``SQLiteMemoryStore`` makes every record durable across restarts and scoped to
``tenant_id``; reads only ever return that tenant's episodes.
"""

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, List, Optional

from memory.store import validate_tenant_id

if TYPE_CHECKING:
    from memory.store import SQLiteMemoryStore


@dataclass
class Episode:
    episode_id: str
    timestamp: float
    action: str
    observation: str
    outcome: str
    metadata: Dict = field(default_factory=dict)


class EpisodicMemory:
    def __init__(self, store: Optional["SQLiteMemoryStore"] = None,
                 tenant_id: str = "default"):
        self.tenant_id = validate_tenant_id(tenant_id)
        self.store = store
        self._log: List[Episode] = []

    @property
    def persistent(self) -> bool:
        return self.store is not None and self.store.persistent

    @property
    def log(self) -> List[Episode]:
        if self.store is None:
            return self._log
        return [Episode(**row) for row in self.store.all(self.tenant_id)]

    def record(self, action: str, observation: str, outcome: str, metadata: Dict = None) -> Episode:
        ep = Episode(
            episode_id=f"ep_{uuid.uuid4().hex}",
            timestamp=time.time(),
            action=action,
            observation=observation,
            outcome=outcome,
            metadata=metadata or {},
        )
        if self.store is None:
            self._log.append(ep)
        else:
            self.store.append(
                self.tenant_id, ep.episode_id, ep.timestamp, ep.action,
                ep.observation, ep.outcome, ep.metadata,
            )
        return ep

    def recall_recent(self, n: int = 10) -> List[Episode]:
        if type(n) is not int or n < 0:
            raise ValueError("n must be a non-negative integer")
        if not n:
            return []
        if self.store is None:
            return self._log[-n:]
        return [Episode(**row) for row in self.store.recent(self.tenant_id, n)]

    def recall_by_outcome(self, outcome_keyword: str) -> List[Episode]:
        if self.store is None:
            return [e for e in self._log if outcome_keyword.lower() in e.outcome.lower()]
        return [Episode(**row) for row in self.store.by_outcome(self.tenant_id, outcome_keyword)]

    def export(self) -> str:
        return json.dumps([e.__dict__ for e in self.log], indent=2)
