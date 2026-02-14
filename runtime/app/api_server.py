from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Deque, Dict, List
from urllib.parse import urlparse
from urllib.request import urlopen
import socket

import yaml
from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, WebSocketException, Depends, Query, Request
from fastapi.security import APIKeyHeader
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

try:
    import edge_tts
except Exception:
    edge_tts = None

ROOT = Path(__file__).resolve().parents[3]

from core.runtime.bus.events import Event
from core.runtime.kernel import RuntimeKernel
from core.runtime.log_sanitizer import sanitize_for_logs

_CHAT_ROUTE_RE = re.compile(
    r"^\s*@(?P<tag>forge|sub|subconscious|suba|subb|memory|mem)\b[\s:,-]*(?P<body>.*)$",
    re.IGNORECASE,
)


class UserInputRequest(BaseModel):
    text: str = Field(min_length=1)
    source: str = Field(default="api")


class ChatUserRequest(BaseModel):
    message: str = Field(min_length=1)


class ConfigSetRequest(BaseModel):
    path: str = Field(min_length=1)
    path: str
    recursive: bool = False
    op: Literal["list_dir","read_file","write_file","delete_file"] = "read_file"
class SttControlRequest(BaseModel):
    mode: str | None = None
    buffer_id: str | None = None
    auto_send_silence_sec: float | None = None
    correction_attempts: int | None = None
    submit_to_dexter: bool | None = None
    recording_enabled: bool | None = None
    recording_mode: str | None = None
    push_to_talk_active: bool | None = None
    rotate_recording: bool | None = None


class MissionStateUpdateRequest(BaseModel):
    mission: str = Field(min_length=1)
    sub_objectives: List[str] = Field(default_factory=list)
    importance: float = 0.95


class ChatBufferSubmitRequest(BaseModel):
    text: str | None = None
    source: str = Field(default="chat_user")
    clear_after_submit: bool = True


class ForgeSubmitRequest(BaseModel):
    intent: str = Field(min_length=1)
    reason: str = Field(default="direct_forge_chat")


class OpenAIChatCompletionsRequest(BaseModel):
    model: str | None = None
    messages: List[Dict[str, Any]] = Field(default_factory=list, min_length=1)
    stream: bool = False
    user: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None


class OpenAIResponsesRequest(BaseModel):
    model: str | None = None
    input: Any
    stream: bool = False
    user: str | None = None


