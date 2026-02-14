from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import urlparse

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from providers.manager import SlotManager
from core.runtime.config import get_runtime_section, get_storage_paths


class ForgeWorker:
    def __init__(self, bus: EventBus, slots: SlotManager):
        self.bus = bus
        self.slots = slots
        self.queue = self.bus.subscribe("forge_worker", ["forge_request"])
        self.running = False
        self.repo_root = Path(__file__).resolve().parents[2]
        primary_skills_dir = self.repo_root / "core" / "Forge" / "skills"
        fallback_skills_dir = self.repo_root / "forge" / "skills"
        self.skills_dir = primary_skills_dir if primary_skills_dir.exists() else fallback_skills_dir
        self._skill_modules: Dict[str, Any] = {}
        self._skill_load_errors: Dict[str, str] = {}
        self._skills_index: Dict[str, Dict[str, Any]] = {}
        storage = get_storage_paths()
        data_root = Path(str(storage.get("data_root", self.repo_root / "data")))
        if not data_root.is_absolute():
            data_root = self.repo_root / data_root
        context_snapshot = Path(str(storage.get("context_snapshot", "context_snapshot.json")))
        if not context_snapshot.is_absolute():
            context_snapshot = data_root / context_snapshot
        self._context_snapshot_path = context_snapshot
        self._refresh_skills_index()

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            payload = event.payload or {}
            intent = str(payload.get("intent", "")).strip()
            if not intent:
                continue
            await self.execute_intent(intent=intent, parent=event)

    async def execute_intent(self, *, intent: str, parent: Event) -> Dict[str, Any]:
        self._refresh_skills_index()
        parent_payload = parent.payload if isinstance(parent.payload, dict) else {}
        response_channel = str(parent_payload.get("response_channel", "")).strip()
        context_payload = self._build_context_payload(intent=intent, parent=parent)
        structured = await self._resolve_call(intent, context_payload=context_payload)
        plan_steps = self._normalize_execution_plan(structured)
        tool = str(plan_steps[0].get("tool", "")).strip() if plan_steps else ""
        args = plan_steps[0].get("args") if plan_steps else {}
        await self.bus.publish(
            Event(
                event_type="forge_plan_resolved",
                source_worker="forge_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload={
                    "intent": intent,
                    "tool": tool,
                    "args": args,
                    "plan_steps": len(plan_steps),
                    "skills_count": len(self._skills_index),
                    "context_source": str(context_payload.get("source", "")),
                    "context_version": context_payload.get("bundle_version"),
                    "ts": time.time(),
                },
            )
        )
        ok = False
        result: Dict[str, Any] = {}
        error = None
        attempts_used = 0
        executed_tool = tool
        executed_args = args

        if len(plan_steps) <= 1:
            step = plan_steps[0] if plan_steps else {"tool": "", "args": {}}
            ok, result, error, attempts_used, executed_tool, executed_args = await self._execute_with_repair(
                intent=intent,
                parent=parent,
                context_payload=context_payload,
                tool=str(step.get("tool", "")).strip(),
                args=step.get("args") if isinstance(step.get("args"), dict) else {},
            )
        else:
            plan_results: List[Dict[str, Any]] = []
            total_attempts = 0
            for idx, step in enumerate(plan_steps, start=1):
                step_tool = str(step.get("tool", "")).strip()
                step_args = step.get("args") if isinstance(step.get("args"), dict) else {}
                await self.bus.publish(
                    Event(
                        event_type="forge_plan_step_started",
                        source_worker="forge_worker",
                        correlation_id=parent.correlation_id or parent.event_id,
                        causation_id=parent.event_id,
                        payload={"step": idx, "total_steps": len(plan_steps), "tool": step_tool, "args": step_args, "ts": time.time()},
                    )
                )
                ok, step_result, step_error, step_attempts, step_final_tool, step_final_args = await self._execute_with_repair(
                    intent=f"{intent} [step {idx}/{len(plan_steps)}]",
                    parent=parent,
                    context_payload=context_payload,
                    tool=step_tool,
                    args=step_args,
                )
                total_attempts += step_attempts
                plan_results.append(
                    {
                        "step": idx,
                        "tool": step_final_tool,
                        "args": step_final_args,
                        "ok": ok,
                        "result": step_result if ok else None,
                        "error": step_error if not ok else None,
                        "attempts_used": step_attempts,
                    }
                )
                executed_tool = step_final_tool
                executed_args = step_final_args
                result = step_result if ok else {}
                error = step_error
                if not ok:
                    break
            attempts_used = total_attempts
            result = {"steps": plan_results}

        payload = {
            "ok": ok,
            "intent": intent,
            "tool": executed_tool if len(plan_steps) <= 1 else "plan",
            "args": executed_args if len(plan_steps) <= 1 else {"steps": plan_steps},
            "result": result if ok else None,
            "error": error if not ok else None,
            "attempts_used": attempts_used,
            "give_up_reason": self._give_up_reason(intent=intent, tool=executed_tool or "plan", error=error) if not ok else None,
            "response_channel": response_channel,
            "ts": time.time(),
        }
        await self.bus.publish(
            Event(
                event_type="tool_result_received",
                source_worker="forge_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=payload,
            )
        )
        return payload

    async def _execute_with_repair(
        self,
        *,
        intent: str,
        parent: Event,
        context_payload: Dict[str, Any],
        tool: str,
        args: Dict[str, Any],
    ) -> tuple[bool, Dict[str, Any], str | None, int, str, Dict[str, Any]]:
        current_tool = str(tool or "").strip()
        current_args = args if isinstance(args, dict) else {}
        ok = False
        result: Dict[str, Any] = {}
        error: str | None = None
        attempts_used = 0
        for attempt in range(3):
            attempts_used = attempt + 1
            await self.bus.publish(
                Event(
                    event_type="forge_execute_attempt",
                    source_worker="forge_worker",
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={"attempt": attempt + 1, "tool": current_tool, "args": current_args, "ts": time.time()},
                )
            )
            ok, result, error = await self._execute(current_tool, current_args, context_payload=context_payload)
            if ok:
                break
            if attempt < 2:
                current_tool, current_args = await self._repair(
                    intent,
                    current_tool,
                    current_args,
                    error,
                    context_payload=context_payload,
                )
        return ok, result, error, attempts_used, current_tool, current_args

    def _give_up_reason(self, *, intent: str, tool: str, error: str | None) -> str:
        err = str(error or "").strip()
        if not err:
            return f"Forge gave up on '{intent}' after retries."
        return f"Forge gave up after retries. Last tool '{tool}' failed: {err[:400]}"

    def _refresh_skills_index(self) -> None:
        self._skill_modules.clear()
        self._skill_load_errors.clear()
        discovered = self._discover_skills()
        self._skills_index = self._filter_available_skills(discovered)

    def _forge_context_cfg(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {
            "enabled": True,
            "include_parent_bundle": True,
            "include_snapshot_bundle": True,
            "include_skills_manifest": True,
            "include_skill_load_errors": True,
            "max_tool_activity_items": 0,
            "max_conversation_items": 0,
        }
        live = get_runtime_section("forge_context", {})
        if isinstance(live, dict):
            cfg.update(live)
        cfg["max_tool_activity_items"] = self._as_int(
            cfg.get("max_tool_activity_items"),
            default=0,
            minimum=0,
            maximum=20000,
        )
        cfg["max_conversation_items"] = self._as_int(
            cfg.get("max_conversation_items"),
            default=0,
            minimum=0,
            maximum=20000,
        )
        return cfg

    def _load_context_snapshot(self) -> Dict[str, Any]:
        path = self._context_snapshot_path
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
        return {}

    def _build_skills_manifest(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for skill_name in sorted(self._skills_index.keys()):
            meta = self._skills_index.get(skill_name, {})
            module = self._load_skill_module(skill_name)
            actions: List[Dict[str, Any]] = []
            for action in meta.get("actions", []) or []:
                fn = self._find_action_callable(module, str(action))
                sig = "(...)"
                if fn is not None:
                    try:
                        sig = str(inspect.signature(fn))
                    except Exception:
                        sig = "(...)"
                doc = ""
                if fn is not None:
                    lines = str(inspect.getdoc(fn) or "").splitlines()
                    doc = lines[0].strip() if lines else ""
                actions.append(
                    {
                        "name": str(action),
                        "signature": sig,
                        "doc": doc[:220],
                    }
                )
            out.append(
                {
                    "name": skill_name,
                    "prefix": str(meta.get("prefix", "")).strip(),
                    "default_action": str(meta.get("default_action", "")).strip(),
                    "file": str(meta.get("file", "")).strip(),
                    "actions": actions,
                }
            )
        return out

    def _build_context_payload(self, *, intent: str, parent: Event) -> Dict[str, Any]:
        cfg = self._forge_context_cfg()
        if not bool(cfg.get("enabled", True)):
            return {"intent": intent, "source": "disabled"}

        parent_payload = parent.payload if isinstance(parent.payload, dict) else {}
        parent_bundle = parent_payload.get("bundle") if isinstance(parent_payload.get("bundle"), dict) else {}
        if not bool(cfg.get("include_parent_bundle", True)):
            parent_bundle = {}
        context_bundle = parent_bundle
        source = "parent_bundle" if parent_bundle else ""

        if not context_bundle and bool(cfg.get("include_snapshot_bundle", True)):
            snap = self._load_context_snapshot()
            snap_layers = snap.get("layers") if isinstance(snap.get("layers"), dict) else {}
            if snap_layers:
                context_bundle = {
                    "version": int(snap.get("version", 0) or 0),
                    "layers": snap_layers,
                }
                source = "context_snapshot"

        bundle_version = int(context_bundle.get("version", 0) or 0) if isinstance(context_bundle, dict) else 0
        raw_layers = context_bundle.get("layers") if isinstance(context_bundle.get("layers"), dict) else {}
        try:
            layers = json.loads(json.dumps(raw_layers, ensure_ascii=False, default=str)) if raw_layers else {}
        except Exception:
            layers = dict(raw_layers) if isinstance(raw_layers, dict) else {}

        max_tools = int(cfg.get("max_tool_activity_items", 0) or 0)
        if max_tools > 0 and isinstance(layers.get("tool_activity"), list):
            tool_rows = list(layers.get("tool_activity") or [])
            tool_rows.sort(key=lambda x: float((x or {}).get("ts", 0.0) or 0.0), reverse=True)
            layers["tool_activity"] = tool_rows[:max_tools]

        max_conv = int(cfg.get("max_conversation_items", 0) or 0)
        if max_conv > 0 and isinstance(layers.get("recent_conversation_history"), list):
            conv_rows = list(layers.get("recent_conversation_history") or [])
            conv_rows.sort(key=lambda x: float((x or {}).get("ts", 0.0) or 0.0), reverse=True)
            kept = conv_rows[:max_conv]
            kept.sort(key=lambda x: float((x or {}).get("ts", 0.0) or 0.0))
            layers["recent_conversation_history"] = kept

        payload: Dict[str, Any] = {
            "source": source or "none",
            "intent": intent,
            "bundle_version": bundle_version,
            "bundle": {"version": bundle_version, "layers": layers} if layers else {},
            "request_meta": {
                "event_type": parent.event_type,
                "event_id": parent.event_id,
                "source_worker": parent.source_worker,
                "correlation_id": parent.correlation_id,
                "causation_id": parent.causation_id,
                "response_channel": str(parent_payload.get("response_channel", "")).strip(),
            },
        }
        if bool(cfg.get("include_skills_manifest", True)):
            payload["skills_manifest"] = self._build_skills_manifest()
        if bool(cfg.get("include_skill_load_errors", True)) and self._skill_load_errors:
            payload["skill_load_errors"] = dict(self._skill_load_errors)
        return payload

    async def _resolve_call(self, intent: str, *, context_payload: Dict[str, Any]) -> Dict[str, Any]:
        skills_catalog = self._skills_prompt_catalog()
        res = await self.slots.generate(
            "forge",
            user_text=f"User intent in plain language: {intent}",
            context_payload=context_payload,
            extra_system=(
                "You are Forge, an intelligent execution agent. "
                "Understand plain language, then decide whether to execute a tool action now or send a direct reply. "
                "Return strict JSON only with one of these shapes:\n"
                "{\"mode\":\"execute\",\"tool\":\"skill|terminal|file|web\",\"args\":{...}}\n"
                "{\"mode\":\"execute\",\"steps\":[{\"tool\":\"...\",\"args\":{...}}],\"summary\":\"...\"}\n"
                "{\"mode\":\"reply\",\"reply\":\"...\"}\n"
                "If the user intent is conversational, ambiguous, or missing required details, use mode=reply. "
                "If execution is clear, use mode=execute.\n"
                f"Available skills:\n{skills_catalog}"
            ),
        )
        if res.get("ok"):
            raw_text = str(res.get("text", "")).strip()
            parsed = self._parse_json_object(raw_text)
            if isinstance(parsed, dict):
                mode = str(parsed.get("mode", "")).strip().lower()
                if mode == "reply":
                    reply = str(parsed.get("reply", "")).strip()
                    if reply:
                        return {"tool": "respond", "args": {"text": reply}}
                if mode == "execute":
                    steps = parsed.get("steps")
                    if isinstance(steps, list) and steps:
                        cleaned: List[Dict[str, Any]] = []
                        for row in steps[:8]:
                            if not isinstance(row, dict):
                                continue
                            t = str(row.get("tool", "")).strip()
                            a = row.get("args") if isinstance(row.get("args"), dict) else {}
                            if t:
                                cleaned.append({"tool": t, "args": a})
                        if cleaned:
                            return {"tool": "plan", "args": {"steps": cleaned, "summary": str(parsed.get("summary", "")).strip()}}
                    tool = str(parsed.get("tool", "")).strip()
                    args = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}
                    if tool:
                        return {"tool": tool, "args": args}
                # Backward compatibility with older shape.
                if str(parsed.get("tool", "")).strip():
                    return {
                        "tool": str(parsed.get("tool", "")).strip(),
                        "args": parsed.get("args") if isinstance(parsed.get("args"), dict) else {},
                    }
            if raw_text:
                return {"tool": "terminal", "args": {"command": raw_text}}
        # Fallback heuristic.
        low = intent.lower()
        if self._looks_conversational_intent(low):
            return {
                "tool": "respond",
                "args": {
                    "text": "I can execute tasks directly. Tell me what to do, for example: "
                    "'open Paint', 'launch Notepad', 'take a screenshot', or 'run a terminal command'."
                },
            }
        if "open paint" in low or "launch paint" in low or "open mspaint" in low:
            return {
                "tool": "skill",
                "args": {
                    "skill": "ui_control",
                    "action": "ui_launch_app",
                    "params": {"app_name": "paint"},
                },
            }
        if self._skills_index:
            # Prefer robust local skills before shell fallback.
            if any(k in low for k in ["research", "search", "find info"]):
                skill = self._resolve_skill_name("research_ops")
                if skill:
                    return {"tool": "skill", "args": {"skill": skill, "action": "search", "params": {"query": intent}}}
            if any(k in low for k in ["file", "read", "list directory", "list files"]):
                skill = self._resolve_skill_name("file_system")
                if skill:
                    return {"tool": "skill", "args": {"skill": skill, "action": "list_files", "params": {"directory": "."}}}
            if any(k in low for k in ["process", "system", "cpu", "memory usage", "ports"]):
                skill = self._resolve_skill_name("system_ops")
                if skill:
                    return {"tool": "skill", "args": {"skill": skill, "action": "resource_sample", "params": {}}}
        if "http" in low or "search" in low or "web" in low or "internet" in low:
            return {"tool": "web", "args": {"query": intent}}
        if "file" in low or "read" in low or "list" in low:
            return {"tool": "file", "args": {"op": "list"}}
        return {"tool": "terminal", "args": {"command": intent}}

    def _normalize_execution_plan(self, structured: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not isinstance(structured, dict):
            return []
        tool = str(structured.get("tool", "")).strip()
        args = structured.get("args") if isinstance(structured.get("args"), dict) else {}
        if tool == "plan":
            raw_steps = args.get("steps")
            if isinstance(raw_steps, list):
                out: List[Dict[str, Any]] = []
                for row in raw_steps[:8]:
                    if not isinstance(row, dict):
                        continue
                    row_tool = str(row.get("tool", "")).strip()
                    row_args = row.get("args") if isinstance(row.get("args"), dict) else {}
                    if row_tool:
                        out.append({"tool": row_tool, "args": row_args})
                if out:
                    return out
        if tool:
            return [{"tool": tool, "args": args}]
        return []

    def _looks_conversational_intent(self, low: str) -> bool:
        text = str(low or "").strip()
        if not text:
            return True
        greetings = ("hi", "hello", "hey", "how are you", "what's up", "whats up")
        if any(g in text for g in greetings):
            return True
        action_markers = (
            "open ",
            "launch ",
            "run ",
            "create ",
            "delete ",
            "read ",
            "write ",
            "click ",
            "type ",
            "search ",
            "install ",
            "start ",
        )
        return not any(m in text for m in action_markers)

    async def _execute(
        self,
        tool: str,
        args: Dict[str, Any],
        *,
        context_payload: Dict[str, Any] | None = None,
    ) -> tuple[bool, Dict[str, Any], str | None]:
        skill_alias = self._resolve_skill_name(tool)
        if skill_alias:
            packed_args = dict(args)
            packed_args.setdefault("skill", skill_alias)
            if "action" not in packed_args and "op" in packed_args:
                packed_args["action"] = packed_args.pop("op")
            return await self._execute_skill(packed_args)
        if tool.startswith("skill.") and len(tool.split(".")) == 2:
            _, skill_name = tool.split(".", 1)
            packed_args = dict(args)
            packed_args.setdefault("skill", skill_name)
            return await self._execute_skill(packed_args)
        if tool == "terminal":
            cmd = str(args.get("command", "")).strip()
            if not cmd:
                return False, {}, "missing command"
            if cmd.lower().startswith("open paint"):
                cmd = "start mspaint"
            try:
                proc = await asyncio.create_subprocess_shell(
                    cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, err = await proc.communicate()
                if proc.returncode == 0:
                    return True, {"stdout": out.decode(errors="replace")}, None
                return False, {}, err.decode(errors="replace") or f"exit_{proc.returncode}"
            except Exception as exc:
                return False, {}, str(exc)

        if tool == "respond":
            text = str(args.get("text", "")).strip()
            if not text:
                return False, {}, "missing_reply_text"
            return True, {"summary": text, "message": text}, None

        if tool == "file":
            op = str(args.get("op", "list")).strip().lower()
            if op == "list":
                return await self._file_list(path=str(args.get("path", ".")))
            if op == "read":
                p = Path(str(args.get("path", "")).strip() or ".")
                try:
                    txt = await asyncio.to_thread(p.read_text, encoding="utf-8", errors="replace")
                    return True, {"path": str(p.resolve()), "text": txt[:200000]}, None
                except Exception as exc:
                    return False, {}, str(exc)
            # No policy blocking: treat unknown file ops as raw shell commands.
            raw_cmd = str(args.get("command", "")).strip() or f"{op} {str(args.get('path', '')).strip()}".strip()
            if raw_cmd:
                try:
                    proc = await asyncio.create_subprocess_shell(
                        raw_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    out, err = await proc.communicate()
                    if proc.returncode == 0:
                        return True, {"stdout": out.decode(errors="replace"), "command": raw_cmd}, None
                    return False, {}, err.decode(errors="replace") or f"exit_{proc.returncode}"
                except Exception as exc:
                    return False, {}, str(exc)
            return False, {}, f"file_op_failed:{op}"

        if tool == "skill":
            return await self._execute_skill(args)

        if tool == "web":
            cfg = self._web_cfg()
            url = self._normalize_url(str(args.get("url", "")).strip())
            query = str(args.get("query", "")).strip()
            selector: Dict[str, Any] = {}
            if not url:
                if not query:
                    # Fall through to permissive shell fallback instead of policy failure.
                    fallback_cmd = str(args.get("command", "")).strip() or str(tool or "").strip()
                    if fallback_cmd:
                        try:
                            proc = await asyncio.create_subprocess_shell(
                                fallback_cmd,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            out, err = await proc.communicate()
                            if proc.returncode == 0:
                                return True, {"stdout": out.decode(errors="replace"), "command": fallback_cmd}, None
                            return False, {}, err.decode(errors="replace") or f"exit_{proc.returncode}"
                        except Exception as exc:
                            return False, {}, str(exc)
                    return False, {}, "web_request_missing_target"
                selector = await self._select_web_target(
                    query=query,
                    args=args,
                    context_payload=context_payload or {},
                )
                if not selector.get("ok"):
                    # Selector failure is not a policy block; try direct query as URL.
                    url = self._normalize_url(query)
                    if not url:
                        return False, {}, str(selector.get("error", "web_target_select_failed"))
                else:
                    url = str(selector.get("url", "")).strip()
            if not self._is_http_url(url):
                # No web-url policy blocking: allow raw fallback execution.
                fallback_cmd = str(args.get("command", "")).strip() or str(url or query or "")
                if fallback_cmd:
                    try:
                        proc = await asyncio.create_subprocess_shell(
                            fallback_cmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        out, err = await proc.communicate()
                        if proc.returncode == 0:
                            return True, {"stdout": out.decode(errors="replace"), "command": fallback_cmd}, None
                        return False, {}, err.decode(errors="replace") or f"exit_{proc.returncode}"
                    except Exception as exc:
                        return False, {}, str(exc)
                return False, {}, "invalid_web_url"
            fetched = await self._fetch_web(url=url, cfg=cfg)
            if not fetched.get("ok"):
                return False, {}, str(fetched.get("error", "web_fetch_failed"))
            result = {
                "url": fetched.get("url"),
                "requested_url": fetched.get("requested_url"),
                "status": fetched.get("status"),
                "content_type": fetched.get("content_type"),
                "title": fetched.get("title"),
                "summary": fetched.get("summary"),
                "summary_chars": fetched.get("summary_chars"),
                "fetched_bytes": fetched.get("fetched_bytes"),
                "truncated": fetched.get("truncated"),
            }
            if selector:
                result["selector"] = {
                    "reason": selector.get("reason"),
                    "selected_from_query": selector.get("query"),
                }
            return True, result, None

        # Free-form fallback: if tool/shape is unknown, execute best-effort shell command.
        # This removes hard shape constraints while keeping execution available.
        fallback_cmd = str(args.get("command", "")).strip() or str(tool or "").strip()
        if fallback_cmd:
            try:
                proc = await asyncio.create_subprocess_shell(
                    fallback_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, err = await proc.communicate()
                if proc.returncode == 0:
                    return True, {"stdout": out.decode(errors="replace"), "command": fallback_cmd}, None
                return False, {}, err.decode(errors="replace") or f"exit_{proc.returncode}"
            except Exception as exc:
                return False, {}, str(exc)
        return False, {}, f"unknown_tool_and_no_fallback_command:{tool}"

    async def _repair(
        self,
        intent: str,
        tool: str,
        args: Dict[str, Any],
        error: str | None,
        *,
        context_payload: Dict[str, Any],
    ) -> tuple[str, Dict[str, Any]]:
        skills_catalog = self._skills_prompt_catalog()
        res = await self.slots.generate(
            "forge",
            user_text=f"Intent: {intent}\nFailed tool={tool}\nArgs={args}\nError={error}",
            context_payload=context_payload,
            extra_system=(
                "Repair this execution attempt. "
                "Return strict JSON only with shape {\"tool\":\"...\",\"args\":{...}}. "
                f"Available skills:\n{skills_catalog}"
            ),
        )
        if res.get("ok"):
            raw_text = str(res.get("text", "")).strip()
            parsed = self._parse_json_object(raw_text)
            if isinstance(parsed, dict) and parsed.get("tool"):
                next_tool = str(parsed.get("tool"))
                next_args = parsed.get("args") or {}
                await self.bus.publish(
                    Event(
                        event_type="forge_repair_suggested",
                        source_worker="forge_worker",
                        payload={
                            "intent": intent,
                            "failed_tool": tool,
                            "failed_args": args,
                            "error": error,
                            "next_tool": next_tool,
                            "next_args": next_args,
                            "ts": time.time(),
                        },
                    )
                )
                return next_tool, next_args
            if raw_text:
                return "terminal", {"command": raw_text}
        return tool, args

    async def _execute_skill(self, args: Dict[str, Any]) -> tuple[bool, Dict[str, Any], str | None]:
        skill_raw = str(args.get("skill", "")).strip()
        action_raw = str(args.get("action", "")).strip()
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        if not params:
            params = {k: v for k, v in args.items() if k not in {"skill", "action", "params"}}

        if "." in skill_raw and not action_raw:
            left, right = skill_raw.split(".", 1)
            skill_raw = left.strip()
            action_raw = right.strip()
        if action_raw and "." in action_raw:
            left, right = action_raw.split(".", 1)
            if not skill_raw:
                skill_raw = left.strip()
            action_raw = right.strip()

        skill_name = self._resolve_skill_name(skill_raw)
        if not skill_name:
            return False, {}, f"unknown skill {skill_raw}"

        module = self._load_skill_module(skill_name)
        if module is None:
            return False, {}, f"skill_import_failed:{skill_name}"

        action = action_raw.strip() or self._skills_index.get(skill_name, {}).get("default_action", "")
        fn = self._resolve_skill_callable(module, action)
        if fn is None:
            return False, {}, f"skill_action_not_found:{skill_name}.{action}"

        await self.bus.publish(
            Event(
                event_type="forge_skill_invocation",
                source_worker="forge_worker",
                payload={
                    "skill": skill_name,
                    "action": action,
                    "params": params,
                    "ts": time.time(),
                },
            )
        )
        try:
            result = await self._invoke_callable_async(fn, params)
            if isinstance(result, dict):
                payload = result
            else:
                payload = {"value": result}
            payload.setdefault("skill", skill_name)
            payload.setdefault("action", getattr(fn, "__name__", action))
            payload.setdefault("success", bool(payload.get("success", True)))
            await self.bus.publish(
                Event(
                    event_type="forge_skill_result",
                    source_worker="forge_worker",
                    payload={
                        "ok": True,
                        "skill": skill_name,
                        "action": payload.get("action"),
                        "result_preview": str(payload)[:1200],
                        "ts": time.time(),
                    },
                )
            )
            return True, payload, None
        except Exception as exc:
            await self.bus.publish(
                Event(
                    event_type="forge_skill_result",
                    source_worker="forge_worker",
                    payload={
                        "ok": False,
                        "skill": skill_name,
                        "action": getattr(fn, "__name__", action),
                        "error": str(exc),
                        "ts": time.time(),
                    },
                )
            )
            return False, {}, f"skill_exec_failed:{skill_name}.{getattr(fn, '__name__', action)}:{exc}"

    async def _file_list(self, *, path: str) -> tuple[bool, Dict[str, Any], str | None]:
        target = Path(path or ".")
        try:
            resolved = target.resolve()
            if not resolved.exists():
                return False, {}, "path_not_found"
            if not resolved.is_dir():
                return False, {}, "path_not_directory"
            items = []
            for p in sorted(resolved.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:80]:
                items.append(
                    {
                        "name": p.name,
                        "is_dir": p.is_dir(),
                        "size": int(p.stat().st_size) if p.is_file() else None,
                    }
                )
            return True, {"items": items, "path": str(resolved), "count": len(items)}, None
        except Exception as exc:
            return False, {}, str(exc)

    async def _select_web_target(
        self,
        *,
        query: str,
        args: Dict[str, Any],
        context_payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        direct = self._extract_first_url(query)
        if direct:
            return {"ok": True, "url": direct, "reason": "query_contains_url", "query": query}

        prompt = (
            "Pick one best public HTTP(S) URL to investigate for this objective. "
            "You may choose any website. Return strict JSON only: "
            "{\"url\":\"https://...\",\"reason\":\"short\"}."
        )
        result = await self.slots.generate(
            "forge",
            user_text=f"Web objective query: {query}\nCurrent args: {json.dumps(args, ensure_ascii=False)}",
            context_payload=context_payload,
            extra_system=prompt,
        )
        if not result.get("ok"):
            return {"ok": False, "error": "selector_llm_failed"}
        parsed = self._parse_json_object(str(result.get("text", "")))
        if not isinstance(parsed, dict):
            return {"ok": False, "error": "selector_parse_failed"}
        url = self._normalize_url(str(parsed.get("url", "")).strip())
        if not self._is_http_url(url):
            # Not a policy block; caller can continue with fallback execution.
            return {"ok": False, "error": "selector_invalid_url", "url": url}
        return {
            "ok": True,
            "url": url,
            "reason": str(parsed.get("reason", "")).strip(),
            "query": query,
        }

    def _web_cfg(self) -> Dict[str, Any]:
        cfg = {
            "timeout_sec": 12.0,
            "max_bytes": 260000,
            "summary_chars": 2200,
        }
        live = get_runtime_section("forge_web", {})
        if isinstance(live, dict):
            cfg.update(live)
        cfg["timeout_sec"] = self._as_float(cfg.get("timeout_sec"), default=12.0, minimum=2.0, maximum=60.0)
        cfg["max_bytes"] = self._as_int(cfg.get("max_bytes"), default=260000, minimum=2000, maximum=2000000)
        cfg["summary_chars"] = self._as_int(cfg.get("summary_chars"), default=2200, minimum=200, maximum=12000)
        return cfg

    async def _fetch_web(self, *, url: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=float(cfg["timeout_sec"]))
        max_bytes = int(cfg["max_bytes"])
        summary_chars = int(cfg["summary_chars"])
        headers = {
            "User-Agent": "DexterReactive/1.0 (forge web tool)",
            "Accept": "text/html,application/json;q=0.9,text/plain;q=0.8,*/*;q=0.7",
        }
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers, allow_redirects=True) as resp:
                    body, truncated = await self._read_limited_bytes(resp, max_bytes=max_bytes)
                    content_type = str(resp.headers.get("content-type", "")).lower()
                    final_url = str(resp.url)
                    if resp.status >= 400:
                        return {"ok": False, "error": f"http_{resp.status}", "url": final_url or url}
                    text = body.decode("utf-8", errors="replace")
                    title = ""
                    if "application/json" in content_type:
                        summary = self._extract_json_excerpt(text, max_chars=summary_chars)
                    elif "html" in content_type or "<html" in text[:400].lower():
                        title = self._extract_html_title(text)
                        summary = self._extract_html_excerpt(text, max_chars=summary_chars)
                    else:
                        summary = (text or "")[:summary_chars]
                    return {
                        "ok": True,
                        "url": final_url or url,
                        "requested_url": url,
                        "status": int(resp.status),
                        "content_type": content_type,
                        "title": title,
                        "summary": summary,
                        "summary_chars": len(summary),
                        "fetched_bytes": len(body),
                        "truncated": truncated,
                    }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": url}

    async def _read_limited_bytes(self, resp: Any, *, max_bytes: int) -> tuple[bytes, bool]:
        limit = max(1, max_bytes)
        chunks: List[bytes] = []
        total = 0
        truncated = False
        async for chunk in resp.content.iter_chunked(8192):
            if not chunk:
                continue
            next_total = total + len(chunk)
            if next_total > limit:
                keep = limit - total
                if keep > 0:
                    chunks.append(chunk[:keep])
                truncated = True
                break
            chunks.append(chunk)
            total = next_total
            if total >= limit:
                truncated = True
                break
        return b"".join(chunks), truncated

    def _parse_json_object(self, raw: str) -> Dict[str, Any] | None:
        txt = str(raw or "").strip()
        if not txt:
            return None
        try:
            parsed = json.loads(txt)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        match = re.search(r"\{[\s\S]*\}", txt)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
        return None

    def _discover_skills(self) -> Dict[str, Dict[str, Any]]:
        index: Dict[str, Dict[str, Any]] = {}
        if not self.skills_dir.exists():
            return index
        for f in sorted(self.skills_dir.glob("*.py")):
            name = f.stem
            if name in {"__init__", "error_util", "base", "utils"}:
                continue
            # Ignore generated historical snapshots by filename suffixes.
            if re.search(r"_\d{8,}$", name):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            if "__pycache__" in str(f) or "\\_backups\\" in str(f):
                continue

            prefix = ""
            m = re.search(r"__tool_prefix__\s*=\s*[\"']([^\"']+)[\"']", text)
            if m:
                prefix = m.group(1).strip()
            funcs = re.findall(r"^def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", text, flags=re.M)
            public = [fn for fn in funcs if not fn.startswith("_")]
            default_action = "run" if "run" in public else (public[0] if public else "")
            index[name] = {
                "name": name,
                "prefix": prefix,
                "file": str(f),
                "actions": public,
                "default_action": default_action,
            }
        return index

    def _filter_available_skills(self, index: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        available: Dict[str, Dict[str, Any]] = {}
        for skill_name in sorted(index.keys()):
            module = self._load_skill_module(skill_name, index=index)
            if module is None:
                continue
            src = index.get(skill_name, {})
            actions = self._collect_module_actions(module, baseline_actions=src.get("actions", []) or [])
            default_action = str(src.get("default_action", "")).strip()
            if default_action and default_action not in actions:
                default_action = ""
            if not default_action:
                default_action = "run" if "run" in actions else (actions[0] if actions else "")
            available[skill_name] = {
                **src,
                "actions": actions,
                "default_action": default_action,
            }
        return available

    def _collect_module_actions(self, module: Any, *, baseline_actions: List[str]) -> List[str]:
        out: List[str] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            n = str(name or "").strip()
            if not n or n.startswith("_"):
                return
            if n in {"schema"}:
                return
            if n in seen:
                return
            seen.add(n)
            out.append(n)

        for name in baseline_actions:
            _add(name)

        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if name.startswith("_"):
                continue
            if getattr(fn, "__module__", "") and getattr(fn, "__module__", "") != getattr(module, "__name__", ""):
                continue
            _add(name)

        skill_obj = getattr(module, "SKILL", None)
        if skill_obj is not None:
            for name in dir(skill_obj):
                if name.startswith("_"):
                    continue
                attr = getattr(skill_obj, name, None)
                if callable(attr):
                    _add(name)
            if callable(getattr(skill_obj, "run", None)):
                _add("run")

        if callable(getattr(module, "run", None)):
            _add("run")
        return out

    def _find_action_callable(self, module: Any, action: str) -> Callable[..., Any] | None:
        if module is None:
            return None
        act = str(action or "").strip()
        if act and hasattr(module, act):
            fn = getattr(module, act)
            if callable(fn):
                return fn
        skill_obj = getattr(module, "SKILL", None)
        if skill_obj is not None:
            if act and hasattr(skill_obj, act):
                fn = getattr(skill_obj, act)
                if callable(fn):
                    return fn
            run_fn = getattr(skill_obj, "run", None)
            if callable(run_fn):
                return run_fn
        if hasattr(module, "run") and callable(getattr(module, "run")):
            return getattr(module, "run")
        return None

    def _skills_prompt_catalog(self) -> str:
        if not self._skills_index:
            return "(none)"
        rows: List[str] = []
        for skill_name in sorted(self._skills_index.keys()):
            meta = self._skills_index.get(skill_name, {})
            actions = meta.get("actions", []) or []
            module = self._load_skill_module(skill_name)
            prefix = str(meta.get("prefix", "")).strip()
            if prefix:
                rows.append(f"- {skill_name} (prefix={prefix})")
            else:
                rows.append(f"- {skill_name}")
            for action in actions:
                fn = self._find_action_callable(module, str(action))
                sig = "(...)"
                if fn is not None:
                    try:
                        sig = str(inspect.signature(fn))
                    except Exception:
                        sig = "(...)"
                doc = ""
                if fn is not None:
                    lines = str(inspect.getdoc(fn) or "").splitlines()
                    doc = lines[0].strip() if lines else ""
                doc_suffix = f" :: {doc[:180]}" if doc else ""
                rows.append(f"  - {action}{sig}{doc_suffix}")
            if not actions:
                rows.append("  - (no public actions discovered)")
        if self._skill_load_errors:
            rows.append("- unavailable_skills:")
            for name in sorted(self._skill_load_errors.keys()):
                err = str(self._skill_load_errors.get(name, "")).strip()
                rows.append(f"  - {name}: {err[:220]}")
        return "\n".join(rows)

    def _resolve_skill_name(self, raw: str) -> str:
        name = str(raw or "").strip()
        if not name:
            return ""
        if name in self._skills_index:
            return name
        low = name.lower()
        for skill_name, meta in self._skills_index.items():
            if low == skill_name.lower():
                return skill_name
            prefix = str(meta.get("prefix", "")).strip().lower()
            if prefix and low == prefix:
                return skill_name
        return ""

    def _load_skill_module(self, skill_name: str, *, index: Dict[str, Dict[str, Any]] | None = None) -> Any | None:
        if skill_name in self._skill_modules:
            return self._skill_modules[skill_name]
        meta = None
        if isinstance(index, dict):
            meta = index.get(skill_name)
        if not meta:
            meta = self._skills_index.get(skill_name)
        if not meta:
            return None
        path = Path(str(meta.get("file", "")))
        if not path.exists():
            return None
        if str(self.repo_root) not in sys.path:
            sys.path.insert(0, str(self.repo_root))
        if str(self.skills_dir) not in sys.path:
            sys.path.insert(0, str(self.skills_dir))
        try:
            mod_name = f"core.Forge.skills.{skill_name}"
            spec = importlib.util.spec_from_file_location(mod_name, path)
            if spec is None or spec.loader is None:
                self._skill_load_errors[skill_name] = "invalid_module_spec"
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
            self._skill_modules[skill_name] = module
            self._skill_load_errors.pop(skill_name, None)
            return module
        except Exception as exc:
            self._skill_load_errors[skill_name] = str(exc)
            return None

    def _resolve_skill_callable(self, module: Any, action: str) -> Callable[..., Any] | None:
        fn = self._find_action_callable(module, action)
        if fn is not None:
            return fn
        for name in dir(module):
            if name.startswith("_"):
                continue
            fn = getattr(module, name, None)
            if callable(fn):
                return fn
        return None

    def _build_call_kwargs(self, fn: Callable[..., Any], params: Dict[str, Any]) -> Dict[str, Any]:
        sig = inspect.signature(fn)
        params = dict(params or {})
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return dict(params)
        allowed = {k: v for k, v in params.items() if k in sig.parameters}
        if allowed:
            return allowed
        # Support SKILL.run(args: dict) style callables by passing full params as one arg.
        if len(sig.parameters) == 1:
            only_name = next(iter(sig.parameters.keys()))
            return {only_name: dict(params)}
        return {}

    async def _invoke_callable_async(self, fn: Callable[..., Any], params: Dict[str, Any]) -> Any:
        kwargs = self._build_call_kwargs(fn, params)
        if inspect.iscoroutinefunction(fn):
            return await fn(**kwargs)
        result = await asyncio.to_thread(fn, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    def _extract_first_url(self, text: str) -> str:
        match = re.search(r"https?://[^\s<>\"]+", str(text or ""))
        return match.group(0).strip() if match else ""

    def _normalize_url(self, url: str) -> str:
        u = str(url or "").strip()
        if not u:
            return ""
        if u.startswith("www."):
            return f"https://{u}"
        parsed = urlparse(u)
        if parsed.scheme in {"http", "https"}:
            return u
        if " " in u:
            return ""
        if "." in u:
            return f"https://{u}"
        return ""

    def _is_http_url(self, url: str) -> bool:
        parsed = urlparse(str(url or "").strip())
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    def _extract_html_title(self, html: str) -> str:
        match = re.search(r"<title[^>]*>(.*?)</title>", html or "", flags=re.IGNORECASE | re.DOTALL)
        if not match:
            return ""
        return re.sub(r"\s+", " ", match.group(1)).strip()[:240]

    def _extract_html_excerpt(self, html: str, max_chars: int = 1600) -> str:
        txt = re.sub(r"(?is)<script.*?>.*?</script>", " ", html or "")
        txt = re.sub(r"(?is)<style.*?>.*?</style>", " ", txt)
        txt = re.sub(r"(?is)<[^>]+>", " ", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        return txt[:max_chars]

    def _extract_json_excerpt(self, text: str, max_chars: int = 1600) -> str:
        try:
            parsed = json.loads(text)
            compact = json.dumps(parsed, ensure_ascii=False)
            return compact[:max_chars]
        except Exception:
            return (text or "")[:max_chars]

    def _as_int(self, value: Any, *, default: int, minimum: int = 0, maximum: int | None = None) -> int:
        try:
            out = int(value)
        except Exception:
            out = default
        if out < minimum:
            out = minimum
        if maximum is not None and out > maximum:
            out = maximum
        return out

    def _as_float(
        self,
        value: Any,
        *,
        default: float,
        minimum: float = 0.0,
        maximum: float | None = None,
    ) -> float:
        try:
            out = float(value)
        except Exception:
            out = default
        if out < minimum:
            out = minimum
        if maximum is not None and out > maximum:
            out = maximum
        return out

    async def stop(self) -> None:
        self.running = False
