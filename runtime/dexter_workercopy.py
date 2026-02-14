from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Dict, Optional

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from core.runtime.config import get_runtime_section
from providers.manager import SlotManager


class DexterWorker:
    """
    User-facing orchestrator worker.
    Consumes full bundle injections, produces immediate user output,
    and can optionally dispatch forge requests.
    """

    def __init__(
        self,
        bus: EventBus,
        slots: SlotManager,
        *,
        forge_worker: Any | None = None,
        subconscious_a: Any | None = None,
        subconscious_b: Any | None = None,
        memory_worker: Any | None = None,
    ):
        self.bus = bus
        self.slots = slots
        self.forge_worker = forge_worker
        self.subconscious_a = subconscious_a
        self.subconscious_b = subconscious_b
        self.memory_worker = memory_worker
        self.queue = self.bus.subscribe("dexter_worker", ["context_injection_ready_full"])
        self.running = False

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            await self._handle(event)

    async def _handle(self, event: Event) -> None:
        payload = event.payload or {}
        trigger = str(payload.get("trigger", "")).strip()

        bundle = payload.get("bundle") if isinstance(payload.get("bundle"), dict) else {}
        user_text = self._extract_user_text(
            bundle,
            turn_event_id=str(event.correlation_id or event.event_id),
        )
        if not user_text and trigger == "user_input":
            await self._emit_error(
                parent=event,
                trigger=trigger,
                code="missing_user_text_in_bundle",
                detail={"reason": "context_injection_missing_user_input"},
            )
            return
        if not user_text and trigger != "user_input":
            user_text = "Evaluate latest context and decide whether user-facing response is needed."

        decision_prompt = (
            "Respond naturally and conversationally. "
            "You may include optional JSON if you want to request actions: "
            "{\"use_forge\":true,\"forge_intent\":\"...\"} or "
            "{\"route\":\"subconscious_a|subconscious_b|subconscious_both\",\"message\":\"...\"} or "
            "{\"memory_note\":\"...\"}. "
            "Plain text responses are valid."
        )
        timeout_sec = self._llm_timeout_sec()
        try:
            llm = await asyncio.wait_for(
                self.slots.generate(
                    "dexter",
                    user_text=user_text,
                    context_payload=bundle,
                    extra_system=decision_prompt,
                ),
                timeout=timeout_sec,
            )
        except Exception as exc:
            llm = {
                "ok": False,
                "error": f"dexter_timeout_or_error:{exc}",
            }

        model_text = self._raw_model_text(llm)
        parsed = self._parse_payload(llm)
        response = str(parsed.get("response", "")).strip() or model_text
        reason = str(parsed.get("reason", "")).strip() or "conversational_flow"

        if trigger == "user_input" and not response and not llm.get("ok"):
            await self._emit_error(
                parent=event,
                trigger=trigger,
                code="dexter_slot_error",
                detail={"error": str(llm.get("error", "unknown_dexter_error"))},
            )
            return

        if response:
            await self._emit_user_output(
                parent=event,
                trigger=trigger,
                text=response,
                reason=reason,
            )

        # Non-blocking personal journal update for cross-turn continuity.
        asyncio.create_task(
            self._emit_personal_log_update(
                parent=event,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text,
                response=response or model_text,
                reason=reason,
            )
        )
        asyncio.create_task(
            self._emit_mission_objectives_update(
                parent=event,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text,
                response=response or model_text,
            )
        )
        asyncio.create_task(
            self._emit_situational_awareness_update(
                parent=event,
                trigger=trigger,
                bundle=bundle,
                user_text=user_text,
                response=response or model_text,
            )
        )

        route = self._extract_direct_route(user_text=user_text, parsed=parsed)
        await self._run_direct_route(route=route, parent=event, trigger=trigger, bundle=bundle)

    def _extract_user_text(self, bundle: Dict[str, Any], *, turn_event_id: str = "") -> str:
        layers = bundle.get("layers") if isinstance(bundle.get("layers"), dict) else {}
        items = (
            layers.get("recent_conversation_history")
            if isinstance(layers.get("recent_conversation_history"), list)
            else []
        )
        if not items:
            return ""
        # Be robust to bundle ordering by selecting newest rows via timestamps.
        target_turn = str(turn_event_id or "").strip()
        latest_any_text = ""
        latest_any_ts = -1.0
        latest_user_text = ""
        latest_user_ts = -1.0
        target_turn_text = ""
        target_turn_ts = -1.0

        for row in items:
            if not isinstance(row, dict):
                continue
            content = row.get("content")
            if not isinstance(content, dict):
                continue
            text = str(content.get("text", "")).strip()
            if not text:
                continue
            raw_ts = content.get("ts", row.get("ts", 0.0))
            try:
                ts = float(raw_ts)
            except Exception:
                ts = 0.0

            if ts >= latest_any_ts:
                latest_any_ts = ts
                latest_any_text = text

            role = str(content.get("role", "")).strip().lower()
            speaker = str(content.get("speaker", "")).strip().lower()
            is_user = role == "user" or speaker in {"user", "chat_user", "console", "chatgpt_connector"}
            if not is_user:
                continue

            if ts >= latest_user_ts:
                latest_user_ts = ts
                latest_user_text = text

            if target_turn and str(content.get("turn_event_id", "")).strip() == target_turn and ts >= target_turn_ts:
                target_turn_ts = ts
                target_turn_text = text

        if target_turn_text:
            return target_turn_text
        if latest_user_text:
            return latest_user_text
        return latest_any_text

    async def _emit_personal_log_update(
        self,
        *,
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
        reason: str,
    ) -> None:
        prompt = (
            "Return strict JSON only: "
            "{\"summary\":\"...\","
            "\"personal_thoughts\":\"...\","
            "\"personal_opinions\":\"...\","
            "\"reflection\":\"...\","
            "\"emotional_valence\":\"...\","
            "\"hopes_next_turns\":\"...\","
            "\"concerns_and_dangers\":\"...\","
            "\"self_assessed_risks\":[\"...\"],"
            "\"confidence\":0.0,"
            "\"focus_next\":\"...\","
            "\"open_questions\":[\"...\"],"
            "\"coordination_notes\":\"...\","
            "\"importance\":0.0}."
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                    f"Reason: {reason}"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            entry: Dict[str, Any] = {
                "summary": raw[:240] if raw else "",
                "personal_thoughts": raw[:600] if raw else "",
                "personal_opinions": "",
                "reflection": "",
                "emotional_valence": "neutral",
                "hopes_next_turns": "",
                "concerns_and_dangers": "",
                "self_assessed_risks": [],
                "confidence": 0.6,
                "focus_next": "",
                "open_questions": [],
                "coordination_notes": "",
                "importance": 0.75,
            }
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        entry.update(parsed)
                except Exception:
                    pass
            entry.update(
                {
                    "turn_id": parent.correlation_id or parent.event_id,
                    "trigger": trigger,
                    "ts": time.time(),
                }
            )
            await self.bus.publish(
                Event(
                    event_type="dexter_personal_log_update",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload=entry,
                )
            )
        except Exception:
            # Personal journaling must never block or break user-facing flow.
            return

    async def _emit_mission_objectives_update(
        self,
        *,
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
    ) -> None:
        cfg = get_runtime_section("dexter_worker", {}) or {}
        if not bool(cfg.get("enable_mission_objectives", True)):
            return
        prompts = get_runtime_section("dexter_prompts", {}) or {}
        prompt = str(
            prompts.get(
                "mission_objectives_prompt",
                "Update current mission and sub-objectives for Dexter. "
                "Return strict JSON: {\"mission\":\"...\",\"sub_objectives\":[\"...\"],\"importance\":0.95}.",
            )
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            payload: Dict[str, Any] = {"mission": "", "sub_objectives": [], "importance": 0.95}
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload.update(parsed)
                except Exception:
                    pass
            mission = str(payload.get("mission", "")).strip()
            sub_objectives = payload.get("sub_objectives")
            if not isinstance(sub_objectives, list):
                sub_objectives = [str(sub_objectives)] if sub_objectives else []
            sub_objectives = [str(s).strip() for s in sub_objectives if str(s).strip()]
            importance = payload.get("importance", 0.95)
            try:
                importance_val = float(importance)
            except Exception:
                importance_val = 0.95

            await self.bus.publish(
                Event(
                    event_type="mission_objectives_patch",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "mission": mission,
                        "sub_objectives": sub_objectives,
                        "importance": max(0.0, min(importance_val, 1.0)),
                        "ts": time.time(),
                        "turn": 0,
                    },
                )
            )
        except Exception:
            return

    async def _emit_situational_awareness_update(
        self,
        *,
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
        user_text: str,
        response: str,
    ) -> None:
        prompts = get_runtime_section("dexter_prompts", {}) or {}
        prompt = str(
            prompts.get(
                "situational_awareness_prompt",
                "Review the frozen system invariants / situational awareness layer. "
                "Decide if anything should be added, removed, or modified. "
                "Return strict JSON: "
                "{\"update\":true|false,"
                "\"summary\":\"...\","
                "\"add\":[\"...\"],"
                "\"remove\":[\"...\"],"
                "\"modify\":[\"...\"],"
                "\"importance\":0.0}.",
            )
        )
        try:
            llm = await self.slots.generate(
                "dexter",
                user_text=(
                    f"Trigger: {trigger}\n"
                    f"LatestUserText: {user_text}\n"
                    f"LatestResponse: {response}\n"
                ),
                context_payload=bundle,
                extra_system=prompt,
            )
            raw = str(llm.get("text", "")).strip()
            payload: Dict[str, Any] = {
                "update": False,
                "summary": "",
                "add": [],
                "remove": [],
                "modify": [],
                "importance": 0.5,
            }
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload.update(parsed)
                except Exception:
                    payload["summary"] = raw[:800]
            update_flag = bool(payload.get("update", False))
            add_items = payload.get("add")
            remove_items = payload.get("remove")
            modify_items = payload.get("modify")
            if not isinstance(add_items, list):
                add_items = [str(add_items)] if add_items else []
            if not isinstance(remove_items, list):
                remove_items = [str(remove_items)] if remove_items else []
            if not isinstance(modify_items, list):
                modify_items = [str(modify_items)] if modify_items else []
            summary = str(payload.get("summary", "")).strip()
            importance = payload.get("importance", 0.5)
            try:
                importance_val = float(importance)
            except Exception:
                importance_val = 0.5

            await self.bus.publish(
                Event(
                    event_type="situational_awareness_patch",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "update": update_flag,
                        "summary": summary,
                        "add": [str(x).strip() for x in add_items if str(x).strip()],
                        "remove": [str(x).strip() for x in remove_items if str(x).strip()],
                        "modify": [str(x).strip() for x in modify_items if str(x).strip()],
                        "importance": max(0.0, min(importance_val, 1.0)),
                        "ts": time.time(),
                    },
                )
            )
        except Exception:
            return

    def _parse_payload(self, llm: Dict[str, Any]) -> Dict[str, Any]:
        if not llm.get("ok"):
            return {"response": "", "reason": "dexter_slot_error", "error": str(llm.get("error", "dexter_slot_error"))}

        raw = str(llm.get("text", "")).strip()
        if not raw:
            return {"response": "", "reason": "empty_model_output", "error": "empty_model_output"}

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        match = re.search(r"\{[\s\S]*\}", raw)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass

        return {
            "response": raw,
            "reason": "plain_text_from_model",
        }

    def _extract_direct_route(self, *, user_text: str, parsed: Dict[str, Any]) -> Dict[str, Any]:
        text = str(user_text or "").strip()
        lower = text.lower()
        out: Dict[str, Any] = {"kind": "", "intent": "", "target": "", "message": "", "note": ""}

        if lower.startswith("@forge"):
            out["kind"] = "forge"
            out["intent"] = text[len("@forge") :].strip()
            return out
        if lower.startswith("@suba"):
            out["kind"] = "sub"
            out["target"] = "subconscious_a"
            out["message"] = text[len("@suba") :].strip()
            return out
        if lower.startswith("@subb"):
            out["kind"] = "sub"
            out["target"] = "subconscious_b"
            out["message"] = text[len("@subb") :].strip()
            return out
        if lower.startswith("@sub"):
            out["kind"] = "sub"
            out["target"] = "both"
            out["message"] = text[len("@sub") :].strip()
            return out
        if lower.startswith("@memory"):
            out["kind"] = "memory"
            out["note"] = text[len("@memory") :].strip()
            return out

        if bool(parsed.get("use_forge")) and str(parsed.get("forge_intent", "")).strip():
            out["kind"] = "forge"
            out["intent"] = str(parsed.get("forge_intent", "")).strip()
            return out

        route = str(parsed.get("route", "")).strip().lower()
        if route in {"subconscious_a", "subconscious_b", "subconscious_both"}:
            out["kind"] = "sub"
            out["target"] = "both" if route == "subconscious_both" else route
            out["message"] = str(parsed.get("message", "")).strip()
            return out

        note = str(parsed.get("memory_note", "")).strip()
        if note:
            out["kind"] = "memory"
            out["note"] = note
        return out

    async def _run_direct_route(
        self,
        *,
        route: Dict[str, Any],
        parent: Event,
        trigger: str,
        bundle: Dict[str, Any],
    ) -> None:
        kind = str(route.get("kind", "")).strip()
        if kind == "forge":
            intent = str(route.get("intent", "")).strip()
            if not intent:
                return
            if self.forge_worker is not None and hasattr(self.forge_worker, "execute_intent"):
                try:
                    result = await self.forge_worker.execute_intent(intent=intent, parent=parent)
                    if isinstance(result, dict):
                        await self._emit_user_output(
                            parent=parent,
                            trigger=trigger,
                            text=self._format_tool_feedback(result),
                            reason="direct_forge_call",
                        )
                    return
                except Exception as exc:
                    await self._emit_error(
                        parent=parent,
                        trigger=trigger,
                        code="direct_forge_call_failed",
                        detail={"error": str(exc), "intent": intent},
                    )
            await self.bus.publish(
                Event(
                    event_type="forge_request",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "intent": intent,
                        "reason": "dexter_fallback_bus_route",
                        "trigger": trigger,
                        "turn": 0,
                        "ts": time.time(),
                    },
                )
            )
            return

        if kind == "sub":
            target = str(route.get("target", "both")).strip().lower() or "both"
            message = str(route.get("message", "")).strip()
            if not message:
                return
            results: list[Dict[str, Any]] = []
            if target in {"both", "subconscious_a"} and self.subconscious_a is not None and hasattr(self.subconscious_a, "direct_message"):
                res = await self.subconscious_a.direct_message(message=message, parent=parent)
                if isinstance(res, dict):
                    results.append(res)
            if target in {"both", "subconscious_b"} and self.subconscious_b is not None and hasattr(self.subconscious_b, "direct_message"):
                res = await self.subconscious_b.direct_message(message=message, parent=parent)
                if isinstance(res, dict):
                    results.append(res)
            if results:
                insight = " | ".join([str(r.get("insight", "")).strip() for r in results if str(r.get("insight", "")).strip()])
                if insight:
                    await self._emit_user_output(
                        parent=parent,
                        trigger=trigger,
                        text=insight[:1200],
                        reason="direct_subconscious_call",
                    )
            return

        if kind == "memory":
            note = str(route.get("note", "")).strip()
            if not note:
                return
            if self.memory_worker is not None and hasattr(self.memory_worker, "ingest_direct_text"):
                await self.memory_worker.ingest_direct_text(text=note, parent=parent)
                return
            await self.bus.publish(
                Event(
                    event_type="structured_knowledge_ready",
                    source_worker="dexter_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "structured": {
                            "facts": [{"text": note, "importance": 0.8, "ts": time.time()}],
                            "triples": [],
                            "entities": [],
                            "patterns": [],
                            "episodes": [{"text": note, "importance": 0.7, "ts": time.time()}],
                            "relationships": [],
                        },
                        "criteria": {"query_text": note},
                        "ts": time.time(),
                    },
                )
            )

    def _format_tool_feedback(self, result: Dict[str, Any]) -> str:
        ok = bool(result.get("ok"))
        tool = str(result.get("tool", "")).strip() or "tool"
        if ok:
            body = result.get("result")
            if isinstance(body, dict):
                summary = str(body.get("summary", "")).strip() or str(body.get("message", "")).strip()
                if summary:
                    return f"[Forge:{tool}] {summary}"
            return f"[Forge:{tool}] completed successfully."
        err = str(result.get("error", "unknown_error")).strip()
        reason = str(result.get("give_up_reason", "")).strip()
        if reason:
            return f"[Forge:{tool}] failed: {reason}"
        return f"[Forge:{tool}] failed: {err}"

    def _raw_model_text(self, llm: Dict[str, Any]) -> str:
        return str(llm.get("text", "")).strip()

    async def _emit_user_output(self, *, parent: Event, trigger: str, text: str, reason: str) -> None:
        out = str(text or "").strip()
        if not out:
            return
        await self.bus.publish(
            Event(
                event_type="user_facing_output",
                source_worker="dexter_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "text": out,
                    "trigger": str(trigger or ""),
                    "reason": str(reason or ""),
                    "ts": time.time(),
                },
            )
        )

    async def _emit_error(self, *, parent: Event, trigger: str, code: str, detail: Dict[str, Any] | None = None) -> None:
        payload: Dict[str, Any] = {
            "code": str(code or "dexter_error"),
            "trigger": str(trigger or ""),
            "detail": detail or {},
            "ts": time.time(),
        }
        await self.bus.publish(
            Event(
                event_type="dexter_worker_error",
                source_worker="dexter_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=payload,
            )
        )

    def _llm_timeout_sec(self) -> float:
        cfg = get_runtime_section("dexter_worker", {}) or {}
        try:
            val = float(cfg.get("llm_timeout_sec", 120.0))
        except Exception:
            val = 120.0
        if val < 1.0:
            return 1.0
        if val > 180.0:
            return 180.0
        return val

    async def stop(self) -> None:
        self.running = False