class RuntimeApiState:
    def __init__(self) -> None:
        self.sup = RuntimeKernel(ROOT)
        self.started = False
        self.output_history: Deque[Dict[str, Any]] = deque(maxlen=5000)
        self.output_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=10000)
        self.internal_history: Deque[Dict[str, Any]] = deque(maxlen=10000)
        self.listener_task: asyncio.Task | None = None
        self.listener_stop = asyncio.Event()
        self.listener_errors: Deque[Dict[str, Any]] = deque(maxlen=50)
        self._event_counters: Dict[str, int] = {}
        self.chat_buffers: Dict[str, Dict[str, Any]] = {}
        self.connector_lock = asyncio.Lock()
        self.latest_mission: Dict[str, Any] = {
            "mission": "Care for Jeffrey and advance his goals safely and effectively.",
            "sub_objectives": [],
            "importance": 0.95,
            "ts": None,
            "turn": None,
        }
        self.stt_state: Dict[str, Any] = {
            "mode": "always_listen",
            "buffer_id": "default",
            "auto_send_silence_sec": 5.0,
            "correction_attempts": 1,
            "submit_to_dexter": False,
            "recording_enabled": False,
            "recording_mode": "session",
            "push_to_talk_active": False,
            "recording_active": False,
            "recording_path": "",
            "recording_bytes": 0,
            "ts": None,
        }

    async def start(self) -> None:
        if self.started:
            return
        self.stt_state = self._load_stt_state_from_config()
        await self.sup.start()
        self.started = True
        self.listener_stop.clear()
        self.listener_task = asyncio.create_task(self._listen_outputs_guarded())

    async def stop(self) -> None:
        if not self.started:
            return
        self.listener_stop.set()
        if self.listener_task:
            self.listener_task.cancel()
            await asyncio.gather(self.listener_task, return_exceptions=True)
            self.listener_task = None
        await self.sup.stop()
        self.started = False

    async def _listen_outputs_guarded(self) -> None:
        while not self.listener_stop.is_set():
            try:
                await self._listen_outputs()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.listener_errors.append(
                    {
                        "ts": time.time(),
                        "error": str(exc),
                    }
                )
                await asyncio.sleep(0.5)

    async def _listen_outputs(self) -> None:
        q = self.sup.bus.subscribe("api_output_listener", ["*"])
        try:
            while not self.listener_stop.is_set():
                evt: Event = await q.get()
                payload = evt.payload or {}
                self._event_counters[evt.event_type] = self._event_counters.get(evt.event_type, 0) + 1
                item = {
                    "event_id": evt.event_id,
                    "event_type": evt.event_type,
                    "source_worker": evt.source_worker,
                    "correlation_id": evt.correlation_id,
                    "causation_id": evt.causation_id,
                    "ts": evt.ts,
                    "payload": sanitize_for_logs(payload),
                }
                self.internal_history.append(item)
                if evt.event_type == "user_facing_output":
                    msg = {
                        "event_id": evt.event_id,
                        "correlation_id": evt.correlation_id,
                        "causation_id": evt.causation_id,
                        "ts": evt.ts,
                        "text": str(payload.get("text", "")),
                        "kind": "response",
                        "source_worker": str(evt.source_worker),
                    }
                    self.output_history.append(msg)
                    try:
                        self.output_queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        pass
                elif evt.event_type == "dexter_worker_error":
                    code = str(payload.get("code", "dexter_error")).strip() or "dexter_error"
                    detail = payload.get("detail")
                    if isinstance(detail, dict):
                        detail_text = json.dumps(detail, ensure_ascii=False, default=str)
                    else:
                        detail_text = str(detail or "").strip()
                    text = f"[dexter_error] {code}"
                    if detail_text:
                        text += f" | {detail_text}"
                    msg = {
                        "event_id": evt.event_id,
                        "correlation_id": evt.correlation_id,
                        "causation_id": evt.causation_id,
                        "ts": evt.ts,
                        "text": text,
                        "kind": "error",
                        "source_worker": str(evt.source_worker),
                        "error_code": code,
                    }
                    self.output_history.append(msg)
                    try:
                        self.output_queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        pass
                elif evt.event_type == "tool_result_received":
                    text = json.dumps(
                        {
                            "ok": bool(payload.get("ok", False)),
                            "intent": payload.get("intent"),
                            "tool": payload.get("tool"),
                            "args": payload.get("args"),
                            "result": payload.get("result"),
                            "error": payload.get("error"),
                            "attempts_used": payload.get("attempts_used"),
                            "give_up_reason": payload.get("give_up_reason"),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                    msg = {
                        "event_id": evt.event_id,
                        "correlation_id": evt.correlation_id,
                        "causation_id": evt.causation_id,
                        "ts": evt.ts,
                        "text": text,
                        "kind": "forge_result",
                        "source_worker": str(evt.source_worker),
                    }
                    self.output_history.append(msg)
                    try:
                        self.output_queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        pass
                elif evt.event_type == "subconscious_insight":
                    text = str(payload.get("insight", "")).strip()
                    if not text:
                        text = json.dumps(payload, ensure_ascii=False, default=str)
                    msg = {
                        "event_id": evt.event_id,
                        "correlation_id": evt.correlation_id,
                        "causation_id": evt.causation_id,
                        "ts": evt.ts,
                        "text": text,
                        "kind": "subconscious_insight",
                        "source_worker": str(evt.source_worker),
                    }
                    self.output_history.append(msg)
                    try:
                        self.output_queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        pass
                elif evt.event_type == "chat_buffer_updated":
                    buffer_id = self._clean_buffer_id(str(payload.get("buffer_id", "default")))
                    current = self.chat_buffers.get(buffer_id, {})
                    self.chat_buffers[buffer_id] = {
                        **current,
                        "buffer_id": buffer_id,
                        "text": str(payload.get("text", "")),
                        "committed_text": str(payload.get("committed_text", "")),
                        "live_text": str(payload.get("live_text", "")),
                        "reason": str(payload.get("reason", "")),
                        "ts": float(payload.get("ts", evt.ts)),
                    }
                elif evt.event_type == "chat_buffer_autosend":
                    buffer_id = self._clean_buffer_id(str(payload.get("buffer_id", "default")))
                    current = self.chat_buffers.get(buffer_id, {"buffer_id": buffer_id})
                    current["last_autosend_text"] = str(payload.get("text", ""))
                    current["last_autosend_reason"] = str(payload.get("reason", ""))
                    current["last_autosend_ts"] = float(payload.get("ts", evt.ts))
                    self.chat_buffers[buffer_id] = current
                elif evt.event_type == "mission_objectives_patch":
                    self.latest_mission = {
                        "mission": str(payload.get("mission", self.latest_mission.get("mission", ""))),
                        "sub_objectives": [str(s) for s in (payload.get("sub_objectives") or [])],
                        "importance": float(payload.get("importance", 0.95)),
                        "ts": payload.get("ts", evt.ts),
                        "turn": payload.get("turn"),
                    }
                elif evt.event_type == "stt_state":
                    self.stt_state = {
                        **self.stt_state,
                        **{k: v for k, v in payload.items()},
                        "ts": payload.get("ts", evt.ts),
                    }
        finally:
            self.sup.bus.unsubscribe("api_output_listener")

    async def publish_user_input(self, *, text: str, source: str) -> str:
        if not self.started:
            raise RuntimeError("runtime_not_started")
        evt = Event(
            event_type="user_input_received",
            source_worker=source,
            payload={"text": text, "ts": time.time()},
        )
        await self.sup.bus.publish(evt)
        return evt.event_id

    async def publish_forge_direct(
        self,
        *,
        intent: str,
        source: str,
        correlation_id: str,
        reason: str = "chat_user_direct_forge",
        response_channel: str = "chat_outputs",
    ) -> str:
        if not self.started:
            raise RuntimeError("runtime_not_started")
        evt = Event(
            event_type="forge_request",
            source_worker=source,
            correlation_id=correlation_id,
            causation_id=correlation_id,
            payload={
                "intent": str(intent),
                "turn": 0,
                "reason": str(reason),
                "response_channel": str(response_channel),
                "ts": time.time(),
            },
        )
        await self.sup.bus.publish(evt)
        return correlation_id

    async def publish_subconscious_direct(
        self,
        *,
        message: str,
        target: str,
        source: str,
        correlation_id: str,
        response_channel: str = "chat_outputs",
        allow_forge: bool = True,
    ) -> str:
        if not self.started:
            raise RuntimeError("runtime_not_started")
        evt = Event(
            event_type="subconscious_direct_input",
            source_worker=source,
            correlation_id=correlation_id,
            causation_id=correlation_id,
            payload={
                "message": str(message),
                "target": str(target),
                "response_channel": str(response_channel),
                "allow_forge": bool(allow_forge),
                "ts": time.time(),
            },
        )
        await self.sup.bus.publish(evt)
        return correlation_id

    async def publish_memory_direct(
        self,
        *,
        message: str,
        source: str,
        correlation_id: str,
    ) -> str:
        if not self.started:
            raise RuntimeError("runtime_not_started")
        evt = Event(
            event_type="memory_direct_input",
            source_worker=source,
            correlation_id=correlation_id,
            causation_id=correlation_id,
            payload={
                "message": str(message),
                "source": str(source),
                "ts": time.time(),
            },
        )
        await self.sup.bus.publish(evt)
        return correlation_id

    def event_counts(self) -> Dict[str, int]:
        return dict(sorted(self._event_counters.items(), key=lambda kv: kv[0]))

    def _clean_buffer_id(self, raw: str) -> str:
        text = (raw or "").strip()
        if not text:
            return "default"
        safe = "".join(ch if ch.isalnum() or ch in "._:-" else "-" for ch in text).strip("-")
        return safe or "default"

    def get_chat_buffer(self, buffer_id: str) -> Dict[str, Any]:
        bid = self._clean_buffer_id(buffer_id)
        row = self.chat_buffers.get(bid) or {}
        return {
            "buffer_id": bid,
            "text": str(row.get("text", "")),
            "committed_text": str(row.get("committed_text", "")),
            "live_text": str(row.get("live_text", "")),
            "last_autosend_text": str(row.get("last_autosend_text", "")),
            "last_autosend_reason": str(row.get("last_autosend_reason", "")),
            "last_autosend_ts": row.get("last_autosend_ts"),
            "reason": str(row.get("reason", "")),
            "ts": row.get("ts"),
        }

    def get_mission_state(self) -> Dict[str, Any]:
        return dict(self.latest_mission)

    def _load_stt_state_from_config(self) -> Dict[str, Any]:
        cfg = _load_full_config()
        runtime = (cfg.get("runtime") or {}) if isinstance(cfg, dict) else {}
        input_stt = (runtime.get("input_stt") or {}) if isinstance(runtime, dict) else {}
        recording = (input_stt.get("recording") or {}) if isinstance(input_stt, dict) else {}
        return {
            "mode": str(input_stt.get("mode", "always_listen")),
            "buffer_id": self._clean_buffer_id(str(input_stt.get("buffer_id", "default"))),
            "auto_send_silence_sec": float(input_stt.get("auto_send_silence_sec", 5.0)),
            "correction_attempts": int(input_stt.get("correction_attempts", 1)),
            "submit_to_dexter": bool(input_stt.get("submit_to_dexter", False)),
            "recording_enabled": bool(recording.get("enabled", False)),
            "recording_mode": str(recording.get("mode", "session")),
            "push_to_talk_active": False,
            "recording_active": False,
            "recording_path": "",
            "recording_bytes": 0,
            "ts": time.time(),
        }

    def get_stt_state(self) -> Dict[str, Any]:
        return dict(self.stt_state)


def _parse_chat_route(message: str) -> Dict[str, str]:
    text = str(message or "")
    m = _CHAT_ROUTE_RE.match(text)
    if not m:
        return {"route": "dexter", "target": "dexter", "message": text.strip()}
    tag = str(m.group("tag") or "").strip().lower()
    body = str(m.group("body") or "").strip()
    if not body:
        return {"route": "invalid", "target": "", "message": "", "error": "empty_routed_message"}
    if tag == "forge":
        return {"route": "forge", "target": "forge", "message": body}
    if tag in {"sub", "subconscious"}:
        return {"route": "subconscious", "target": "both", "message": body}
    if tag == "suba":
        return {"route": "subconscious", "target": "subconscious_a", "message": body}
    if tag == "subb":
        return {"route": "subconscious", "target": "subconscious_b", "message": body}
    if tag in {"memory", "mem"}:
        return {"route": "memory", "target": "memory", "message": body}
    return {"route": "dexter", "target": "dexter", "message": text.strip()}


async def _dispatch_chat_message(*, text: str, source: str) -> Dict[str, Any]:
    route = _parse_chat_route(text)
    route_name = str(route.get("route", "dexter"))
    target = str(route.get("target", "dexter"))
    body = str(route.get("message", "")).strip()
    if route_name == "invalid":
        route_name = "dexter"
        target = "dexter"
        body = str(text or "").strip()
    if not body:
        raise HTTPException(status_code=400, detail="chat_message_empty")

    if route_name == "forge":
        corr = str(uuid.uuid4())
        event_id = await state.publish_forge_direct(
            intent=body,
            source=f"{source or 'chat_user'}_forge",
            correlation_id=corr,
            reason="chat_user_direct_forge",
            response_channel="chat_outputs",
        )
        return {"event_id": event_id, "route": route_name, "target": target}

    if route_name == "subconscious":
        corr = str(uuid.uuid4())
        event_id = await state.publish_subconscious_direct(
            message=body,
            target=target,
            source=f"{source or 'chat_user'}_sub",
            correlation_id=corr,
            response_channel="chat_outputs",
            allow_forge=True,
        )
        return {"event_id": event_id, "route": route_name, "target": target}

    if route_name == "memory":
        corr = str(uuid.uuid4())
        event_id = await state.publish_memory_direct(
            message=body,
            source=f"{source or 'chat_user'}_mem",
            correlation_id=corr,
        )
        return {"event_id": event_id, "route": route_name, "target": target}

    event_id = await state.publish_user_input(text=body, source=source)
    return {"event_id": event_id, "route": "dexter", "target": "dexter"}


class DexterBoxManager:
    def __init__(self, root: Path):
        self.root = root
        self.proc: subprocess.Popen | None = None
        self.browser_path: str | None = None
        self.cdp_url: str = "http://127.0.0.1:9222"
        self.user_data_dir = self.root / "data" / "cdp_profile"
        self.user_data_dir.mkdir(parents=True, exist_ok=True)

    def _discover_browser(self) -> str | None:
        candidates: List[str] = []
        for name in ("msedge", "chrome", "chromium", "brave"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        win_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for p in win_paths:
            if Path(p).exists():
                candidates.append(p)
        return candidates[0] if candidates else None

    def _is_cdp_alive(self, cdp_url: str) -> Dict[str, Any] | None:
        try:
            with urlopen(cdp_url.rstrip("/") + "/json/version", timeout=1.2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    return data
        except Exception:
            return None
        return None

    def status(self) -> Dict[str, Any]:
        cdp = self._is_cdp_alive(self.cdp_url)
        proc_running = bool(self.proc and self.proc.poll() is None)
        return {
            "success": True,
            "running": proc_running or bool(cdp),
            "cdp_url": self.cdp_url,
            "browser_path": self.browser_path,
            "pid": int(self.proc.pid) if (self.proc and self.proc.poll() is None) else None,
            "cdp": cdp,
        }

    def start(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = payload or {}
        requested_cdp = str(payload.get("cdp_url") or self.cdp_url).strip()
        if requested_cdp:
            self.cdp_url = requested_cdp
        alive = self._is_cdp_alive(self.cdp_url)
        if alive:
            return {
                "success": True,
                "already_running": True,
                "cdp_url": self.cdp_url,
                "browser_path": self.browser_path,
                "cdp": alive,
            }

        browser_exe = str(payload.get("browser_executable", "")).strip() or self._discover_browser()
        if not browser_exe:
            return {"success": False, "error": "no_browser_found"}
        self.browser_path = browser_exe

        parsed = urlparse(self.cdp_url if "://" in self.cdp_url else f"http://{self.cdp_url}")
        port = int(parsed.port or 9222)
        host = parsed.hostname or "127.0.0.1"
        headless = bool(payload.get("headless", False))
        start_url = str(payload.get("start_url", "about:blank"))

        args = [
            browser_exe,
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-features=Translate,MediaRouter",
        ]
        if headless:
            args.append("--headless=new")
        args.append(start_url)

        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]

        try:
            self.proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            return {"success": False, "error": f"launch_failed:{exc}"}

        check_url = f"http://{host}:{port}"
        self.cdp_url = check_url
        deadline = time.time() + 15.0
        while time.time() < deadline:
            cdp = self._is_cdp_alive(check_url)
            if cdp:
                return {
                    "success": True,
                    "already_running": False,
                    "pid": self.proc.pid if self.proc else None,
                    "cdp_url": check_url,
                    "browser_path": self.browser_path,
                    "cdp": cdp,
                }
            time.sleep(0.25)

        return {
            "success": False,
            "error": "cdp_not_ready_timeout",
            "pid": self.proc.pid if self.proc else None,
            "cdp_url": check_url,
            "browser_path": self.browser_path,
        }

    def stop(self) -> Dict[str, Any]:
        if not self.proc or self.proc.poll() is not None:
            self.proc = None
            return {"success": True, "stopped": False, "reason": "not_running"}
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3.0)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        finally:
            self.proc = None
        return {"success": True, "stopped": True}


def _config_paths() -> Dict[str, Path]:
    return {
        "runtime": ROOT / "configs" / "runtime.yaml",
        "slots": ROOT / "configs" / "slots.yaml",
        "context_layers": ROOT / "configs" / "context_layers.yaml",
    }


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _write_yaml(path: Path, data: Dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=False)


def _set_deep(obj: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return
    node: Dict[str, Any] = obj
    for key in parts[:-1]:
        cur = node.get(key)
        if not isinstance(cur, dict):
            cur = {}
            node[key] = cur
        node = cur
    node[parts[-1]] = value


def _load_full_config() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, p in _config_paths().items():
        out[k] = _read_yaml(p)
    return out


def _save_config_path(path_key: str, dotted_path: str, value: Any) -> None:
    paths = _config_paths()
    if path_key not in paths:
        raise ValueError(f"unknown_config_namespace:{path_key}")
    data = _read_yaml(paths[path_key])
    _set_deep(data, dotted_path, value)
    _write_yaml(paths[path_key], data)


def _openai_model_ids() -> List[str]:
    primary = str(os.getenv("DEXTER_OPENAI_MODEL_ID", "dexter-reactive")).strip() or "dexter-reactive"
    aliases_raw = str(os.getenv("DEXTER_OPENAI_MODEL_ALIASES", "")).strip()
    aliases = [primary]
    if aliases_raw:
        aliases.extend([a.strip() for a in aliases_raw.split(",") if a.strip()])
    dedup: List[str] = []
    seen: set[str] = set()
    for mid in aliases:
        if mid in seen:
            continue
        dedup.append(mid)
        seen.add(mid)
    return dedup


def _api_key_required_value() -> str:
    """
    Returns the required API key value when auth is enabled, else empty string.
    Auth is enabled only when:
    - DEXTER_API_KEY is non-empty, and
    - DEXTER_API_KEY_REQUIRED is truthy (1/true/yes/on).
    """
    expected = str(os.getenv("DEXTER_API_KEY", "")).strip()
    if not expected:
        return ""
    required_raw = str(os.getenv("DEXTER_API_KEY_REQUIRED", "false")).strip().lower()
    required = required_raw in {"1", "true", "yes", "on"}
    return expected if required else ""


def _openai_timeout_sec() -> float:
    raw = str(os.getenv("DEXTER_CONNECTOR_TIMEOUT_SEC", "90")).strip()
    try:
        value = float(raw)
    except Exception:
        value = 90.0
    return max(5.0, min(value, 300.0))


def _openai_error(message: str, *, status_code: int = 400, code: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": "invalid_request_error" if status_code < 500 else "server_error",
                "code": code,
            }
        },
    )


def _require_openai_auth(authorization: str | None) -> JSONResponse | None:
    expected = _api_key_required_value()
    if not expected:
        return None
    token = ""
    if authorization:
        prefix = "Bearer "
        if authorization.startswith(prefix):
            token = authorization[len(prefix) :].strip()
    if token != expected:
        return _openai_error("Invalid API key.", status_code=401, code="invalid_api_key")
    return None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text.strip()
        if isinstance(content.get("content"), str):
            return str(content.get("content")).strip()
        return ""
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item.strip())
                continue
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type", "")).strip().lower()
            if item_type in {"text", "input_text", "output_text"} and isinstance(item.get("text"), str):
                parts.append(str(item.get("text")).strip())
                continue
            if isinstance(item.get("text"), str):
                parts.append(str(item.get("text")).strip())
        return "\n".join([p for p in parts if p]).strip()
    return ""


def _messages_from_responses_input(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    if isinstance(value, dict):
        if "messages" in value and isinstance(value["messages"], list):
            return [m for m in value["messages"] if isinstance(m, dict)]
        if "role" in value:
            return [value]
        text = _content_to_text(value)
        if text:
            return [{"role": "user", "content": text}]
        return []
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            out.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        if "role" in item:
            out.append(item)
            continue
        item_type = str(item.get("type", "")).strip().lower()
        if item_type == "message":
            role = str(item.get("role") or "user")
            out.append({"role": role, "content": item.get("content", "")})
            continue
        text = _content_to_text(item)
        if text:
            out.append({"role": "user", "content": text})
    return out


def _build_connector_input(messages: List[Dict[str, Any]]) -> str:
    system_rows: List[str] = []
    convo_rows: List[tuple[str, str]] = []
    for row in messages:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role", "user")).strip().lower() or "user"
        text = _content_to_text(row.get("content"))
        if not text:
            continue
        if role == "system":
            system_rows.append(text)
        elif role in {"user", "assistant", "tool"}:
            convo_rows.append((role, text))
    last_user = ""
    for role, text in reversed(convo_rows):
        if role == "user":
            last_user = text
            break
    if not last_user:
        raise ValueError("messages must include at least one user message with text content")
    if len(convo_rows) <= 1 and not system_rows:
        return last_user
    parts: List[str] = []
    if system_rows:
        parts.append("System guidance from client:\n" + "\n\n".join(system_rows[-2:]))
    history_rows = convo_rows[:-1]
    if history_rows:
        snippet = "\n".join([f"{r.upper()}: {t}" for r, t in history_rows[-6:]])
        if snippet.strip():
            parts.append("Recent conversation context:\n" + snippet)
    parts.append("Latest user message:\n" + last_user)
    return "\n\n".join(parts).strip()[:24000]


async def _wait_for_user_facing_output(*, q: asyncio.Queue, start_ts: float, timeout_sec: float) -> Dict[str, Any]:
    deadline = time.time() + max(1.0, timeout_sec)
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("connector_timeout")
        evt: Event = await asyncio.wait_for(q.get(), timeout=remaining)
        payload = evt.payload or {}
        text = str(payload.get("text", "")).strip()
        if not text:
            continue
        if float(evt.ts) + 0.0001 < start_ts:
            continue
        return {"event_id": evt.event_id, "ts": evt.ts, "text": text}


def _openai_chat_completion_response(*, request_id: str, model: str, created: int, text: str) -> Dict[str, Any]:
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }


def _openai_response_api_payload(*, request_id: str, model: str, created: int, text: str) -> Dict[str, Any]:
    return {
        "id": request_id,
        "object": "response",
        "created_at": created,
        "model": model,
        "status": "completed",
        "output": [
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "text": {"format": {"type": "text"}},
    }


def _openai_chat_streaming_response(*, request_id: str, model: str, created: int, text: str) -> StreamingResponse:
    async def gen() -> AsyncGenerator[bytes, None]:
        first = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        chunk = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        }
        done = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        for row in (first, chunk, done):
            yield f"data: {json.dumps(row, ensure_ascii=False)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


state = RuntimeApiState()
dexterbox = DexterBoxManager(ROOT)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    await state.start()
    try:
        yield
    finally:
        await state.stop()


app = FastAPI(title="Dexter Reactive API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/ui", StaticFiles(directory=str(ROOT / "core" / "runtime" / "app" / "static"), html=True), name="ui")

API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)

