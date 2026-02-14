from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from core.runtime.config import get_runtime_section, get_storage_paths, load_context_layers_config
from core.memory.importance import build_focus_text, compute_situational_importance


@dataclass
class _LayerItem:
    id: str
    event_id: str
    source: str
    content: Any
    importance: float
    ts: float
    tokens: int
    version: int
    canonical_hash: str
    expires_at: float | None = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "source": self.source,
            "content": self.content,
            "importance": self.importance,
            "ts": self.ts,
            "tokens": self.tokens,
            "version": self.version,
            "canonical_hash": self.canonical_hash,
            "expires_at": self.expires_at,
        }


def _estimate_tokens(content: Any) -> int:
    try:
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
    except Exception:
        text = str(content)
    return max(1, len(text) // 4)


class ContextInjectorWorker:
    """
    Shared context bundle manager.

    - Single ingestion gate for context data.
    - Layered token budgets with importance eviction.
    - Canonical-hash dedupe per layer.
    - Full bundle and diff emissions for model-targeted injections.
    """

    def __init__(self, bus: EventBus):
        self.bus = bus
        self.running = False
        self.queue = self.bus.subscribe(
            "context_injector_worker",
            [
                "user_input_received",
                "user_facing_output",
                "dexter_direct_input",
                "memory_direct_input",
                "forge_request",
                "tool_result_received",
                "subconscious_insight",
                "structured_knowledge_ready",
                "memory_retrieval_ready",
                "runtime_trace_summary_patch",
                "mission_objectives_patch",
                "situational_awareness_patch",
                "dexter_personal_log_update",
                "dexter_worker_error",
                "memory_hard_error",
                "memory_processing_paused",
                "memory_processing_resumed",
                "autonomy_tick",
            ],
        )
        self._version = 0
        self._last_diff_version: Dict[str, int] = {}
        self._bundle_max_tokens = 100000
        self._layer_priority: Dict[str, int] = {}
        self._layer_caps: Dict[str, int] = {}
        self._layer_percent: Dict[str, float] = {}
        self._slot_caps: Dict[str, int] = {}
        self._layers: Dict[str, List[_LayerItem]] = {}
        self._layer_hash_index: Dict[str, Dict[str, str]] = {}
        self._persist_lock = asyncio.Lock()
        self._persist_task: asyncio.Task | None = None
        self._conversation_max_entries = 80
        self._tool_activity_index: Dict[str, str] = {}
        self._load_layers_cfg()
        self._persist_path = self._resolve_persist_path()
        self._load_persisted_snapshot()
        self._seed_frozen_invariants()

    def _resolve_persist_path(self) -> Path:
        storage = get_storage_paths()
        data_root = Path(str(storage.get("data_root", "data")))
        if not data_root.is_absolute():
            data_root = Path.cwd() / data_root
        data_root.mkdir(parents=True, exist_ok=True)
        snap_name = str(storage.get("context_snapshot", "context_snapshot.json"))
        snap_path = Path(snap_name)
        if not snap_path.is_absolute():
            snap_path = data_root / snap_path
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        return snap_path

    def _load_layers_cfg(self) -> None:
        cfg = load_context_layers_config()
        bundle = cfg.get("bundle") if isinstance(cfg, dict) else {}
        if not isinstance(bundle, dict):
            bundle = {}
        self._bundle_max_tokens = int(bundle.get("max_tokens", 100000) or 100000)
        self._slot_caps = dict((cfg.get("slot_injection_caps") or {})) if isinstance(cfg, dict) else {}
        layers = cfg.get("layers") if isinstance(cfg, dict) else []
        if not isinstance(layers, list):
            layers = []

        for row in layers:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name", "")).strip()
            if not name:
                continue
            pct = float(row.get("percent", 0.0) or 0.0)
            cap = max(1, int((pct / 100.0) * self._bundle_max_tokens))
            self._layer_caps[name] = cap
            self._layer_percent[name] = pct
            self._layer_priority[name] = int(row.get("priority", 9999) or 9999)
            self._layers.setdefault(name, [])
            self._layer_hash_index.setdefault(name, {})

    def _load_persisted_snapshot(self) -> None:
        if not self._persist_path.exists():
            return
        try:
            data = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        self._version = int(data.get("version", 0) or 0)
        layers = data.get("layers") if isinstance(data.get("layers"), dict) else {}
        for layer_name, raw_items in layers.items():
            if layer_name not in self._layers or not isinstance(raw_items, list):
                continue
            restored: List[_LayerItem] = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                try:
                    row = _LayerItem(
                        id=str(item.get("id") or uuid.uuid4().hex),
                        event_id=str(item.get("event_id") or ""),
                        source=str(item.get("source") or ""),
                        content=item.get("content"),
                        importance=float(item.get("importance", 0.5) or 0.5),
                        ts=float(item.get("ts", time.time()) or time.time()),
                        tokens=int(item.get("tokens", 1) or 1),
                        version=int(item.get("version", 0) or 0),
                        canonical_hash=str(item.get("canonical_hash") or ""),
                        expires_at=float(item.get("expires_at")) if item.get("expires_at") is not None else None,
                    )
                except Exception:
                    continue
                if row.expires_at is not None and row.expires_at <= time.time():
                    continue
                if not row.canonical_hash:
                    row.canonical_hash = self._canonical_hash(layer=layer_name, source=row.source, content=row.content)
                restored.append(row)
                self._layer_hash_index[layer_name][row.canonical_hash] = row.id
            self._layers[layer_name] = restored
            self._evict_layer(layer_name)

    def _seed_frozen_invariants(self) -> None:
        if "frozen_system_invariants" not in self._layers:
            return
        payload = {
            "runtime_identity": {
                "instance_id": str(uuid.uuid4()),
                "boot_ts": time.time(),
                "environment": "local_runtime",
            },
            "paths_and_workspace": {
                "cwd": str(Path.cwd()),
                "repo_root": str(Path.cwd()),
                "key_paths": {
                    "configs": "configs",
                    "core": "core",
                    "forge": "forge",
                    "data": "data",
                },
            },
            "architecture_map": {
                "dexter": "user-facing orchestrator",
                "subconscious_a": "parallel risk-analysis worker",
                "subconscious_b": "parallel strategy worker",
                "memory": "structuring + persistence + retrieval pipeline",
                "forge": "execution specialist for tool calls",
            },
            "capability_registry": {
                "intent_to_execution": "Dexter states intent plainly; Forge plans and executes.",
                "available_capability_domains": [
                    "ui_automation",
                    "internet_research_and_browser_ops",
                    "database_ops",
                    "file_ops",
                    "api_and_websocket_ops",
                    "android_studio_ops",
                    "system_diagnostics_and_process_ops",
                ],
                "strategy_hint": "When blocked, choose a capability domain and delegate to Forge.",
            },
            "interfaces_and_endpoints": {
                "http_api": "core/runtime/app/api_server.py",
                "ws_trace_routes": ["/ws/trace/user", "/ws/trace/forge", "/ws/trace/memory", "/ws/trace/subconscious", "/ws/trace/internal"],
            },
        }
        self._stage_item(
            layer="frozen_system_invariants",
            source="context_injector_worker",
            content=payload,
            importance=1.0,
            event_id=f"frozen:{uuid.uuid4().hex}",
            ts=time.time(),
        )

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            await self._handle(event)

    async def _handle(self, event: Event) -> None:
        et = str(event.event_type or "")
        p = event.payload or {}

        if et == "user_input_received":
            text = str(p.get("text", "")).strip()
            if text:
                self._stage_conversation(role="user", speaker=event.source_worker, text=text, event=event)
            await self._emit_full(parent=event, trigger="user_input", target="all", slot="dexter")
            await self._emit_diff(parent=event, trigger="user_input", target="memory", slot="memory")
            self._schedule_persist()
            return

        if et == "user_facing_output":
            text = str(p.get("text", "")).strip()
            trigger = str(p.get("trigger", "")).strip().lower()
            # Keep only direct chat turns in conversation history; autonomy chatter is context noise.
            if text and trigger in {"user_input", "dexter_direct_input"}:
                self._stage_conversation(role="assistant", speaker="dexter", text=text, event=event)
            self._schedule_persist()
            return

        if et == "dexter_direct_input":
            text = str(p.get("message", "")).strip()
            speaker = str(p.get("source") or event.source_worker or "subconscious")
            if text:
                self._stage_conversation(role="assistant", speaker=speaker, text=text, event=event)
            await self._emit_full(parent=event, trigger="dexter_direct_input", target="dexter", slot="dexter")
            self._schedule_persist()
            return

        if et == "memory_direct_input":
            text = str(p.get("message", "")).strip()
            speaker = str(p.get("source") or event.source_worker or "memory")
            if text:
                self._stage_conversation(role="assistant", speaker=speaker, text=text, event=event)
            await self._emit_diff(parent=event, trigger="memory_direct_input", target="memory", slot="memory")
            self._schedule_persist()
            return

        if et == "subconscious_insight":
            text = str(p.get("insight", "")).strip()
            speaker = str(p.get("worker") or event.source_worker)
            response_channel = str(p.get("response_channel", "")).strip()
            # Keep autonomous subconscious chatter out of primary user conversation history.
            if text and response_channel:
                self._stage_conversation(role="assistant", speaker=speaker, text=text, event=event)
            self._schedule_persist()
            return

        if et == "mission_objectives_patch":
            self._stage_item(
                layer="mission_and_objectives",
                source=event.source_worker,
                content={
                    "mission": p.get("mission"),
                    "sub_objectives": p.get("sub_objectives") or [],
                    "importance": p.get("importance", 0.95),
                    "ts": p.get("ts", event.ts),
                },
                importance=float(p.get("importance", 0.95) or 0.95),
                event_id=event.event_id,
                ts=event.ts,
            )
            self._schedule_persist()
            return

        if et == "situational_awareness_patch":
            importance = float(p.get("importance", 0.6) or 0.6)
            self._stage_item(
                layer="frozen_system_invariants",
                source=event.source_worker,
                content={
                    "update": bool(p.get("update", False)),
                    "summary": p.get("summary", ""),
                    "add": p.get("add") or [],
                    "remove": p.get("remove") or [],
                    "modify": p.get("modify") or [],
                    "ts": p.get("ts", event.ts),
                },
                importance=importance,
                event_id=event.event_id,
                ts=event.ts,
            )
            self._schedule_persist()
            return

        if et == "forge_request":
            corr = str(event.correlation_id or event.event_id)
            self._upsert_tool_activity(
                tool_call_id=corr,
                source=event.source_worker,
                intent=str(p.get("intent", "")).strip(),
                status="pending",
                detail={"request": p, "ts": p.get("ts", event.ts)},
                event=event,
            )
            self._schedule_persist()
            return

        if et == "tool_result_received":
            corr = str(event.correlation_id or event.causation_id or event.event_id)
            status = "complete" if bool(p.get("ok")) else "failed"
            self._upsert_tool_activity(
                tool_call_id=corr,
                source=event.source_worker,
                intent=str(p.get("intent", "")).strip(),
                status=status,
                detail={"result": p, "ts": p.get("ts", event.ts)},
                event=event,
            )
            self._schedule_persist()
            return

        if et == "structured_knowledge_ready":
            structured = p.get("structured") if isinstance(p.get("structured"), dict) else {}
            retrieval_cfg = get_runtime_section("memory_retrieval", {})
            should_stage_raw = bool((retrieval_cfg or {}).get("stage_raw_structured_into_context", False))
            if should_stage_raw:
                self._stage_structured_payload(structured=structured, source=event.source_worker, parent_event=event)
            self._schedule_persist()
            return

        if et == "memory_retrieval_ready":
            hits = p.get("hits") if isinstance(p.get("hits"), list) else []
            criteria = p.get("criteria") if isinstance(p.get("criteria"), dict) else {}
            self._stage_retrieval_hits(
                hits=hits,
                source=event.source_worker,
                parent_event=event,
                criteria=criteria,
            )
            self._schedule_persist()
            return

        if et in {"dexter_worker_error", "memory_hard_error", "memory_processing_paused", "memory_processing_resumed"}:
            sev = "error" if et in {"dexter_worker_error", "memory_hard_error"} else "info"
            self._stage_item(
                layer="runtime_errors_and_health",
                source=event.source_worker,
                content={"event_type": et, "severity": sev, "payload": p, "ts": p.get("ts", event.ts)},
                importance=0.95 if sev == "error" else 0.7,
                event_id=event.event_id,
                ts=event.ts,
            )
            if et == "memory_hard_error":
                self._stage_item(
                    layer="pending_repairs_and_recovery",
                    source=event.source_worker,
                    content={
                        "component": "memory_pipeline",
                        "status": "open",
                        "error": p,
                        "recommended_action": "repair_memory_component_and_resume",
                        "ts": p.get("ts", event.ts),
                    },
                    importance=0.97,
                    event_id=f"repair:{event.event_id}",
                    ts=event.ts,
                )
            self._schedule_persist()
            return

        if et == "dexter_personal_log_update":
            self._stage_item(
                layer="dexter_personal_log",
                source=event.source_worker,
                content=p,
                importance=float(p.get("importance", 0.8) or 0.8),
                event_id=event.event_id,
                ts=event.ts,
            )
            self._schedule_persist()
            return

        if et == "runtime_trace_summary_patch":
            self._stage_item(
                layer="runtime_errors_and_health",
                source=event.source_worker,
                content={"event_type": et, "payload": p, "ts": p.get("ts", event.ts)},
                importance=0.65,
                event_id=event.event_id,
                ts=event.ts,
            )
            self._schedule_persist()
            return

        if et == "autonomy_tick":
            trigger = str(p.get("trigger", "autonomy_tick")).strip() or "autonomy_tick"
            target = str(p.get("target", "")).strip() or "target"
            slot = str(p.get("slot", target)).strip() or target
            emit_full = bool(p.get("emit_full", True))
            emit_diff = bool(p.get("emit_diff", False))
            if emit_full:
                await self._emit_full(parent=event, trigger=trigger, target=target, slot=slot)
            if emit_diff:
                await self._emit_diff(parent=event, trigger=trigger, target=target, slot=slot)
            self._schedule_persist()

    def _stage_conversation(self, *, role: str, speaker: str, text: str, event: Event) -> None:
        self._stage_item(
            layer="recent_conversation_history",
            source=speaker,
            content={
                "role": role,
                "speaker": speaker,
                "text": text,
                "turn_event_id": event.correlation_id or event.event_id,
                "ts": event.ts,
            },
            importance=0.95 if role == "user" else 0.9,
            event_id=event.event_id,
            ts=event.ts,
        )
        rows = self._layers.get("recent_conversation_history") or []
        if len(rows) > self._conversation_max_entries:
            rows.sort(key=lambda r: r.ts)
            to_remove = rows[:-self._conversation_max_entries]
            keep = rows[-self._conversation_max_entries:]
            self._layers["recent_conversation_history"] = keep
            idx = self._layer_hash_index.get("recent_conversation_history", {})
            for old in to_remove:
                idx.pop(old.canonical_hash, None)

    def _stage_structured_payload(self, *, structured: Dict[str, Any], source: str, parent_event: Event) -> None:
        mapping = {
            "facts": "structured_facts",
            "triples": "structured_triples",
            "entities": "structured_entities",
            "patterns": "structured_patterns",
            "episodes": "structured_episodes",
            "relationships": "structured_relationships",
        }
        for src_key, dst_layer in mapping.items():
            rows = structured.get(src_key)
            if not isinstance(rows, list):
                continue
            for row in rows[:80]:
                if not isinstance(row, dict):
                    continue
                imp = float(row.get("importance", 0.7) or 0.7)
                self._stage_item(
                    layer=dst_layer,
                    source=source,
                    content=row,
                    importance=imp,
                    event_id=f"{parent_event.event_id}:{src_key}:{uuid.uuid4().hex[:8]}",
                    ts=parent_event.ts,
                )

    def _stage_retrieval_hits(
        self,
        *,
        hits: List[Any],
        source: str,
        parent_event: Event,
        criteria: Dict[str, Any] | None = None,
    ) -> None:
        type_to_layer = {
            "fact": "structured_facts",
            "triple": "structured_triples",
            "entity": "structured_entities",
            "pattern": "structured_patterns",
            "episode": "structured_episodes",
            "relationship": "structured_relationships",
        }
        focus_text = self._build_retrieval_focus_text(criteria=criteria)
        importance_cfg = get_runtime_section("memory_importance", {})
        now_ts = time.time()
        for hit in hits[:30]:
            if not isinstance(hit, dict):
                continue
            item_type = str(hit.get("item_type", "")).strip().lower()
            layer = type_to_layer.get(item_type)
            if not layer:
                continue
            payload = dict(hit.get("payload")) if isinstance(hit.get("payload"), dict) else {"text": hit.get("text")}
            record_ref = str(hit.get("record_ref") or payload.get("record_ref", "")).strip()
            if record_ref:
                payload["record_ref"] = record_ref
            base_imp = float(hit.get("importance", payload.get("importance", 0.72)) or 0.72)
            score = float(hit.get("score", 0.0) or 0.0)
            raw_item_ts = payload.get("ts", hit.get("ts", parent_event.ts))
            try:
                item_ts = float(raw_item_ts)
            except Exception:
                item_ts = float(parent_event.ts)
            imp = compute_situational_importance(
                item_payload=payload,
                retrieval_score=score,
                base_importance=base_imp,
                item_ts=item_ts,
                focus_text=focus_text,
                config=importance_cfg if isinstance(importance_cfg, dict) else {},
                now=now_ts,
            )
            self._stage_item(
                layer=layer,
                source=source,
                content=payload,
                importance=imp,
                event_id=f"{parent_event.event_id}:retrieval:{item_type}:{uuid.uuid4().hex[:8]}",
                ts=parent_event.ts,
                replace_importance=True,
            )

    def _build_retrieval_focus_text(self, *, criteria: Dict[str, Any] | None = None) -> str:
        mission_text = self._layer_focus_text("mission_and_objectives", limit=3)
        conversation_text = self._conversation_focus_text(limit=10)
        problem_text = " | ".join(
            [
                self._layer_focus_text("runtime_errors_and_health", limit=5),
                self._layer_focus_text("pending_repairs_and_recovery", limit=5),
                self._layer_focus_text("tool_activity", limit=8),
            ]
        )
        return build_focus_text(
            criteria=criteria if isinstance(criteria, dict) else {},
            mission_text=mission_text,
            conversation_text=conversation_text,
            problem_text=problem_text,
        )

    def _layer_focus_text(self, layer: str, *, limit: int = 4) -> str:
        rows = list(self._layers.get(layer) or [])
        rows.sort(key=lambda r: float(r.ts), reverse=True)
        chunks: List[str] = []
        for row in rows[: max(1, limit)]:
            text = self._content_to_text(row.content, max_chars=520)
            if text:
                chunks.append(text)
        return " | ".join(chunks)[:3000]

    def _conversation_focus_text(self, *, limit: int = 10) -> str:
        rows = list(self._layers.get("recent_conversation_history") or [])
        rows.sort(key=lambda r: float(r.ts), reverse=True)
        chunks: List[str] = []
        for row in rows:
            content = row.content if isinstance(row.content, dict) else {}
            text = self._content_to_text(content.get("text"), max_chars=360)
            if not text:
                continue
            role = str(content.get("role", "")).strip().lower()
            if role and role not in {"user", "assistant"}:
                continue
            speaker = str(content.get("speaker", "")).strip() or role or "turn"
            chunks.append(f"{speaker}: {text}")
            if len(chunks) >= max(1, limit):
                break
        return " | ".join(chunks)[:3000]

    def _content_to_text(self, content: Any, *, max_chars: int = 520) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, dict):
            for key in ("text", "summary", "mission", "query_text", "reason", "error", "intent"):
                value = content.get(key)
                if value is None:
                    continue
                compact = " ".join(str(value).split())
                if compact:
                    return compact[:max_chars]
            try:
                text = json.dumps(content, ensure_ascii=False, default=str)
            except Exception:
                text = str(content)
        else:
            try:
                text = json.dumps(content, ensure_ascii=False, default=str)
            except Exception:
                text = str(content)
        return " ".join(str(text).split())[:max_chars]

    def _upsert_tool_activity(
        self,
        *,
        tool_call_id: str,
        source: str,
        intent: str,
        status: str,
        detail: Dict[str, Any],
        event: Event,
    ) -> None:
        layer = "tool_activity"
        content = {
            "tool_call_id": tool_call_id,
            "intent": intent,
            "status": status,
            "detail": detail,
            "ts": event.ts,
        }
        existing_id = self._tool_activity_index.get(tool_call_id)
        if existing_id:
            rows = self._layers.get(layer) or []
            for row in rows:
                if row.id == existing_id:
                    row.content = content
                    row.ts = float(event.ts)
                    row.importance = 0.99 if status == "pending" else 0.86
                    row.tokens = _estimate_tokens(content)
                    row.version = self._version + 1
                    row.canonical_hash = self._canonical_hash(layer=layer, source=source, content=content)
                    self._version += 1
                    self._layer_hash_index[layer][row.canonical_hash] = row.id
                    self._evict_layer(layer)
                    return

        self._stage_item(
            layer=layer,
            source=source,
            content=content,
            importance=0.99 if status == "pending" else 0.86,
            event_id=event.event_id,
            ts=event.ts,
        )
        rows = self._layers.get(layer) or []
        if rows:
            self._tool_activity_index[tool_call_id] = rows[-1].id

    def _canonical_hash(self, *, layer: str, source: str, content: Any) -> str:
        try:
            payload = json.dumps(content, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            payload = str(content)
        base = f"{layer}|{source}|{payload}"
        return hashlib.sha256(base.encode("utf-8", errors="ignore")).hexdigest()

    def _stage_item(
        self,
        *,
        layer: str,
        source: str,
        content: Any,
        importance: float,
        event_id: str,
        ts: float,
        ttl_sec: float | None = None,
        replace_importance: bool = False,
    ) -> None:
        if layer not in self._layers:
            self._layers[layer] = []
            self._layer_priority.setdefault(layer, 9999)
            self._layer_caps.setdefault(layer, max(64, self._bundle_max_tokens // 20))
            self._layer_hash_index.setdefault(layer, {})

        canon = self._canonical_hash(layer=layer, source=source, content=content)
        by_hash = self._layer_hash_index.setdefault(layer, {})
        existing_id = by_hash.get(canon)
        if existing_id:
            for row in self._layers.get(layer, []):
                if row.id == existing_id:
                    row.ts = float(ts)
                    if replace_importance:
                        row.importance = float(importance)
                    else:
                        row.importance = max(float(importance), float(row.importance))
                    row.version = self._version + 1
                    self._version += 1
                    return

        self._version += 1
        row = _LayerItem(
            id=uuid.uuid4().hex,
            event_id=event_id,
            source=source,
            content=content,
            importance=float(importance),
            ts=float(ts),
            tokens=_estimate_tokens(content),
            version=self._version,
            canonical_hash=canon,
            expires_at=(float(ts) + float(ttl_sec)) if ttl_sec and ttl_sec > 0 else None,
        )
        self._layers[layer].append(row)
        by_hash[canon] = row.id
        self._evict_layer(layer)

    def _evict_layer(self, layer: str) -> None:
        now = time.time()
        cap = int(self._layer_caps.get(layer, 1024))
        items = self._layers.get(layer) or []
        alive = [i for i in items if i.expires_at is None or i.expires_at > now]
        items = alive

        if layer == "tool_activity":
            def _tool_key(i: _LayerItem) -> tuple[int, float]:
                status = str((i.content or {}).get("status", "")).strip().lower()
                pending_rank = 0 if status == "pending" else 1
                return (pending_rank, -float(i.ts))
            items.sort(key=_tool_key)
        else:
            items.sort(key=lambda i: (i.importance, i.ts), reverse=True)

        kept: List[_LayerItem] = []
        used = 0
        for item in items:
            if used + item.tokens > cap:
                continue
            kept.append(item)
            used += item.tokens
        self._layers[layer] = kept

        idx = self._layer_hash_index.setdefault(layer, {})
        idx.clear()
        for item in kept:
            idx[item.canonical_hash] = item.id

    def _slot_cap(self, slot: str) -> int:
        try:
            cap = int(self._slot_caps.get(slot, 0) or 0)
        except Exception:
            cap = 0
        if cap > 0:
            return cap
        return max(1024, self._bundle_max_tokens // 4)

    def _build_full(self, max_tokens: int) -> Dict[str, Any]:
        used = 0
        out: Dict[str, List[Dict[str, Any]]] = {}
        layer_order = sorted(self._layers.keys(), key=lambda x: int(self._layer_priority.get(x, 9999)))
        for layer in layer_order:
            if used >= max_tokens:
                break
            layer_cap = self._layer_cap_for_slot(layer, max_tokens)
            remaining = max_tokens - used
            if remaining <= 0:
                break
            layer_cap = min(layer_cap, remaining)
            rows = list(self._layers.get(layer) or [])
            if layer == "tool_activity":
                def _tool_key(i: _LayerItem) -> tuple[int, float]:
                    status = str((i.content or {}).get("status", "")).strip().lower()
                    pending_rank = 0 if status == "pending" else 1
                    return (pending_rank, -float(i.ts))
                rows.sort(key=_tool_key)
            elif layer == "recent_conversation_history":
                # Keep newest turns under cap, then emit oldest->newest for stable chronology.
                rows.sort(key=lambda i: float(i.ts), reverse=True)
            else:
                rows.sort(key=lambda i: (i.importance, i.ts), reverse=True)
            kept: List[Dict[str, Any]] = []
            layer_used = 0
            for item in rows:
                if layer_used + item.tokens > layer_cap:
                    continue
                kept.append(item.to_dict())
                layer_used += item.tokens
            if layer == "recent_conversation_history":
                kept.sort(key=lambda x: float(x.get("ts", 0.0) or 0.0))
            if kept:
                out[layer] = kept
                used += layer_used
        return {
            "version": self._version,
            "layers": out,
            "used_tokens": used,
            "max_tokens": max_tokens,
        }

    def _build_diff(self, previous_version: int, max_tokens: int) -> Dict[str, Any]:
        if previous_version >= self._version:
            return {
                "version": self._version,
                "layers": {},
                "used_tokens": 0,
                "max_tokens": max_tokens,
            }
        used = 0
        out: Dict[str, List[Dict[str, Any]]] = {}
        layer_order = sorted(self._layers.keys(), key=lambda x: int(self._layer_priority.get(x, 9999)))
        for layer in layer_order:
            if used >= max_tokens:
                break
            layer_cap = self._layer_cap_for_slot(layer, max_tokens)
            remaining = max_tokens - used
            if remaining <= 0:
                break
            layer_cap = min(layer_cap, remaining)
            rows = [x for x in (self._layers.get(layer) or []) if x.version > previous_version]
            if layer == "tool_activity":
                def _tool_key(i: _LayerItem) -> tuple[int, float]:
                    status = str((i.content or {}).get("status", "")).strip().lower()
                    pending_rank = 0 if status == "pending" else 1
                    return (pending_rank, -float(i.ts))
                rows.sort(key=_tool_key)
            elif layer == "recent_conversation_history":
                rows.sort(key=lambda i: float(i.ts), reverse=True)
            else:
                rows.sort(key=lambda i: (i.importance, i.ts), reverse=True)
            kept: List[Dict[str, Any]] = []
            layer_used = 0
            for item in rows:
                if layer_used + item.tokens > layer_cap:
                    continue
                kept.append(item.to_dict())
                layer_used += item.tokens
            if layer == "recent_conversation_history":
                kept.sort(key=lambda x: float(x.get("ts", 0.0) or 0.0))
            if kept:
                out[layer] = kept
                used += layer_used
        return {
            "version": self._version,
            "layers": out,
            "used_tokens": used,
            "max_tokens": max_tokens,
        }

    def _layer_cap_for_slot(self, layer: str, max_tokens: int) -> int:
        pct = self._layer_percent.get(layer)
        if pct is None:
            return max(64, max_tokens // 20)
        try:
            cap = int((float(pct) / 100.0) * max_tokens)
        except Exception:
            cap = max_tokens // 20
        return max(1, cap)

    async def _emit_full(self, *, parent: Event, trigger: str, target: str, slot: str) -> None:
        cap = self._slot_cap(slot)
        bundle = self._build_full(cap)
        await self.bus.publish(
            Event(
                event_type="context_injection_ready_full",
                source_worker="context_injector_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "trigger": trigger,
                    "target": target,
                    "slot": slot,
                    "bundle": bundle,
                    "ts": time.time(),
                },
            )
        )

    async def _emit_diff(self, *, parent: Event, trigger: str, target: str, slot: str) -> None:
        prev = int(self._last_diff_version.get(target, 0))
        cap = self._slot_cap(slot)
        bundle_diff = self._build_diff(prev, cap)
        self._last_diff_version[target] = int(bundle_diff.get("version", prev))
        await self.bus.publish(
            Event(
                event_type="context_injection_ready_diff",
                source_worker="context_injector_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "trigger": trigger,
                    "target": target,
                    "slot": slot,
                    "previous_version": prev,
                    "bundle_diff": bundle_diff,
                    "ts": time.time(),
                },
            )
        )

    def _schedule_persist(self) -> None:
        if self._persist_task and not self._persist_task.done():
            return
        self._persist_task = asyncio.create_task(self._persist_snapshot())

    async def _persist_snapshot(self) -> None:
        async with self._persist_lock:
            payload = {
                "version": self._version,
                "layers": {
                    name: [item.to_dict() for item in rows]
                    for name, rows in self._layers.items()
                },
                "ts": time.time(),
            }
            try:
                text = json.dumps(payload, ensure_ascii=False, default=str)
            except Exception:
                return

            path = self._persist_path
            tmp_path = path.with_suffix(path.suffix + ".tmp")

            def _write() -> None:
                tmp_path.write_text(text, encoding="utf-8")
                tmp_path.replace(path)

            try:
                await asyncio.to_thread(_write)
            except Exception:
                pass

    async def stop(self) -> None:
        self.running = False
        if self._persist_task:
            await asyncio.gather(self._persist_task, return_exceptions=True)
