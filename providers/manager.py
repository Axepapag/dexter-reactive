from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import yaml


@dataclass
class SlotConfig:
    name: str
    provider: str
    model: str
    system_prompt: str
    max_context_tokens: int = 700000
    timeout_ms: int = 60000
    temperature: float = 1.0
    api_key_env: Optional[str] = None
    base_url: Optional[str] = None


class SlotManager:
    def __init__(self, slots_config_path: Path):
        self.slots_config_path = slots_config_path
        self._slots: Dict[str, SlotConfig] = {}
        self._providers: Dict[str, Dict[str, Any]] = {}
        self._session: Optional[aiohttp.ClientSession] = None
        self._active_counts: Dict[str, int] = {}
        self._load()

    def _load(self) -> None:
        def _to_int(v: Any, default: int) -> int:
            if isinstance(v, int):
                return v
            if isinstance(v, float):
                return int(v)
            if isinstance(v, str):
                s = v.strip().replace(",", "").replace("_", "")
                if s:
                    try:
                        return int(float(s))
                    except Exception:
                        return default
            return default

        with self.slots_config_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        self._providers = data.get("providers") or {}
        slots = data.get("slots") or []
        for s in slots:
            cfg = SlotConfig(
                name=s["name"],
                provider=s["provider"],
                model=s["model"],
                system_prompt=s.get("system_prompt", ""),
                max_context_tokens=_to_int(s.get("max_context_tokens", 700000), 700000),
                timeout_ms=_to_int(s.get("timeout_ms", 60000), 60000),
                temperature=float(s.get("temperature", 1.0)),
                api_key_env=s.get("api_key_env"),
                base_url=s.get("base_url"),
            )
            if cfg.provider not in self._providers:
                raise ValueError(f"unknown_provider_for_slot:{cfg.name}:{cfg.provider}")
            self._slots[cfg.name] = cfg

    def get_slot(self, slot_name: str) -> SlotConfig:
        return self._slots[slot_name]

    def resolve_slot_connection(self, slot_name: str) -> Dict[str, Any]:
        """
        Resolve provider/base_url/api-key details for a slot.
        Keeps endpoint configuration logic centralized for non-chat workers.
        """
        slot = self.get_slot(slot_name)
        provider_cfg = self._providers.get(slot.provider) or {}
        base_url = str(slot.base_url or provider_cfg.get("base_url") or "").strip()
        api_key_env = slot.api_key_env or provider_cfg.get("api_key_env")
        api_key = None
        if api_key_env:
            api_key = os.getenv(str(api_key_env))
        return {
            "slot_name": slot.name,
            "provider": slot.provider,
            "model": slot.model,
            "timeout_ms": slot.timeout_ms,
            "base_url": base_url,
            "api_key_env": api_key_env,
            "api_key": api_key,
        }

    async def start(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession()

    async def stop(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def generate(
        self,
        slot_name: str,
        *,
        user_text: str,
        context_payload: Dict[str, Any],
        extra_system: str = "",
    ) -> Dict[str, Any]:
        slot = self.get_slot(slot_name)
        provider_cfg = self._providers.get(slot.provider) or {}
        base_url = slot.base_url or provider_cfg.get("base_url", "")
        api_key_env = slot.api_key_env or provider_cfg.get("api_key_env")
        api_key = None
        if api_key_env:
            api_key = os.getenv(api_key_env)
            if not api_key:
                return {"ok": False, "error": f"missing_api_key_env:{api_key_env}"}

        system_prompt = slot.system_prompt
        if extra_system:
            system_prompt = f"{system_prompt}\n\n{extra_system}"
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"CONTEXT:\n{json.dumps(context_payload, ensure_ascii=False, default=str)}\n\nINPUT:\n{user_text}"},
        ]

        self._active_counts[slot_name] = int(self._active_counts.get(slot_name, 0)) + 1
        try:
            provider = str(slot.provider or "").strip().lower()
            if provider in {"ollama", "ollama_cloud"}:
                return await self._call_ollama(base_url, slot, messages, api_key)
            if provider == "nvidia":
                return await self._call_openai_compat(base_url, slot, messages, api_key)
            return {"ok": False, "error": f"unsupported_provider:{slot.provider}"}
        finally:
            current = int(self._active_counts.get(slot_name, 0))
            if current <= 1:
                self._active_counts.pop(slot_name, None)
            else:
                self._active_counts[slot_name] = current - 1

    def is_slot_busy(self, slot_name: str) -> bool:
        return int(self._active_counts.get(slot_name, 0)) > 0

    async def _call_openai_compat(
        self,
        base_url: str,
        slot: SlotConfig,
        messages: List[Dict[str, str]],
        api_key: Optional[str],
    ) -> Dict[str, Any]:
        if not base_url:
            return {"ok": False, "error": f"missing base_url for slot {slot.name}"}
        if self._session is None:
            await self.start()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": slot.model,
            "messages": messages,
            "temperature": slot.temperature,
        }
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        try:
            timeout = aiohttp.ClientTimeout(total=slot.timeout_ms / 1000.0)
            async with self._session.post(endpoint, headers=headers, json=payload, timeout=timeout) as resp:
                text = await resp.text()
                if resp.status != 200:
                    return {"ok": False, "error": f"{resp.status}: {text}"}
                data = json.loads(text)
                content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                return {"ok": True, "text": content, "raw": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def _call_ollama(
        self,
        base_url: str,
        slot: SlotConfig,
        messages: List[Dict[str, str]],
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not base_url:
            return {"ok": False, "error": f"missing base_url for slot {slot.name}"}
        if self._session is None:
            await self.start()
        payload = {"model": slot.model, "messages": messages, "stream": False}
        endpoint = f"{base_url.rstrip('/')}/api/chat"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            timeout = aiohttp.ClientTimeout(total=slot.timeout_ms / 1000.0)
            async with self._session.post(endpoint, headers=headers, json=payload, timeout=timeout) as resp:
                text = await resp.text()
                if resp.status != 200:
                    return {"ok": False, "error": f"{resp.status}: {text}"}
                data = json.loads(text)
                message = data.get("message") or {}
                return {"ok": True, "text": (message.get("content") or "").strip(), "raw": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