async def verify_auth(
    api_key_header: str | None = Depends(api_key_header),
    api_key_query: str | None = Query(default=None, alias="key"),
) -> str | None:
    expected = _api_key_required_value()
    if not expected:
        return None  # No auth configured, allow access
    
    # Check header then query
    token = api_key_header or api_key_query
    if not token or token != expected:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API Key",
        )
    return token

async def verify_ws_auth(
    websocket: WebSocket,
    key: str | None = Query(default=None),
) -> None:
    expected = _api_key_required_value()
    if not expected:
        return
    header_token = (websocket.headers.get("x-api-key") or "").strip()
    auth_header = (websocket.headers.get("authorization") or "").strip()
    bearer_token = ""
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
    token = (key or header_token or bearer_token or "").strip()
    if token != expected:
        # For websocket routes, raise a websocket-specific auth error instead of
        # HTTPException to avoid ASGI protocol mismatch.
        raise WebSocketException(code=1008, reason="Invalid API Key")

@app.get("/health")
async def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "runtime_started": state.started,
        "dropped_events": state.sup.bus.dropped_events,
        "event_counts": state.event_counts(),
        "listener_errors": list(state.listener_errors),
    }


@app.get("/v1/models")
async def openai_models(authorization: str | None = Header(default=None)) -> Any:
    auth_err = _require_openai_auth(authorization)
    if auth_err is not None:
        return auth_err
    now = int(time.time())
    return {
        "object": "list",
        "data": [{"id": model_id, "object": "model", "created": now, "owned_by": "dexter"} for model_id in _openai_model_ids()],
    }


