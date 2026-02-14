from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class Event:
    event_type: str
    source_worker: str
    payload: Dict[str, Any]
    priority: str = "normal"
    correlation_id: Optional[str] = None
    causation_id: Optional[str] = None
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "source_worker": self.source_worker,
            "payload": self.payload,
            "priority": self.priority,
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Event":
        return cls(
            event_type=data["event_type"],
            source_worker=data["source_worker"],
            payload=data.get("payload") or {},
            priority=data.get("priority", "normal"),
            correlation_id=data.get("correlation_id"),
            causation_id=data.get("causation_id"),
            event_id=data.get("event_id", str(uuid.uuid4())),
            ts=float(data.get("ts", time.time())),
        )
