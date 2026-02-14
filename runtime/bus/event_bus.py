from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Dict, List, Set

from core.runtime.bus.event_log import EventLog
from core.runtime.bus.events import Event


@dataclass
class Subscription:
    name: str
    event_types: Set[str]
    queue: asyncio.Queue

    def matches(self, event_type: str) -> bool:
        return "*" in self.event_types or event_type in self.event_types


class EventBus:
    def __init__(self, event_log: EventLog, queue_size: int = 2000):
        self._event_log = event_log
        self._queue_size = queue_size
        self._subs: Dict[str, Subscription] = {}
        self._dropped = 0

    def subscribe(self, name: str, event_types: List[str]) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)
        sub = Subscription(name=name, event_types=set(event_types), queue=q)
        self._subs[name] = sub
        return q

    def unsubscribe(self, name: str) -> None:
        self._subs.pop(name, None)

    async def publish(self, event: Event) -> None:
        await self._event_log.append(event)
        for sub in self._subs.values():
            if not sub.matches(event.event_type):
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                self._dropped += 1

    @property
    def dropped_events(self) -> int:
        return self._dropped