@app.post("/v1/chat/completions")
async def openai_chat_completions(
    req: OpenAIChatCompletionsRequest,
    authorization: str | None = Header(default=None),
) -> Any:
    auth_err = _require_openai_auth(authorization)
    if auth_err is not None:
        return auth_err
    allowed_models = _openai_model_ids()
    model = (req.model or allowed_models[0]).strip()
    if model not in allowed_models:
        return _openai_error(f"Unknown model '{model}'.", status_code=404, code="model_not_found")
    try:
        prompt = _build_connector_input(req.messages)
    except ValueError as exc:
        return _openai_error(str(exc), status_code=400, code="invalid_messages")

    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    timeout_sec = _openai_timeout_sec()
    try:
        async with state.connector_lock:
            sub_name = f"openai_chat_{uuid.uuid4().hex}"
            q = state.sup.bus.subscribe(sub_name, ["user_facing_output"])
            started_at = time.time()
            try:
                await state.publish_user_input(text=prompt, source="chatgpt_connector")
                result = await _wait_for_user_facing_output(q=q, start_ts=started_at, timeout_sec=timeout_sec)
            finally:
                state.sup.bus.unsubscribe(sub_name)
    except RuntimeError as exc:
        return _openai_error(str(exc), status_code=409, code="runtime_not_started")
    except TimeoutError:
        return _openai_error(
            f"No Dexter response before timeout ({int(timeout_sec)}s).",
            status_code=504,
            code="gateway_timeout",
        )
    text = str(result.get("text", "")).strip()
    if req.stream:
        return _openai_chat_streaming_response(request_id=request_id, model=model, created=created, text=text)
    return _openai_chat_completion_response(request_id=request_id, model=model, created=created, text=text)


