from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from providers.manager import SlotManager
from core.runtime.config import get_runtime_section


class SubconsciousWorker:
    def __init__(self, name: str, bus: EventBus, slots: SlotManager, workspace: Path):
        self.name = name
        self.bus = bus
        self.slots = slots
        self.workspace = workspace
        self.queue = self.bus.subscribe(name, ["context_injection_ready_full", "subconscious_direct_input"])
        self.running = False

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            if event.event_type == "subconscious_direct_input":
                p = event.payload or {}
                message = str(p.get("message", "")).strip()
                if not message:
                    continue
                target = str(p.get("target", "both")).strip().lower() or "both"
                if target not in {"both", self.name.lower()}:
                    continue
                direct_meta = {
                    "response_channel": str(p.get("response_channel", "")).strip(),
                    "allow_forge": bool(p.get("allow_forge", True)),
                }
                await self.direct_message(message=message, parent=event, direct_meta=direct_meta)
                continue

            payload = event.payload or {}
            bundle = payload.get("bundle") or {}
            await self._process(bundle=bundle, parent=event)

    async def direct_message(
        self,
        *,
        message: str,
        parent: Event,
        direct_meta: Dict[str, Any] | None = None,
    ) -> Dict[str, Any] | None:
        text = str(message or "").strip()
        if not text:
            return None
        return await self._process(bundle={}, parent=parent, query_override=text, direct_meta=direct_meta)

    def _extract_query(self, bundle: Dict[str, Any]) -> str:
        layers = bundle.get("layers") if isinstance(bundle.get("layers"), dict) else {}
        items = layers.get("recent_conversation_history") if isinstance(layers.get("recent_conversation_history"), list) else []
        if items:
            latest_user_text = ""
            latest_user_ts = -1.0
            latest_any_text = ""
            latest_any_ts = -1.0
            for row in items:
                if not isinstance(row, dict):
                    continue
                content = row.get("content")
                if not isinstance(content, dict):
                    continue
                text = str(content.get("text", "")).strip()
                if not text:
                    continue
                ts = self._as_float(content.get("ts", row.get("ts", 0.0)), default=0.0, minimum=0.0)
                if ts >= latest_any_ts:
                    latest_any_ts = ts
                    latest_any_text = text

                role = str(content.get("role", "")).strip().lower()
                speaker = str(content.get("speaker", "")).strip().lower()
                if role == "user" or speaker in {"user", "chat_user", "console", "chatgpt_connector"}:
                    if ts >= latest_user_ts:
                        latest_user_ts = ts
                        latest_user_text = text
            if latest_user_text:
                return latest_user_text
            if latest_any_text:
                return latest_any_text
        tool_items = layers.get("tool_activity") if isinstance(layers.get("tool_activity"), list) else []
        if tool_items:
            for row in reversed(tool_items):
                if not isinstance(row, dict):
                    continue
                content = row.get("content")
                if not isinstance(content, dict):
                    continue
                intent = str(content.get("intent", "")).strip()
                if intent:
                    return intent
        return "analyze latest context and surface high-impact insights"

    async def _process(
        self,
        *,
        bundle: Dict[str, Any],
        parent: Event,
        query_override: str | None = None,
        direct_meta: Dict[str, Any] | None = None,
    ) -> Dict[str, Any] | None:
        query = str(query_override).strip() if query_override is not None else self._extract_query(bundle)
        cfg = self._research_cfg()
        research = await self._run_research_cycle(query=query, bundle=bundle, cfg=cfg)
        synthesis = await self._synthesize_insight(query=query, bundle=bundle, research=research, cfg=cfg)

        publish = bool(synthesis.get("publish", True))
        # Avoid feeding repetitive planner/meta-failure loops back into memory/context.
        if self._looks_like_failure_loop(str(synthesis.get("insight", ""))):
            publish = False
        if not publish and not bool(cfg.get("publish_when_noop", False)):
            return None

        insight = str(synthesis.get("insight", "")).strip() or "No high-signal subconscious update."
        kind = str(synthesis.get("kind", "strategy")).strip() or "strategy"
        importance = self._as_float(synthesis.get("importance", 0.65), default=0.65, minimum=0.0, maximum=1.0)
        confidence = self._as_float(synthesis.get("confidence", 0.6), default=0.6, minimum=0.0, maximum=1.0)
        summary_for_bundle = str(synthesis.get("summary_for_bundle", "")).strip()
        recommended_next_action = str(synthesis.get("recommended_next_action", "")).strip()
        facts = self._normalize_facts(synthesis.get("facts"))
        reasoning = str(synthesis.get("reasoning", "")).strip()
        use_forge = bool(synthesis.get("use_forge", False))
        forge_intent = str(synthesis.get("forge_intent", "")).strip()
        response_channel = str((direct_meta or {}).get("response_channel", "")).strip()
        allow_forge = bool((direct_meta or {}).get("allow_forge", True))

        payload = {
            "worker": self.name,
            "query": query,
            "insight": insight,
            "kind": kind,
            "importance": float(importance),
            "confidence": float(confidence),
            "summary_for_bundle": summary_for_bundle,
            "recommended_next_action": recommended_next_action,
            "facts": facts,
            "reasoning": reasoning,
            "publish": publish,
            "research_meta": research.get("meta", {}),
            "research_actions": research.get("actions", []),
            "web_evidence": research.get("web_evidence", []),
            "fs_evidence": research.get("fs_evidence", []),
            "use_forge": use_forge,
            "forge_intent": forge_intent,
            "response_channel": response_channel,
            "ts": time.time(),
        }
        await self.bus.publish(
            Event(
                event_type="subconscious_insight",
                source_worker=self.name,
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=payload,
            )
        )

        if allow_forge and use_forge and forge_intent:
            await self.bus.publish(
                Event(
                    event_type="forge_request",
                    source_worker=self.name,
                    correlation_id=parent.correlation_id or parent.event_id,
                    causation_id=parent.event_id,
                    payload={
                        "intent": forge_intent,
                        "turn": 0,
                        "reason": f"{self.name}_direct_forge",
                        "trigger": "subconscious_direct",
                        "response_channel": response_channel,
                        "ts": time.time(),
                    },
                )
            )

        call_dexter = bool(synthesis.get("call_dexter", False))
        dexter_message = str(synthesis.get("dexter_message", "")).strip()
        if call_dexter or dexter_message:
            msg = dexter_message or insight
            if msg:
                await self.bus.publish(
                    Event(
                        event_type="dexter_direct_input",
                        source_worker=self.name,
                        correlation_id=parent.correlation_id or parent.event_id,
                        causation_id=parent.event_id,
                        payload={
                            "message": msg,
                            "source": self.name,
                            "reason": "subconscious_direct_to_dexter",
                            "ts": time.time(),
                        },
                    )
                )
        return payload

    def _research_cfg(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {
            "enabled": True,
            "max_file_list_entries": 60,
            "max_file_read_chars": 5000,
            "web_timeout_sec": 12.0,
            "web_max_bytes": 260000,
            "web_excerpt_chars": 2200,
            "allow_outside_workspace": True,
            "publish_when_noop": False,
            "planner_history_items": 8,
            "planner_evidence_items": 4,
            "planner_chars_limit": 18000,
            "max_payload_evidence_items": 6,
            "max_payload_action_items": 10,
        }
        live = get_runtime_section("subconscious_research", {})
        if isinstance(live, dict):
            cfg.update(live)

        cfg["max_file_list_entries"] = self._as_int(cfg.get("max_file_list_entries"), default=60, minimum=1, maximum=500)
        cfg["max_file_read_chars"] = self._as_int(cfg.get("max_file_read_chars"), default=5000, minimum=200, maximum=50000)
        cfg["web_timeout_sec"] = self._as_float(cfg.get("web_timeout_sec"), default=12.0, minimum=2.0, maximum=60.0)
        cfg["web_max_bytes"] = self._as_int(cfg.get("web_max_bytes"), default=260000, minimum=2000, maximum=2000000)
        cfg["web_excerpt_chars"] = self._as_int(cfg.get("web_excerpt_chars"), default=2200, minimum=200, maximum=12000)
        cfg["planner_history_items"] = self._as_int(cfg.get("planner_history_items"), default=8, minimum=1, maximum=30)
        cfg["planner_evidence_items"] = self._as_int(cfg.get("planner_evidence_items"), default=4, minimum=1, maximum=20)
        cfg["planner_chars_limit"] = self._as_int(cfg.get("planner_chars_limit"), default=18000, minimum=2000, maximum=120000)
        cfg["max_payload_evidence_items"] = self._as_int(cfg.get("max_payload_evidence_items"), default=6, minimum=1, maximum=40)
        cfg["max_payload_action_items"] = self._as_int(cfg.get("max_payload_action_items"), default=10, minimum=1, maximum=80)
        return cfg

    async def _run_research_cycle(self, *, query: str, bundle: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        if not bool(cfg.get("enabled", True)):
            return {
                "meta": {
                    "enabled": False,
                    "stop_reason": "disabled",
                    "duration_sec": 0.0,
                    "turns_executed": 0,
                    "web_fetches": 0,
                    "file_ops": 0,
                },
                "actions": [],
                "web_evidence": [],
                "fs_evidence": [],
            }

        started = time.time()
        actions: List[Dict[str, Any]] = []
        web_evidence: List[Dict[str, Any]] = []
        fs_evidence: List[Dict[str, Any]] = []
        stop_reason = "model_finalize"
        web_fetches = 0
        file_ops = 0
        turn = 0

        while True:
            turn += 1
            decision = await self._decide_next_action(
                query=query,
                bundle=bundle,
                turn=turn,
                actions=actions,
                web_evidence=web_evidence,
                fs_evidence=fs_evidence,
                cfg=cfg,
            )
            action = str(decision.get("action", "finalize")).strip().lower()
            args = decision.get("args") if isinstance(decision.get("args"), dict) else {}
            why = str(decision.get("why", "")).strip()

            row: Dict[str, Any] = {
                "turn": turn,
                "action": action,
                "args": args,
                "why": why,
                "ts": time.time(),
            }

            if action in {"finalize", "stop", "none"}:
                stop_reason = why or "model_finalize"
                actions.append(row)
                break

            if action == "web_fetch":
                web_fetches += 1
                result = await self._web_fetch(url=str(args.get("url", "")), cfg=cfg)
                row["result"] = self._result_meta(result)
                actions.append(row)
                if result.get("ok"):
                    web_evidence.append(result)
                continue

            if action == "file_list":
                file_ops += 1
                result = await self._file_list(path=str(args.get("path", ".")), cfg=cfg)
                row["result"] = self._result_meta(result)
                actions.append(row)
                if result.get("ok"):
                    fs_evidence.append(result)
                continue

            if action == "file_read":
                file_ops += 1
                result = await self._file_read(
                    path=str(args.get("path", "")),
                    max_chars=self._as_int(args.get("max_chars"), default=int(cfg["max_file_read_chars"]), minimum=100),
                    cfg=cfg,
                )
                row["result"] = self._result_meta(result)
                actions.append(row)
                if result.get("ok"):
                    fs_evidence.append(result)
                continue

            row["result"] = {"ok": False, "error": f"unsupported_action:{action}"}
            actions.append(row)

        duration = time.time() - started
        action_cap = int(cfg["max_payload_action_items"])
        evidence_cap = int(cfg["max_payload_evidence_items"])
        return {
            "meta": {
                "enabled": True,
                "stop_reason": stop_reason,
                "duration_sec": round(duration, 3),
                "turns_executed": len(actions),
                "web_fetches": web_fetches,
                "file_ops": file_ops,
            },
            "actions": actions[-action_cap:],
            "web_evidence": web_evidence[-evidence_cap:],
            "fs_evidence": fs_evidence[-evidence_cap:],
        }

    async def _decide_next_action(
        self,
        *,
        query: str,
        bundle: Dict[str, Any],
        turn: int,
        actions: List[Dict[str, Any]],
        web_evidence: List[Dict[str, Any]],
        fs_evidence: List[Dict[str, Any]],
        cfg: Dict[str, Any],
    ) -> Dict[str, Any]:
        history_items = int(cfg["planner_history_items"])
        evidence_items = int(cfg["planner_evidence_items"])
        planner_limit = int(cfg["planner_chars_limit"])

        action_history = actions[-history_items:]
        web_digest = web_evidence[-evidence_items:]
        fs_digest = fs_evidence[-evidence_items:]

        planner_prompt = (
            "Decide the next subconscious research action. "
            "You are autonomous: choose whether to continue researching or finalize now. "
            "You can use:\n"
            "- web_fetch args: {\"url\":\"https://...\"}\n"
            "- file_list args: {\"path\":\"relative/or/absolute/path\"}\n"
            "- file_read args: {\"path\":\"...\",\"max_chars\":4000}\n"
            "- finalize args: {}\n"
            "Return strict JSON only with this shape: "
            "{\"action\":\"web_fetch|file_list|file_read|finalize\",\"args\":{},\"why\":\"short\"}. "
            "If evidence is sufficient or low-value, choose finalize."
        )

        user_text = (
            f"ResearchQuery: {query}\n"
            f"Turn: {turn}\n"
            f"ActionHistory: {json.dumps(action_history, ensure_ascii=False, default=str)}\n"
            f"WebEvidence: {json.dumps(web_digest, ensure_ascii=False, default=str)}\n"
            f"FileEvidence: {json.dumps(fs_digest, ensure_ascii=False, default=str)}\n"
        )
        if len(user_text) > planner_limit:
            user_text = user_text[:planner_limit]

        result = await self.slots.generate(
            self.name,
            user_text=user_text,
            context_payload=bundle,
            extra_system=planner_prompt,
        )
        if not result.get("ok"):
            return {"action": "finalize", "args": {}, "why": "planner_unavailable"}

        parsed = self._parse_json_object(str(result.get("text", "")))
        if not isinstance(parsed, dict):
            return {"action": "finalize", "args": {}, "why": "planner_unstructured_response"}

        action = str(parsed.get("action", "finalize")).strip().lower()
        args = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}
        why = str(parsed.get("why", "")).strip()
        if action not in {"web_fetch", "file_list", "file_read", "finalize"}:
            action = "finalize"
            if not why:
                why = "unsupported_action_from_planner"
        return {"action": action, "args": args, "why": why}

    def _looks_like_failure_loop(self, text: str) -> bool:
        t = (text or "").strip().lower()
        if not t:
            return False
        loop_markers = (
            "planner_parse_failed",
            "terminal failure after",
            "disable_stt tool still not executed",
            "meta-level collapse",
            "cannot execute commands",
        )
        return any(m in t for m in loop_markers)

    async def _synthesize_insight(
        self, *, query: str, bundle: Dict[str, Any], research: Dict[str, Any], cfg: Dict[str, Any]
    ) -> Dict[str, Any]:
        prompt = (
            "Generate a subconscious insight from the research cycle and full context bundle. "
            "Decide what to ship into context/memory. "
            "Return strict JSON only with shape: "
            "{\"publish\":true,"
            "\"insight\":\"...\","
            "\"kind\":\"risk|opportunity|strategy|fact\","
            "\"importance\":0.0,"
            "\"confidence\":0.0,"
            "\"use_forge\":true|false,"
            "\"forge_intent\":\"...\","
            "\"call_dexter\":true|false,"
            "\"dexter_message\":\"...\","
            "\"summary_for_bundle\":\"...\","
            "\"facts\":[\"...\"],"
            "\"recommended_next_action\":\"...\","
            "\"reasoning\":\"short\"}."
        )

        model_input = {
            "query": query,
            "research_meta": research.get("meta", {}),
            "research_actions": research.get("actions", []),
            "web_evidence": research.get("web_evidence", []),
            "fs_evidence": research.get("fs_evidence", []),
        }
        payload_txt = json.dumps(model_input, ensure_ascii=False, default=str)
        planner_limit = int(cfg["planner_chars_limit"])
        if len(payload_txt) > planner_limit:
            payload_txt = payload_txt[:planner_limit]

        llm_result = await self.slots.generate(
            self.name,
            user_text=f"Synthesize from this research JSON:\n{payload_txt}",
            context_payload=bundle,
            extra_system=prompt,
        )
        if not llm_result.get("ok"):
            return {
                "publish": True,
                "insight": "Subconscious synthesis failed; keeping conservative strategy insight.",
                "kind": "strategy",
                "importance": 0.6,
                "confidence": 0.4,
                "use_forge": False,
                "forge_intent": "",
                "summary_for_bundle": "Research cycle ran but synthesis model failed.",
                "facts": [],
                "recommended_next_action": "",
                "reasoning": str(llm_result.get("error", "unknown")),
            }

        parsed = self._parse_json_object(str(llm_result.get("text", "")))
        if isinstance(parsed, dict):
            return parsed
        raw = str(llm_result.get("text", "")).strip()
        return {
            "publish": True,
            "insight": raw[:600] if raw else "No structured subconscious insight produced.",
            "kind": "strategy",
            "importance": 0.62,
            "confidence": 0.45,
            "use_forge": False,
            "forge_intent": "",
            "summary_for_bundle": raw[:1000],
            "facts": [],
            "recommended_next_action": "",
            "reasoning": "synthesis_parse_failed",
        }

    async def _web_fetch(self, *, url: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        target_url = self._normalize_url(url)
        if not self._is_http_url(target_url):
            return {"ok": False, "error": "invalid_url", "url": target_url or url}

        import aiohttp

        timeout_total = float(cfg["web_timeout_sec"])
        max_bytes = int(cfg["web_max_bytes"])
        excerpt_chars = int(cfg["web_excerpt_chars"])
        headers = {
            "User-Agent": "DexterReactive/1.0 (subconscious autonomous research)",
            "Accept": "text/html,application/json;q=0.9,text/plain;q=0.8,*/*;q=0.7",
        }

        try:
            timeout = aiohttp.ClientTimeout(total=timeout_total)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(target_url, headers=headers, allow_redirects=True) as resp:
                    body, truncated = await self._read_limited_bytes(resp, max_bytes=max_bytes)
                    content_type = str(resp.headers.get("content-type", "")).lower()
                    final_url = str(resp.url)
                    if resp.status >= 400:
                        return {
                            "ok": False,
                            "error": f"http_{resp.status}",
                            "url": final_url or target_url,
                            "status": resp.status,
                        }
                    text = body.decode("utf-8", errors="replace")
                    title = ""
                    excerpt = ""
                    if "application/json" in content_type:
                        excerpt = self._extract_json_excerpt(text, max_chars=excerpt_chars)
                    elif "html" in content_type or "<html" in text[:400].lower():
                        title = self._extract_html_title(text)
                        excerpt = self._extract_html_excerpt(text, max_chars=excerpt_chars)
                    else:
                        excerpt = (text or "")[:excerpt_chars]
                    return {
                        "ok": True,
                        "url": final_url or target_url,
                        "requested_url": target_url,
                        "status": int(resp.status),
                        "content_type": content_type,
                        "title": title,
                        "excerpt": excerpt,
                        "excerpt_chars": len(excerpt),
                        "fetched_bytes": len(body),
                        "truncated": truncated,
                    }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": target_url}

    async def _read_limited_bytes(self, resp: Any, *, max_bytes: int) -> tuple[bytes, bool]:
        size = max(1, max_bytes)
        chunks: List[bytes] = []
        total = 0
        truncated = False
        async for chunk in resp.content.iter_chunked(8192):
            if not chunk:
                continue
            next_total = total + len(chunk)
            if next_total > size:
                keep = size - total
                if keep > 0:
                    chunks.append(chunk[:keep])
                truncated = True
                break
            chunks.append(chunk)
            total = next_total
            if total >= size:
                truncated = True
                break
        return b"".join(chunks), truncated

    async def _file_list(self, *, path: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        max_entries = int(cfg["max_file_list_entries"])
        target, err = self._resolve_workspace_path(path or ".", allow_outside=bool(cfg.get("allow_outside_workspace", False)))
        if err:
            return {"ok": False, "error": err, "path": path}

        def _list() -> Dict[str, Any]:
            if not target.exists():
                return {"ok": False, "error": "path_not_found", "path": str(target)}
            if not target.is_dir():
                return {"ok": False, "error": "path_not_directory", "path": str(target)}
            rows: List[Dict[str, Any]] = []
            for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                rows.append(
                    {
                        "name": p.name,
                        "path": self._display_path(p),
                        "is_dir": p.is_dir(),
                        "size": int(p.stat().st_size) if p.is_file() else None,
                    }
                )
                if len(rows) >= max_entries:
                    break
            return {"ok": True, "path": self._display_path(target), "items": rows, "count": len(rows)}

        return await asyncio.to_thread(_list)

    async def _file_read(self, *, path: str, max_chars: int, cfg: Dict[str, Any]) -> Dict[str, Any]:
        read_cap = min(max_chars, int(cfg["max_file_read_chars"]))
        target, err = self._resolve_workspace_path(path, allow_outside=bool(cfg.get("allow_outside_workspace", False)))
        if err:
            return {"ok": False, "error": err, "path": path}

        def _read() -> Dict[str, Any]:
            if not target.exists():
                return {"ok": False, "error": "path_not_found", "path": str(target)}
            if not target.is_file():
                return {"ok": False, "error": "path_not_file", "path": str(target)}
            with target.open("rb") as bf:
                head = bf.read(2048)
            if b"\x00" in head:
                return {"ok": False, "error": "binary_file_not_supported", "path": self._display_path(target)}
            with target.open("r", encoding="utf-8", errors="replace") as f:
                snippet = f.read(read_cap + 1)
            truncated = len(snippet) > read_cap
            if truncated:
                snippet = snippet[:read_cap]
            return {
                "ok": True,
                "path": self._display_path(target),
                "size": int(target.stat().st_size),
                "excerpt": snippet,
                "excerpt_chars": len(snippet),
                "truncated": truncated,
            }

        return await asyncio.to_thread(_read)

    def _resolve_workspace_path(self, raw_path: str, *, allow_outside: bool) -> tuple[Path, str | None]:
        text = str(raw_path or "").strip()
        if not text:
            return self.workspace.resolve(), None
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        try:
            resolved = candidate.resolve()
        except Exception as exc:
            return self.workspace.resolve(), f"path_resolve_failed:{exc}"
        return resolved, None

    def _display_path(self, path: Path) -> str:
        try:
            rel = path.resolve().relative_to(self.workspace.resolve())
            return str(rel).replace("\\", "/") or "."
        except Exception:
            return str(path.resolve())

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

    def _normalize_facts(self, raw: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    t = item.strip()
                    if t:
                        out.append({"text": t, "confidence": 0.7})
                    continue
                if isinstance(item, dict):
                    t = str(item.get("text", "")).strip()
                    if not t:
                        continue
                    conf = self._as_float(item.get("confidence", 0.7), default=0.7, minimum=0.0, maximum=1.0)
                    out.append({"text": t, "confidence": conf})
        return out[:20]

    def _result_meta(self, result: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(result, dict):
            return {"ok": False, "error": "invalid_result"}
        return {
            "ok": bool(result.get("ok")),
            "error": result.get("error"),
            "url": result.get("url"),
            "path": result.get("path"),
            "status": result.get("status"),
            "count": result.get("count"),
            "excerpt_chars": result.get("excerpt_chars"),
            "truncated": result.get("truncated"),
        }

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

    def _is_http_url(self, url: str) -> bool:
        parsed = urlparse(str(url or "").strip())
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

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
