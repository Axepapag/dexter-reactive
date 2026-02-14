from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from core.runtime.log_sanitizer import sanitize_for_logs


class TraceWorker:
    """
    Full-fidelity tracer.
    Writes every observed event as raw JSON + receive timestamp with no truncation.
    """

    def __init__(self, bus: EventBus, trace_path: Path, channel_paths: Dict[str, Path] | None = None):
        self.bus = bus
        self.trace_path = trace_path
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self.channel_paths = channel_paths or {}
        for p in self.channel_paths.values():
            p.parent.mkdir(parents=True, exist_ok=True)
        self.queue = self.bus.subscribe("trace_worker", ["*"])
        self.running = False

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            await self._write(event)

    async def _write(self, event: Event) -> None:
        sanitized_event = sanitize_for_logs(event.to_dict())
        record: Dict[str, Any] = {
            "received_at": time.time(),
            "event": sanitized_event,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        channels = self._channels_for_event(event)

        def _append() -> None:
            with self.trace_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            for channel in channels:
                p = self.channel_paths.get(channel)
                if not p:
                    continue
                with p.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")

        await asyncio.to_thread(_append)

    def _channels_for_event(self, event: Event) -> list[str]:
        src = str(event.source_worker or "").strip().lower()
        et = str(event.event_type or "").strip().lower()
        channels: list[str] = []

        if src in {"memory_worker", "embedding_worker"} or et in {
            "structured_knowledge_ready",
            "memory_retrieval_ready",
            "context_injection_ready_full",
            "context_injection_ready_diff",
            "autonomy_tick_memory",
        }:
            channels.append("memory")
        if src == "context_injector_worker":
            channels.append("memory")
        if src.startswith("subconscious") or et.startswith("autonomy_tick_subconscious"):
            channels.append("subconscious")
        if src == "forge_worker" or et in {"forge_request", "tool_result_received"}:
            channels.append("forge")
        return channels

    async def stop(self) -> None:
        self.running = False