@app.post("/v1/responses")
async def openai_responses(
    req: OpenAIResponsesRequest,
    authorization: str | None = Header(default=None),
) -> Any:
    auth_err = _require_openai_auth(authorization)
    if auth_err is not None:
        return auth_err
    allowed_models = _openai_model_ids()
    model = (req.model or allowed_models[0]).strip()
    if model not in allowed_models:
        return _openai_error(f"Unknown model '{model}'.", status_code=404, code="model_not_found")

    messages = _messages_from_responses_input(req.input)
    try:
        prompt = _build_connector_input(messages)
    except ValueError as exc:
        return _openai_error(str(exc), status_code=400, code="invalid_input")

    request_id = f"resp_{uuid.uuid4().hex}"
    created = int(time.time())
    timeout_sec = _openai_timeout_sec()
    try:
        async with state.connector_lock:
            sub_name = f"openai_resp_{uuid.uuid4().hex}"
            q = state.sup.bus.subscribe(sub_name, ["user_facing_output"])
            started_at = time.time()
            try:
                await state.publish_user_input(text=prompt, source="chatgpt_connector")
                result = await _wait_for_user_facing_output(q=q, start_ts=started_at, timeout_sec=timeout_sec)
            finally:
                state.sup.bus.unsubscribe(sub_name)
    except RuntimeError as exc:
        return _openai_error(str(exc), status_code=409, code="runtime_not_started")
    except TimeoutError:
        return _openai_error(
            f"No Dexter response before timeout ({int(timeout_sec)}s).",
            status_code=504,
            code="gateway_timeout",
        )

    text = str(result.get("text", "")).strip()
    if req.stream:
        return _openai_chat_streaming_response(
            request_id=f"chatcmpl-{uuid.uuid4().hex}",
            model=model,
            created=created,
            text=text,
        )
    return _openai_response_api_payload(request_id=request_id, model=model, created=created, text=text)

