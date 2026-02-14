from __future__ import annotations

import asyncio
import time
from collections import Counter, deque
from typing import Any, Deque, Dict

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event


class RuntimeTraceSummaryWorker:
    """
    Maintains a short rolling view of runtime activity and emits compact summaries
    during injection boundaries so trace context stays high-signal and token-light.
    """

    def __init__(self, bus: EventBus, window_size: int = 200):
        self.bus = bus
        self.window_size = max(50, int(window_size))
        self.queue = self.bus.subscribe("runtime_trace_summary_worker", ["*"])
        self.running = False
        self.window: Deque[Dict[str, Any]] = deque(maxlen=self.window_size)

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            self._record(event)
            if event.event_type == "context_injection_ready_full":
                await self._emit_summary(parent=event)

    def _record(self, event: Event) -> None:
        if event.event_type == "runtime_trace_summary_patch":
            return
        p = event.payload or {}
        ok = p.get("ok") if isinstance(p, dict) else None
        self.window.append(
            {
                "event_type": event.event_type,
                "source_worker": event.source_worker,
                "ok": ok,
                "ts": event.ts,
            }
        )

    async def _emit_summary(self, parent: Event) -> None:
        if not self.window:
            return
        by_type = Counter(r["event_type"] for r in self.window)
        by_source = Counter(r["source_worker"] for r in self.window)
        failed = [r for r in self.window if r.get("ok") is False]
        recent = list(self.window)[-12:]

        summary = {
            "trace_type": "runtime_summary",
            "window_events": len(self.window),
            "top_event_types": by_type.most_common(10),
            "top_sources": by_source.most_common(10),
            "failed_events": len(failed),
            "recent_events": recent,
            "dropped_events": self.bus.dropped_events,
            "ts": time.time(),
        }
        await self.bus.publish(
            Event(
                event_type="runtime_trace_summary_patch",
                source_worker="runtime_trace_summary_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=summary,
            )
        )

    async def stop(self) -> None:
        self.running = False
