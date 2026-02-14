from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from providers.manager import SlotManager


class MemoryWorker:
    def __init__(self, bus: EventBus, slots: SlotManager):
        self.bus = bus
        self.slots = slots
        self.queue = self.bus.subscribe(
            "memory_worker",
            [
                "context_injection_ready_diff",
                "subconscious_insight",
                "memory_direct_input",
                "memory_hard_error",
                "memory_processing_resumed",
            ],
        )
        self.running = False
        self.paused = False
        self.bucket: List[Dict[str, Any]] = []

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            if event.event_type == "memory_hard_error":
                self.paused = True
                continue
            if event.event_type == "memory_processing_resumed":
                self.paused = False
                await self._drain_bucket()
                continue

            if event.event_type == "context_injection_ready_diff":
                diff = (event.payload or {}).get("bundle_diff") or {}
                if self.paused:
                    self.bucket.append({"type": "diff", "value": diff, "event": event})
                    continue
                await self._structure_and_emit(diff=diff, parent=event)
            elif event.event_type == "subconscious_insight":
                sub_payload = (event.payload or {})
                if self.paused:
                    self.bucket.append({"type": "sub", "value": sub_payload, "event": event})
                    continue
                await self._structure_and_emit(diff={"subconscious": sub_payload}, parent=event)
            elif event.event_type == "memory_direct_input":
                text = str((event.payload or {}).get("message", "")).strip()
                if not text:
                    continue
                if self.paused:
                    self.bucket.append({"type": "memory_direct", "value": text, "event": event})
                    continue
                await self.ingest_direct_text(text=text, parent=event)

    async def _drain_bucket(self) -> None:
        if not self.bucket:
            return
        rows = list(self.bucket)
        self.bucket.clear()
        for row in rows:
            if self.paused:
                self.bucket.extend(rows[rows.index(row):])
                return
            event = row.get("event")
            if not isinstance(event, Event):
                continue
            if row.get("type") == "diff":
                await self._structure_and_emit(diff=row.get("value") or {}, parent=event)
            elif row.get("type") == "sub":
                await self._structure_and_emit(diff={"subconscious": row.get("value") or {}}, parent=event)
            elif row.get("type") == "memory_direct":
                await self.ingest_direct_text(text=str(row.get("value") or ""), parent=event)

    async def _structure_and_emit(self, *, diff: Dict[str, Any], parent: Event) -> None:
        safe_diff = diff if isinstance(diff, dict) else {"raw_diff": diff}
        prompt = (
            "Break the input into structured knowledge JSON. Return strict JSON object with keys: "
            "facts, triples, entities, patterns, episodes, relationships. "
            "Schema: "
            "{\"facts\":[{\"text\":\"...\",\"importance\":0.0,\"ts\":0.0}],"
            "\"triples\":[{\"subject\":\"...\",\"predicate\":\"...\",\"object\":\"...\",\"importance\":0.0,\"ts\":0.0}],"
            "\"entities\":[{\"name\":\"...\",\"type\":\"...\",\"description\":\"...\",\"importance\":0.0,\"ts\":0.0}],"
            "\"patterns\":[{\"text\":\"...\",\"importance\":0.0,\"ts\":0.0}],"
            "\"episodes\":[{\"text\":\"...\",\"importance\":0.0,\"ts\":0.0}],"
            "\"relationships\":[{\"source\":\"...\",\"target\":\"...\",\"relation\":\"...\",\"evidence\":\"...\",\"importance\":0.0,\"ts\":0.0}]}."
        )
        result = await self.slots.generate(
            "memory",
            user_text="Structure this diff for long-term knowledge.",
            context_payload=safe_diff,
            extra_system=prompt,
        )
        structured = self._fallback_structure(safe_diff)
        if result.get("ok"):
            try:
                parsed = json.loads(result.get("text", ""))
                if isinstance(parsed, dict):
                    structured = self._normalize_structure(parsed)
            except Exception:
                pass

        await self.bus.publish(
            Event(
                event_type="structured_knowledge_ready",
                source_worker="memory_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "structured": structured,
                    "criteria": self._criteria_from_diff(safe_diff),
                    "ts": time.time(),
                },
            )
        )

    async def ingest_direct_text(self, *, text: str, parent: Event) -> None:
        """
        Direct Dexter->Memory entry point.
        Keeps runtime non-blocking while allowing imperative-style calls.
        """
        body = str(text or "").strip()
        if not body:
            return
        diff = {
            "layers": {
                "recent_conversation_history": [
                    {
                        "content": {
                            "role": "dexter",
                            "speaker": "dexter_worker",
                            "text": body,
                        },
                        "ts": time.time(),
                    }
                ]
            }
        }
        await self._structure_and_emit(diff=diff, parent=parent)

    def _criteria_from_diff(self, diff: Dict[str, Any]) -> Dict[str, Any]:
        safe_diff = diff if isinstance(diff, dict) else {"raw_diff": diff}

        mission_chunks: List[str] = []
        for item in self._layer_items(safe_diff, "mission_and_objectives", limit=2):
            content = self._item_content(item)
            mission_chunks.append(self._to_text(content, max_len=360))

        convo_chunks: List[str] = []
        for item in self._layer_items(safe_diff, "recent_conversation_history", limit=20):
            content = self._item_content(item)
            if isinstance(content, dict):
                speaker = self._to_text(content.get("speaker") or content.get("role"), max_len=40)
                txt = self._to_text(content.get("text") or content, max_len=260)
                line = f"{speaker}: {txt}" if speaker else txt
            else:
                line = self._to_text(content, max_len=260)
            if line:
                convo_chunks.append(line)

        structured_chunks: List[str] = []
        for layer_name in (
            "structured_facts",
            "structured_triples",
            "structured_entities",
            "structured_patterns",
            "structured_episodes",
            "structured_relationships",
            "dexter_personal_log",
        ):
            for item in self._layer_items(safe_diff, layer_name, limit=4):
                content = self._item_content(item)
                txt = self._to_text(content, max_len=280)
                if txt:
                    structured_chunks.append(f"{layer_name}: {txt}")

        tool_chunks: List[str] = []
        for item in self._layer_items(safe_diff, "tool_activity", limit=8):
            content = self._item_content(item)
            txt = self._to_text(content, max_len=320)
            if txt:
                tool_chunks.append(txt)

        sections: List[str] = []
        if mission_chunks:
            sections.append("Mission/Objectives: " + " | ".join([m for m in mission_chunks if m]))
        if convo_chunks:
            sections.append("Conversation: " + " | ".join(convo_chunks))
        if structured_chunks:
            sections.append("Structured Context: " + " | ".join(structured_chunks))
        if tool_chunks:
            sections.append("Tool Context: " + " | ".join(tool_chunks))
        if not sections:
            sections.append("Diff: " + self._to_text(safe_diff, max_len=900))

        query_text = "\n".join(sections)
        return {
            "query_text": query_text[:2200],
            "mission_text": " | ".join(mission_chunks)[:500],
            "conversation_text": " | ".join(convo_chunks)[:900],
            "structured_text": " | ".join(structured_chunks + tool_chunks)[:900],
        }

    def _fallback_structure(self, diff: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
        safe_diff = diff if isinstance(diff, dict) else {"raw_diff": diff}
        now = time.time()
        text = self._to_text(safe_diff, max_len=1000)
        criteria_text = self._to_text(self._criteria_from_diff(safe_diff).get("query_text", ""), max_len=420)
        return {
            "facts": [{"text": text[:500], "importance": 0.7, "ts": now}],
            "triples": [],
            "entities": [],
            "patterns": [{"text": criteria_text or text[:300], "importance": 0.6, "ts": now}],
            "episodes": [{"text": text[:500], "importance": 0.65, "ts": now}],
            "relationships": [],
        }

    def _normalize_structure(self, structured: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        defaults = {
            "facts": 0.7,
            "triples": 0.7,
            "entities": 0.65,
            "patterns": 0.6,
            "episodes": 0.65,
            "relationships": 0.65,
        }
        out: Dict[str, Any] = dict(structured)
        for key in ("facts", "triples", "entities", "patterns", "episodes", "relationships"):
            raw = out.get(key)
            if not isinstance(raw, list):
                out[key] = []
                continue
            normalized: List[Dict[str, Any]] = []
            for item in raw:
                if isinstance(item, dict):
                    row = dict(item)
                elif item is None:
                    continue
                else:
                    row = {"text": self._to_text(item, max_len=300)}
                row.setdefault("importance", defaults[key])
                row.setdefault("ts", now)
                normalized.append(row)
            out[key] = normalized
        return out

    def _layer_items(self, diff: Dict[str, Any], layer_name: str, limit: int) -> List[Any]:
        layers = diff.get("layers")
        raw: Any = None
        if isinstance(layers, dict):
            raw = layers.get(layer_name)
        if raw is None:
            raw = diff.get(layer_name)
        if isinstance(raw, list):
            items: List[Any] = list(raw)
        elif isinstance(raw, dict):
            items = [raw]
        else:
            return []

        if len(items) > 1:
            def _ts(v: Any) -> float:
                if isinstance(v, dict):
                    try:
                        return float(v.get("ts", 0.0))
                    except Exception:
                        return 0.0
                return 0.0

            items.sort(key=_ts, reverse=True)
        return items[: max(1, limit)]

    def _item_content(self, item: Any) -> Any:
        if isinstance(item, dict) and "content" in item:
            return item.get("content")
        return item

    def _to_text(self, value: Any, max_len: int = 320) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            text = value.strip()
        else:
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except Exception:
                text = str(value)
        compact = " ".join(text.split())
        return compact[:max_len]

    async def stop(self) -> None:
        self.running = False