@app.get("/system/network", dependencies=[Depends(verify_auth)])
async def system_network() -> Dict[str, Any]:
    ips = []
    try:
        # Get all local IPs
        hostname = socket.gethostname()
        for ip in socket.gethostbyname_ex(hostname)[2]:
            if not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return {"success": True, "hostname": socket.gethostname(), "ips": ips, "port": 8000}

@app.post("/runtime/start", dependencies=[Depends(verify_auth)])
async def runtime_start() -> Dict[str, Any]:
    await state.start()
    return {"ok": True, "runtime_started": state.started}


@app.post("/runtime/stop", dependencies=[Depends(verify_auth)])
async def runtime_stop() -> Dict[str, Any]:
    await state.stop()
    return {"ok": True, "runtime_started": state.started}


@app.post("/input", dependencies=[Depends(verify_auth)])
async def input_text(req: UserInputRequest) -> Dict[str, Any]:
    try:
        event_id = await state.publish_user_input(text=req.text, source=req.source)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "event_id": event_id}


@app.post("/chat/user", dependencies=[Depends(verify_auth)])
async def chat_user(req: ChatUserRequest) -> Dict[str, Any]:
    try:
        dispatched = await _dispatch_chat_message(text=req.message, source="chat_user")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "event_id": dispatched.get("event_id"),
        "route": dispatched.get("route"),
        "target": dispatched.get("target"),
    }


@app.get("/chat-buffer/{buffer_id}", dependencies=[Depends(verify_auth)])
async def chat_buffer_get(buffer_id: str) -> Dict[str, Any]:
    return {"success": True, "buffer": state.get_chat_buffer(buffer_id)}


@app.post("/chat-buffer/{buffer_id}/submit", dependencies=[Depends(verify_auth)])
async def chat_buffer_submit(buffer_id: str, req: ChatBufferSubmitRequest) -> Dict[str, Any]:
    text = (req.text or "").strip()
    if not text:
        text = str(state.get_chat_buffer(buffer_id).get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="chat_buffer_empty")
    try:
        dispatched = await _dispatch_chat_message(text=text, source=req.source)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "event_id": dispatched.get("event_id"),
        "route": dispatched.get("route"),
        "target": dispatched.get("target"),
    }


@app.post("/forge/submit", dependencies=[Depends(verify_auth)])
async def forge_submit(req: ForgeSubmitRequest) -> Dict[str, Any]:
    if not state.started:
        raise HTTPException(status_code=409, detail="runtime_not_started")
    intent = str(req.intent or "").strip()
    if not intent:
        raise HTTPException(status_code=400, detail="forge_intent_empty")
    evt = Event(
        event_type="forge_request",
        source_worker="forge_user",
        payload={
            "intent": intent,
            "turn": 0,
            "reason": str(req.reason or "direct_forge_chat"),
            "ts": time.time(),
        },
    )
    await state.sup.bus.publish(evt)
    return {"success": True, "event_id": evt.event_id}


@app.post("/dexterbox/start", dependencies=[Depends(verify_auth)])
async def dexterbox_start(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    return await asyncio.to_thread(dexterbox.start, payload)


@app.get("/dexterbox/status", dependencies=[Depends(verify_auth)])
async def dexterbox_status() -> Dict[str, Any]:
    return await asyncio.to_thread(dexterbox.status)


@app.post("/dexterbox/stop", dependencies=[Depends(verify_auth)])
async def dexterbox_stop() -> Dict[str, Any]:
    return await asyncio.to_thread(dexterbox.stop)


@app.get("/outputs", dependencies=[Depends(verify_auth)])
async def outputs(limit: int = 50) -> Dict[str, Any]:
    n = max(1, min(int(limit), 5000))
    rows = list(state.output_history)[-n:]
    return {"ok": True, "count": len(rows), "items": rows}


@app.get("/config/full", dependencies=[Depends(verify_auth)])
async def config_full() -> Dict[str, Any]:
    return {"success": True, "config": _load_full_config()}


@app.post("/config/set", dependencies=[Depends(verify_auth)])
async def config_set(req: ConfigSetRequest) -> Dict[str, Any]:
    dotted = req.path.strip()
    if not dotted or "." not in dotted:
        raise HTTPException(status_code=400, detail="path must be namespaced, e.g. runtime.output_tts.enabled")
    ns, inner = dotted.split(".", 1)
    try:
        _save_config_path(ns, inner, req.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@app.get("/stt/state", dependencies=[Depends(verify_auth)])
async def stt_state_get() -> Dict[str, Any]:
    return {"success": True, "state": state.get_stt_state()}


@app.post("/stt/control", dependencies=[Depends(verify_auth)])
async def stt_control(req: SttControlRequest) -> Dict[str, Any]:
    updates: Dict[str, Any] = {}
    if req.mode is not None:
        mode = str(req.mode).strip()
        if mode not in {"always_listen", "push_to_talk", "wake_word"}:
            raise HTTPException(status_code=400, detail="invalid_mode")
        _save_config_path("runtime", "input_stt.mode", mode)
        updates["mode"] = mode
    if req.auto_send_silence_sec is not None:
        val = max(0.2, float(req.auto_send_silence_sec))
        _save_config_path("runtime", "input_stt.auto_send_silence_sec", val)
        updates["auto_send_silence_sec"] = val
    if req.correction_attempts is not None:
        val = max(0, int(req.correction_attempts))
        _save_config_path("runtime", "input_stt.correction_attempts", val)
        updates["correction_attempts"] = val
    if req.submit_to_dexter is not None:
        val = bool(req.submit_to_dexter)
        _save_config_path("runtime", "input_stt.submit_to_dexter", val)
        updates["submit_to_dexter"] = val
    if req.recording_enabled is not None:
        val = bool(req.recording_enabled)
        _save_config_path("runtime", "input_stt.recording.enabled", val)
        updates["recording_enabled"] = val
    if req.recording_mode is not None:
        mode = str(req.recording_mode).strip() or "session"
        _save_config_path("runtime", "input_stt.recording.mode", mode)
        updates["recording_mode"] = mode
    if req.push_to_talk_active is not None:
        updates["push_to_talk_active"] = bool(req.push_to_talk_active)
    if req.rotate_recording:
        updates["recording_path"] = ""
        updates["recording_bytes"] = 0
        updates["recording_active"] = False

    state.stt_state = {
        **state.stt_state,
        **updates,
        "ts": time.time(),
    }
    await state.sup.bus.publish(
        Event(
            event_type="stt_state",
            source_worker="api_server",
            payload=state.get_stt_state(),
        )
    )
    return {"success": True, "state": state.get_stt_state()}


@app.get("/mission/state", dependencies=[Depends(verify_auth)])
async def mission_state_get() -> Dict[str, Any]:
    return {"success": True, "mission_state": state.get_mission_state()}


@app.post("/mission/state", dependencies=[Depends(verify_auth)])
async def mission_state_set(req: MissionStateUpdateRequest) -> Dict[str, Any]:
    mission = req.mission.strip()
    if not mission:
        raise HTTPException(status_code=400, detail="mission_empty")
    sub_objectives = [str(s).strip() for s in req.sub_objectives if str(s).strip()]
    sub_objectives = sub_objectives[:24]
    payload = {
        "mission": mission,
        "sub_objectives": sub_objectives,
        "importance": max(0.0, min(float(req.importance), 1.0)),
        "ts": time.time(),
    }
    await state.sup.bus.publish(
        Event(
            event_type="mission_objectives_patch",
            source_worker="api_server",
            payload=payload,
        )
    )
    state.latest_mission = {
        **payload,
        "turn": state.latest_mission.get("turn"),
    }
    return {"success": True, "mission_state": state.get_mission_state()}


@app.get("/tts/voices", dependencies=[Depends(verify_auth)])
async def tts_voices(provider: str = "edge_tts", locale: str = "", q: str = "", limit: int = 250) -> Dict[str, Any]:
    p = str(provider or "").strip().lower()
    if p != "edge_tts":
        raise HTTPException(status_code=400, detail="only edge_tts voice listing is supported")
    if edge_tts is None:
        return {"success": False, "provider": "edge_tts", "error": "edge_tts_not_installed"}

    locale_q = str(locale or "").strip().lower()
    text_q = str(q or "").strip().lower()
    max_rows = max(1, min(int(limit), 1000))

    try:
        voices = await edge_tts.list_voices()
    except Exception as exc:
        return {"success": False, "provider": "edge_tts", "error": f"edge_tts_voice_list_failed:{exc}"}

    out: List[Dict[str, Any]] = []
    for row in voices:
        short_name = str(row.get("ShortName", "")).strip()
        locale_name = str(row.get("Locale", "")).strip()
        friendly_name = str(row.get("FriendlyName", "")).strip()
        display_name = str(row.get("DisplayName", "")).strip()
        gender = str(row.get("Gender", "")).strip()
        voice_tag = row.get("VoiceTag") if isinstance(row.get("VoiceTag"), dict) else {}
        if locale_q and locale_q not in locale_name.lower():
            continue
        if text_q:
            hay = " ".join([short_name, locale_name, friendly_name, display_name, gender]).lower()
            if text_q not in hay:
                continue
        out.append(
            {
                "short_name": short_name,
                "locale": locale_name,
                "display_name": display_name,
                "friendly_name": friendly_name,
                "gender": gender,
                "content_categories": voice_tag.get("ContentCategories", []) if isinstance(voice_tag, dict) else [],
                "voice_personalities": voice_tag.get("VoicePersonalities", []) if isinstance(voice_tag, dict) else [],
            }
        )
        if len(out) >= max_rows:
            break

    return {"success": True, "provider": "edge_tts", "count": len(out), "voices": out}


@app.get("/stream", dependencies=[Depends(verify_auth)])
async def stream() -> StreamingResponse:
    async def event_gen() -> AsyncGenerator[bytes, None]:
        while True:
            item = await state.output_queue.get()
            payload = f"event: user_facing_output\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
            yield payload.encode("utf-8")

    return StreamingResponse(event_gen(), media_type="text/event-stream")


def _sse_format_event(*, event_type: str, data: Dict[str, Any]) -> bytes:
    payload = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    return payload.encode("utf-8")


@app.get("/stream/{channel}", dependencies=[Depends(verify_auth)])
async def stream_channel(channel: str) -> StreamingResponse:
    event_types = _trace_channel_event_types(channel)
    if not event_types:
        event_types = ["*"]

    async def event_gen() -> AsyncGenerator[bytes, None]:
        sub_name = f"sse_{channel}_{int(time.time()*1000)}"
        q = state.sup.bus.subscribe(sub_name, event_types)
        try:
            while True:
                evt: Event = await q.get()
                msg = {
                    "type": evt.event_type,
                    "content": sanitize_for_logs(evt.payload),
                    "source": evt.source_worker,
                    "ts": evt.ts,
                }
                yield _sse_format_event(event_type=evt.event_type, data=msg)
        finally:
            state.sup.bus.unsubscribe(sub_name)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


async def _ws_events(ws: WebSocket, name: str, event_types: List[str], channel: str) -> None:
    await ws.accept()
    q = state.sup.bus.subscribe(name, event_types)
    try:
        while True:
            evt: Event = await q.get()
            payload = {
                "type": evt.event_type,
                "content": sanitize_for_logs(evt.payload),
                "source": evt.source_worker,
                "ts": evt.ts,
            }
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    finally:
        state.sup.bus.unsubscribe(name)


async def _ws_chat_buffer(ws: WebSocket, buffer_id: str, name: str) -> None:
    await ws.accept()
    q = state.sup.bus.subscribe(
        name,
        [
            "chat_buffer_updated",
            "chat_buffer_autosend",
            "stt_state",
            "stt_recording_started",
            "stt_recording_saved",
            "stt_error",
            "stt_unavailable",
            "stt_recording_error",
        ],
    )
    target = state._clean_buffer_id(buffer_id)
    try:
        # Send snapshot immediately so clients can populate the buffer without waiting.
        await ws.send_text(
            json.dumps(
                {
                    "type": "chat_buffer_snapshot",
                    "content": state.get_chat_buffer(target),
                    "source": "api_server",
                    "ts": time.time(),
                },
                ensure_ascii=False,
            )
        )
        await ws.send_text(
            json.dumps(
                {
                    "type": "stt_state",
                    "content": state.get_stt_state(),
                    "source": "api_server",
                    "ts": time.time(),
                },
                ensure_ascii=False,
            )
        )
        while True:
            evt: Event = await q.get()
            payload = sanitize_for_logs(evt.payload)
            if evt.event_type in ("chat_buffer_updated", "chat_buffer_autosend"):
                row_buffer = state._clean_buffer_id(str((payload or {}).get("buffer_id", "default")))
                if row_buffer != target:
                    continue
            msg = {
                "type": evt.event_type,
                "content": payload,
                "source": evt.source_worker,
                "ts": evt.ts,
            }
            await ws.send_text(json.dumps(msg, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    finally:
        state.sup.bus.unsubscribe(name)


def _trace_channel_event_types(channel: str) -> List[str]:
    key = str(channel or "").strip().lower()
    if key == "forge":
        return [
            "forge_request",
            "forge_plan_resolved",
            "forge_execute_attempt",
            "forge_repair_suggested",
            "forge_skill_invocation",
            "forge_skill_result",
            "dexter_terminal_request",
            "tool_result_received",
        ]
    if key == "memory":
        return [
            "context_injection_ready_diff",
            "structured_knowledge_ready",
            "memory_retrieval_ready",
            "autonomy_tick",
            "tool_result_received",
        ]
    if key == "subconscious":
        return [
            "subconscious_insight",
            "context_injection_ready_full",
            "autonomy_tick",
        ]
    if key == "user":
        return ["user_facing_output"]
    if key == "internal":
        return ["*"]
    return []


@app.websocket("/ws/user")
async def ws_user(ws: WebSocket, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_user_{int(time.time()*1000)}"
    await _ws_events(ws, name=name, event_types=["user_facing_output"], channel="user")


@app.websocket("/ws/forge")
async def ws_forge(ws: WebSocket, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_forge_{int(time.time()*1000)}"
    await _ws_events(
        ws,
        name=name,
        event_types=[
            "forge_request",
            "forge_plan_resolved",
            "forge_execute_attempt",
            "forge_repair_suggested",
            "forge_skill_invocation",
            "forge_skill_result",
            "dexter_terminal_request",
            "tool_result_received",
        ],
        channel="forge",
    )


@app.websocket("/ws/memory")
async def ws_memory(ws: WebSocket, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_memory_{int(time.time()*1000)}"
    await _ws_events(ws, name=name, event_types=_trace_channel_event_types("memory"), channel="memory")


@app.websocket("/ws/subconscious")
async def ws_subconscious(ws: WebSocket, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_subconscious_{int(time.time()*1000)}"
    await _ws_events(
        ws,
        name=name,
        event_types=_trace_channel_event_types("subconscious"),
        channel="subconscious",
    )


@app.websocket("/ws/internal")
async def ws_internal(ws: WebSocket, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_internal_{int(time.time()*1000)}"
    await _ws_events(ws, name=name, event_types=["*"], channel="internal")


@app.websocket("/ws/trace/{channel}")
async def ws_trace_channel(ws: WebSocket, channel: str, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    event_types = _trace_channel_event_types(channel)
    if not event_types:
        event_types = ["*"]
    name = f"ws_trace_{channel}_{int(time.time()*1000)}"
    await _ws_events(ws, name=name, event_types=event_types, channel=channel)


@app.websocket("/ws/chat-buffer/{buffer_id}")
async def ws_chat_buffer(ws: WebSocket, buffer_id: str, key: str | None = Query(default=None)) -> None:
    await verify_ws_auth(ws, key)
    name = f"ws_chat_buffer_{buffer_id}_{int(time.time()*1000)}"
    await _ws_chat_buffer(ws, buffer_id=buffer_id, name=name)


if __name__ == "__main__":
    import uvicorn
    
    ssl_key = os.getenv("SSL_KEY_PATH") or str(ROOT / ".ssl" / "key.pem")
    ssl_cert = os.getenv("SSL_CERT_PATH") or str(ROOT / ".ssl" / "cert.pem")
    
    use_ssl = False
    if os.path.exists(ssl_key) and os.path.exists(ssl_cert):
        print(f"[*] SSL certificates found. Starting HTTPS server...")
        use_ssl = True
    else:
        print(f"[!] SSL certificates not found at {ssl_key} or {ssl_cert}. Starting HTTP server...")

    uvicorn.run(
        "core.runtime.app.api_server:app",
        host="0.0.0.0", 
        port=8000, 
        reload=False,
        ssl_keyfile=ssl_key if use_ssl else None,
        ssl_certfile=ssl_cert if use_ssl else None
    )
