import asyncio
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from core.instrumentation import InstrumentationSettings
from core.tracing import get_tracer

# Optional imports for specific providers
try:
    import boto3
    AWS_AVAILABLE = True
except ImportError:
    AWS_AVAILABLE = False

try:
    from ollama import AsyncClient as OllamaAsyncClient
    OLLAMA_AVAILABLE = True
except ImportError:
    OLLAMA_AVAILABLE = False
    OllamaAsyncClient = None


@dataclass
class ChatMessage:
    role: str
    content: str


@dataclass
class ChatResponse:
    content: str
    model: str
    success: bool = True
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None


def load_tool_agent_config(path: str) -> Dict[str, Any]:
    if not path:
        return {}
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def resolve_provider_config(config: Dict[str, Any], provider_name: str = None) -> Tuple[str, Dict[str, Any]]:
    """
    Resolves the configuration for a specific provider.
    Priority:
    1. 'providers' dictionary in core_config.json
    """
    if not provider_name:
        base_provider = config.get("provider", {})
        provider_name = base_provider.get("name", "openai")

    # Check new 'providers' structure
    providers = config.get("providers", {})
    if provider_name in providers:
        merged = dict(providers[provider_name])
        merged["name"] = provider_name
        # Map 'type' to 'provider_type' for internal consistency
        if "type" in merged:
            merged["provider_type"] = merged["type"]
        return provider_name, merged
        
    return provider_name, {"name": provider_name}


def determine_model(provider_config: Dict[str, Any], base_config: Dict[str, Any]) -> str:
    # 1. Check explicit override in base config
    if base_config.get("provider", {}).get("model"):
        return base_config["provider"]["model"]
    # 2. Check provider specific model
    model = provider_config.get("model")
    if model:
        return model
    # 3. Check provider specific models list (first one)
    models = provider_config.get("models") or []
    return models[0] if models else "gpt-4o-mini"


class AsyncAIProvider:
    """Async multi-provider AI client (OpenAI, Ollama, Gemini, Bedrock, Vertex)."""

    _SEMAPHORES: Dict[str, asyncio.Semaphore] = {}
    _SEMAPHORE_META: Dict[str, int] = {}
    _SEMAPHORE_LOCK = threading.Lock()
    _MODEL_CONTEXT_LIMITS: Dict[str, int] = {}
    _MODEL_CONTEXT_LOCK = threading.Lock()
    _CTX_OVERFLOW_RE = re.compile(
        r"input\s*\((\d+)\s*tokens\).*?context length\s*\((\d+)",
        flags=re.IGNORECASE | re.DOTALL,
    )

    def __init__(self, name: str, config: Dict[str, Any]):
        self.name = name
        self.config = config or {}
        self.provider_type = self.config.get("provider_type", "openai_compatible")
        self.api_key = self._get_api_key()
        self._session: Optional[aiohttp.ClientSession] = None
        self._ollama_client = None
        self._aws_bedrock_client = None

    def _provider_gate_key(self) -> str:
        base_url = str(self.config.get("base_url") or "").rstrip("/")
        return f"{self.provider_type.lower()}::{base_url}"

    @staticmethod
    def _estimate_tokens_conservative(text: str) -> int:
        if not text:
            return 0
        # Intentionally pessimistic so we avoid provider-side context overflows.
        return max(1, len(str(text)))

    def _estimate_formatted_tokens(self, formatted: List[Dict[str, Any]]) -> int:
        total = 0
        for item in formatted:
            total += 8
            total += self._estimate_tokens_conservative(str(item.get("role") or ""))
            total += self._estimate_tokens_conservative(str(item.get("content") or ""))
        return total

    @staticmethod
    def _truncate_middle(text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text
        if max_chars < 40:
            return text[:max_chars]
        head = int(max_chars * 0.65)
        tail = max_chars - head - 17
        if tail < 0:
            tail = 0
        return f"{text[:head]}\n...[truncated]...\n{text[-tail:] if tail else ''}"

    def _truncate_for_tokens(self, text: str, max_tokens: int) -> str:
        if max_tokens <= 0:
            return ""
        max_chars = max_tokens * 2
        return self._truncate_middle(str(text or ""), max_chars)

    def _model_context_limit(self, model: str) -> Optional[int]:
        model = str(model or "").strip()
        if not model:
            return None
        with self._MODEL_CONTEXT_LOCK:
            cached = self._MODEL_CONTEXT_LIMITS.get(model)
        if isinstance(cached, int) and cached > 0:
            return int(cached)
        configured = self.config.get("model_context_limits", {}) or {}
        if isinstance(configured, dict):
            val = configured.get(model)
            try:
                parsed = int(val)
                if parsed > 0:
                    return parsed
            except Exception:
                pass
        default_val = self.config.get("default_model_context_limit")
        try:
            parsed = int(default_val)
            if parsed > 0:
                return parsed
        except Exception:
            pass
        return None

    def _set_model_context_limit(self, model: str, limit: int) -> None:
        try:
            parsed = int(limit)
        except Exception:
            return
        if parsed <= 0:
            return
        model = str(model or "").strip()
        if not model:
            return
        with self._MODEL_CONTEXT_LOCK:
            self._MODEL_CONTEXT_LIMITS[model] = parsed

    def _extract_context_overflow(self, text: str) -> Optional[Tuple[int, int]]:
        raw = str(text or "")
        match = self._CTX_OVERFLOW_RE.search(raw)
        if not match:
            return None
        try:
            provided = int(match.group(1))
            limit = int(match.group(2))
            if provided > 0 and limit > 0:
                return provided, limit
        except Exception:
            return None
        return None

    def _trim_formatted_messages(self, formatted: List[Dict[str, Any]], target_tokens: int) -> List[Dict[str, Any]]:
        if target_tokens <= 0:
            return formatted[-1:] if formatted else []

        out = [{"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")} for m in formatted]
        if self._estimate_formatted_tokens(out) <= target_tokens:
            return out

        # First shrink the primary system prompt, which usually carries bundle/context.
        if out and out[0].get("role") == "system":
            other_tokens = self._estimate_formatted_tokens(out[1:])
            sys_budget = max(128, target_tokens - other_tokens - 16)
            out[0]["content"] = self._truncate_for_tokens(out[0].get("content") or "", sys_budget)

        # Drop oldest non-system messages until within limit (keep latest turns).
        while len(out) > 2 and self._estimate_formatted_tokens(out) > target_tokens:
            drop_index = 1 if out and out[0].get("role") == "system" else 0
            out.pop(drop_index)

        # Final hard clamp on the largest remaining content block.
        current = self._estimate_formatted_tokens(out)
        if current > target_tokens and out:
            idx = max(range(len(out)), key=lambda i: self._estimate_tokens_conservative(out[i].get("content") or ""))
            others = [m for i, m in enumerate(out) if i != idx]
            others_tokens = self._estimate_formatted_tokens(others) + 16
            allowed = max(64, target_tokens - others_tokens)
            out[idx]["content"] = self._truncate_for_tokens(out[idx].get("content") or "", allowed)
        return out

    def _max_concurrent_requests(self) -> int:
        configured = self.config.get("max_concurrent_requests")
        if configured is not None:
            try:
                return max(1, int(configured))
            except Exception:
                pass
        if self.provider_type.lower() == "ollama_cloud":
            return 2
        return 8

    def _get_provider_semaphore(self) -> asyncio.Semaphore:
        key = self._provider_gate_key()
        max_concurrent = self._max_concurrent_requests()
        with self._SEMAPHORE_LOCK:
            sem = self._SEMAPHORES.get(key)
            prior = self._SEMAPHORE_META.get(key)
            if sem is None or prior != max_concurrent:
                sem = asyncio.Semaphore(max_concurrent)
                self._SEMAPHORES[key] = sem
                self._SEMAPHORE_META[key] = max_concurrent
            return sem

    def _get_api_key(self) -> Optional[str]:
        if self.config.get("api_key_env"):
            return os.getenv(self.config["api_key_env"])
        return self.config.get("api_key")

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout_total = float(self.config.get("timeout_sec", 60))
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(
                    total=timeout_total,
                    connect=timeout_total,
                    sock_connect=timeout_total,
                    sock_read=timeout_total,
                )
            )
        return self._session

    async def chat(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        started = time.perf_counter()
        tracer = get_tracer()
        inst = InstrumentationSettings.from_config({})
        timeout_sec = float(self.config.get("timeout_sec", 60))

        async def _run_with_timeout(coro: asyncio.Future) -> ChatResponse:
            try:
                return await asyncio.wait_for(coro, timeout=timeout_sec)
            except asyncio.TimeoutError:
                return ChatResponse(
                    content=f"Timeout after {timeout_sec:.0f}s",
                    model=model,
                    success=False,
                )
            except Exception as exc:
                return ChatResponse(
                    content=f"Provider Error: {exc}",
                    model=model,
                    success=False,
                )

        ptype = self.provider_type.lower()
        gate = self._get_provider_semaphore()
        
        with tracer.span("llm.chat", provider=self.name, model=model, provider_type=ptype):
            async with gate:
                if ptype == "ollama":
                    resp = await _run_with_timeout(self._chat_ollama(messages, model, temperature, max_tokens))
                elif ptype == "ollama_cloud":
                    resp = await _run_with_timeout(self._chat_ollama_cloud(messages, model, temperature, max_tokens))
                elif ptype in ("google_gemini", "vertex_maas", "google_vertex"):
                     # "vertex_maas" often uses the same requests structure as Vertex AI or a raw endpoint. 
                     # For simpler integration, if it provides an absolute URL, we treat it as a REST call.
                     if "googleapis.com" in self.config.get("base_url", ""):
                         resp = await _run_with_timeout(self._chat_vertex_rest(messages, model, temperature, max_tokens))
                     else:
                         resp = await _run_with_timeout(self._chat_gemini(messages, model, temperature, max_tokens))
                elif ptype == "aws_bedrock":
                    resp = await _run_with_timeout(self._chat_aws_bedrock(messages, model, temperature, max_tokens))
                else:
                    # Default to OpenAI Compatible (NVIDIA, Groq, DeepSeek, LocalAI, etc.)
                    resp = await _run_with_timeout(self._chat_openai_compatible(messages, model, temperature, max_tokens))

            elapsed = time.perf_counter() - started
            extra = f" err={resp.content[:120]!r}" if not resp.success else ""
            print(f"[LLM] {self.name}/{model} ({ptype}) done in {elapsed:.2f}s (ok={resp.success}){extra}", flush=True)
            if getattr(tracer, "enabled", False) and inst.enabled and (elapsed * 1000.0) >= float(inst.slow_llm_warn_ms):
                try:
                    print(f"TRACE: slow llm {self.name}/{model} ({ptype}) took {elapsed * 1000.0:.0f}ms", flush=True)
                except Exception:
                    pass
            return resp

    async def _chat_openai_compatible(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        session = await self._get_session()
        base_url = self.config.get("base_url", "https://api.openai.com/v1")
        if base_url.endswith("/"):
            base_url = base_url[:-1]
            
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        formatted = [{"role": m.role, "content": m.content} for m in messages]
        known_ctx = self._model_context_limit(model)
        if known_ctx:
            guard_budget = max(1024, known_ctx - max(512, int(max_tokens or 0) + 512))
            formatted = self._trim_formatted_messages(formatted, guard_budget)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": formatted,
            "temperature": temperature,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens
        extra_body = self.config.get("extra_body")
        if isinstance(extra_body, dict) and extra_body:
            for key, value in extra_body.items():
                if key in payload and isinstance(payload[key], dict) and isinstance(value, dict):
                    merged = dict(payload[key])
                    merged.update(value)
                    payload[key] = merged
                else:
                    payload[key] = value

        # Handle special provider headers or adjustments here if needed
        # NVIDIA NIM is OpenAI compatible but sometimes strict on endpoints
        endpoint = f"{base_url}/chat/completions"
        print(f"[_chat_openai] Requesting {model} at {endpoint}...", flush=True)
        max_retries = max(0, int(self.config.get("max_retries", 2)))
        backoff = max(0.1, float(self.config.get("retry_backoff_sec", 1.0)))

        try:
            attempt = 0
            overflow_retries = 0
            while True:
                async with session.post(endpoint, headers=headers, json=payload) as resp:
                    print(f"[_chat_openai] Response status {resp.status} from {endpoint}", flush=True)
                    if resp.status in (429, 503) and attempt < max_retries:
                        retry_after = resp.headers.get("Retry-After")
                        wait_for = backoff * (2 ** attempt)
                        if retry_after:
                            try:
                                wait_for = max(wait_for, float(retry_after))
                            except Exception:
                                pass
                        await asyncio.sleep(wait_for)
                        attempt += 1
                        continue
                    if resp.status != 200:
                        error_text = await resp.text()
                        overflow = self._extract_context_overflow(error_text)
                        if overflow and overflow_retries < 2:
                            _provided, limit = overflow
                            self._set_model_context_limit(model, limit)
                            guard_budget = max(1024, limit - max(512, int(max_tokens or 0) + 512))
                            trimmed = self._trim_formatted_messages(payload.get("messages") or [], guard_budget)
                            if trimmed != payload.get("messages"):
                                payload["messages"] = trimmed
                                overflow_retries += 1
                                print(
                                    f"[_chat_openai] Context overflow detected. Trimmed prompt and retrying "
                                    f"(limit={limit}, retry={overflow_retries}).",
                                    flush=True,
                                )
                                continue
                        return ChatResponse(
                            content=f"API Error ({resp.status}): {error_text}", 
                            model=model, 
                            success=False
                        )
                    
                    data = await resp.json()
                    if isinstance(data, dict) and data.get("error"):
                        error_text = str(data.get("error"))
                        overflow = self._extract_context_overflow(error_text)
                        if overflow and overflow_retries < 2:
                            _provided, limit = overflow
                            self._set_model_context_limit(model, limit)
                            guard_budget = max(1024, limit - max(512, int(max_tokens or 0) + 512))
                            trimmed = self._trim_formatted_messages(payload.get("messages") or [], guard_budget)
                            if trimmed != payload.get("messages"):
                                payload["messages"] = trimmed
                                overflow_retries += 1
                                print(
                                    f"[_chat_openai] Context overflow returned in payload. Retrying "
                                    f"(limit={limit}, retry={overflow_retries}).",
                                    flush=True,
                                )
                                continue
                        return ChatResponse(content=f"API Error: {error_text}", model=model, success=False)
                    choices = data.get("choices", [])
                    if not choices:
                        return ChatResponse(content="Empty response from API", model=model, success=False)
                        
                    message = choices[0].get("message", {}) or {}
                    content = message.get("content")
                    if not content:
                        # Some OpenAI-compatible providers (e.g., NVIDIA NIM) return content in reasoning_content or text.
                        content = (
                            message.get("reasoning_content")
                            or choices[0].get("text")
                            or ""
                        )
                    return ChatResponse(
                        content=content,
                        model=data.get("model", model),
                        success=True,
                        finish_reason=choices[0].get("finish_reason"),
                        usage=data.get("usage"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ChatResponse(content=f"Connection Error: {exc}", model=model, success=False)

    async def _chat_ollama(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        if not OLLAMA_AVAILABLE:
            return ChatResponse(content="Ollama Python client (ollama) not installed", model=model, success=False)

        try:
            if not self._ollama_client:
                host = self.config.get("base_url", "http://localhost:11434")
                headers = {}
                if self.api_key:
                    headers["Authorization"] = f"Bearer {self.api_key}"
                
                client_timeout = int(float(self.config.get("timeout_sec", 30)))
                self._ollama_client = OllamaAsyncClient(host=host, headers=headers, timeout=client_timeout)
                
            formatted = [{"role": m.role, "content": m.content} for m in messages]
            options = {"temperature": temperature}
            if max_tokens:
                options["num_predict"] = max_tokens
            # NOTE: Ollama Cloud currently returns empty content when num_predict is set.
            # Avoid passing max_tokens for cloud to keep responses non-empty.
                
            print(f"[_chat_ollama] Requesting model {model} at {self._ollama_client._client.base_url}...", flush=True)
            response = await self._ollama_client.chat(
                model=model,
                messages=formatted,
                options=options,
            )
            print(f"[_chat_ollama] Response received.", flush=True)
            content = response.message.content if response.message else ""
            return ChatResponse(content=content, model=model, success=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ChatResponse(content=f"Ollama Error: {exc}", model=model, success=False)

    async def _chat_ollama_cloud(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        """
        Chat with Ollama Cloud REST API at {base_url}/api/chat.

        We deliberately use aiohttp here instead of the `ollama` Python client because we've
        observed cases where timeouts/cancellation don't interrupt the underlying request
        promptly, which can stall Dexter's interactive loop.
        """
        try:
            session = await self._get_session()
            base_url = (self.config.get("base_url") or "https://ollama.com").rstrip("/")
            endpoint = f"{base_url}/api/chat"

            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            formatted = [{"role": m.role, "content": m.content} for m in messages]
            known_ctx = self._model_context_limit(model)
            if known_ctx:
                guard_budget = max(1024, known_ctx - max(512, int(max_tokens or 0) + 512))
                formatted = self._trim_formatted_messages(formatted, guard_budget)
            payload: Dict[str, Any] = {
                "model": model,
                "messages": formatted,
                "stream": False,
                "options": {"temperature": temperature},
            }
            # NOTE: Ollama Cloud returns empty content when num_predict is set.
            # Do not pass max_tokens/num_predict for cloud.
            max_retries = max(0, int(self.config.get("max_retries", 2)))
            backoff = max(0.1, float(self.config.get("retry_backoff_sec", 1.0)))

            print(f"[_chat_ollama_cloud] Requesting {model} at {endpoint}...", flush=True)
            raw = ""
            overflow_retries = 0
            for attempt in range(max_retries + 1):
                async with session.post(endpoint, headers=headers, json=payload) as resp:
                    raw = await resp.text()
                    if resp.status in (429, 503) and attempt < max_retries:
                        retry_after = resp.headers.get("Retry-After")
                        wait_for = backoff * (2 ** attempt)
                        if retry_after:
                            try:
                                wait_for = max(wait_for, float(retry_after))
                            except Exception:
                                pass
                        print(
                            f"[_chat_ollama_cloud] Retry {attempt + 1}/{max_retries} after {wait_for:.2f}s due to {resp.status}",
                            flush=True,
                        )
                        await asyncio.sleep(wait_for)
                        continue
                    if resp.status != 200:
                        overflow = self._extract_context_overflow(raw)
                        if overflow and overflow_retries < 2:
                            _provided, limit = overflow
                            self._set_model_context_limit(model, limit)
                            guard_budget = max(1024, limit - max(512, int(max_tokens or 0) + 512))
                            trimmed = self._trim_formatted_messages(payload.get("messages") or [], guard_budget)
                            if trimmed != payload.get("messages"):
                                payload["messages"] = trimmed
                                overflow_retries += 1
                                print(
                                    f"[_chat_ollama_cloud] Context overflow detected. Trimmed prompt and retrying "
                                    f"(limit={limit}, retry={overflow_retries}).",
                                    flush=True,
                                )
                                continue
                        return ChatResponse(
                            content=f"Ollama Cloud Error ({resp.status}): {raw[:2000]}",
                            model=model,
                            success=False,
                        )
                    break

            print(f"[_chat_ollama_cloud] Response received.", flush=True)

            # Normal mode: JSON object. Some servers may still return NDJSON; handle both.
            try:
                data = json.loads(raw) if raw.strip() else {}
                if isinstance(data, dict):
                    err_text = data.get("error")
                    if err_text:
                        overflow = self._extract_context_overflow(str(err_text))
                        if overflow and overflow_retries < 2:
                            _provided, limit = overflow
                            self._set_model_context_limit(model, limit)
                            guard_budget = max(1024, limit - max(512, int(max_tokens or 0) + 512))
                            trimmed = self._trim_formatted_messages(payload.get("messages") or [], guard_budget)
                            if trimmed != payload.get("messages"):
                                payload["messages"] = trimmed
                                overflow_retries += 1
                                print(
                                    f"[_chat_ollama_cloud] Context overflow returned in payload. Retrying "
                                    f"(limit={limit}, retry={overflow_retries}).",
                                    flush=True,
                                )
                                async with session.post(endpoint, headers=headers, json=payload) as resp2:
                                    raw = await resp2.text()
                                data = json.loads(raw) if raw.strip() else {}
                            else:
                                return ChatResponse(
                                    content=f"Ollama Cloud Error: {str(err_text)[:2000]}",
                                    model=model,
                                    success=False,
                                )
                        else:
                            return ChatResponse(
                                content=f"Ollama Cloud Error: {str(err_text)[:2000]}",
                                model=model,
                                success=False,
                            )
                    msg = data.get("message") or {}
                    if isinstance(msg, dict) and (msg.get("content") is not None):
                        return ChatResponse(content=str(msg.get("content") or ""), model=model, success=True)
                    if data.get("response") is not None:
                        return ChatResponse(content=str(data.get("response") or ""), model=model, success=True)
                    return ChatResponse(content=str(data), model=model, success=True)
            except Exception:
                pass

            # NDJSON fallback: accumulate deltas.
            parts: List[str] = []
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                if isinstance(evt, dict):
                    msg = evt.get("message") or {}
                    if isinstance(msg, dict) and msg.get("content"):
                        parts.append(str(msg["content"]))
                    elif evt.get("response"):
                        parts.append(str(evt["response"]))
            return ChatResponse(content="".join(parts), model=model, success=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ChatResponse(content=f"Ollama Cloud Error: {exc}", model=model, success=False)

    async def _chat_gemini(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        session = await self._get_session()
        base_url = self.config.get("base_url", "https://generativelanguage.googleapis.com/v1beta")
        
        contents = []
        for msg in messages:
            if msg.role == "system":
                # Gemini often handles system prompts differently or as context
                # We prepend system guidance as user content for predictable handling across Gemini API versions
                # Here we just treat it as user part for safety or skip if strictly system-instruction oriented
                # A safer bet for general Gemini API is "user" and "model" roles solely.
                role = "user"
            else:
                role = "user" if msg.role == "user" else "model"
            
            contents.append({"role": role, "parts": [{"text": msg.content}]})

        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if max_tokens:
            payload["generationConfig"]["maxOutputTokens"] = max_tokens

        key_param = f"?key={self.api_key}" if self.api_key else ""
        endpoint = f"{base_url}/models/{model}:generateContent{key_param}"

        try:
            async with session.post(endpoint, json=payload) as resp:
                if resp.status != 200:
                    error = await resp.text()
                    return ChatResponse(content=f"Gemini API Error: {error}", model=model, success=False)
                
                data = await resp.json()
                # Parse robustly
                try:
                    candidates = data.get("candidates", [])
                    if not candidates:
                         return ChatResponse(content="No candidates returned", model=model, success=False)
                    
                    content = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    return ChatResponse(content=content, model=model, success=True)
                except (IndexError, AttributeError):
                    return ChatResponse(content=f"Unexpected Gemini response format: {data}", model=model, success=False)
                    
        except Exception as exc:
             return ChatResponse(content=f"Gemini Error: {exc}", model=model, success=False)

    async def _chat_vertex_rest(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        """Interact with Vertex AI / MaaS endpoints via raw REST."""
        session = await self._get_session()
        endpoint = self.config.get("base_url")
        if not endpoint:
            return ChatResponse(content="Missing base_url for Vertex provider", model=model, success=False)

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }

        # Format for typical Vertex Chat prediction (Publisher Model)
        # Structure often: { "instances": [ { "messages": [...] } ], "parameters": { ... } }
        # NOTE: Verify specific model format (Moonshot may differ). Using standard Vertex format here.
        
        vertex_messages = []
        for m in messages:
            vertex_messages.append({
                "role": m.role,  # often "user" or "assistant"
                "content": m.content
            })

        payload = {
            "instances": [
                { "messages": vertex_messages }
            ],
            "parameters": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens or 2048
            }
        }

        try:
            async with session.post(endpoint, headers=headers, json=payload) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    return ChatResponse(content=f"Vertex Error ({resp.status}): {err}", model=model, success=False)
                
                data = await resp.json()
                # Extract prediction
                try:
                    predictions = data.get("predictions", [])
                    if predictions:
                        # Depending on model, it might be text or structured
                        content = predictions[0].get("candidates", [{}])[0].get("content") or str(predictions[0])
                        return ChatResponse(content=str(content), model=model, success=True)
                    else:
                        return ChatResponse(content=f"No predictions: {data}", model=model, success=False)
                except Exception as parse_err:
                     return ChatResponse(content=f"Parse Error: {parse_err} | Data: {data}", model=model, success=False)

        except Exception as exc:
            return ChatResponse(content=f"Vertex Request Failed: {exc}", model=model, success=False)

    async def _chat_aws_bedrock(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float,
        max_tokens: Optional[int] = None,
    ) -> ChatResponse:
        if not AWS_AVAILABLE:
            return ChatResponse(content="Boto3 not installed", model=model, success=False)
        
        region = self.config.get("region", "us-east-1")
        
        # We invoke strictly in a thread to avoid blocking the async loop
        import asyncio
        return await asyncio.to_thread(self._invoke_bedrock_sync, messages, model, temperature, max_tokens, region)

    def _invoke_bedrock_sync(
        self, 
        messages: List[ChatMessage], 
        model: str, 
        temperature: float, 
        max_tokens: Optional[int],
        region: str
    ) -> ChatResponse:
        try:
            if not self._aws_bedrock_client:
                # Assuming environment variables for AWS_ACCESS_KEY_ID etc are set
                # or user has configured ~/.aws/credentials
                self._aws_bedrock_client = boto3.client("bedrock-runtime", region_name=region)

            # Claude 3 format (Messages API)
            bedrock_messages = []
            system_prompts = []
            
            for m in messages:
                if m.role == "system":
                    system_prompts.append({"text": m.content})
                else:
                    role = "user" if m.role == "user" else "assistant"
                    bedrock_messages.append({
                        "role": role,
                        "content": [{"text": m.content}]
                    })
            
            body = {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": max_tokens or 2000,
                "messages": bedrock_messages,
                "temperature": temperature,
            }
            if system_prompts:
                body["system"] = system_prompts

            response = self._aws_bedrock_client.invoke_model(
                modelId=model,
                body=json.dumps(body)
            )
            
            resp_body = json.loads(response.get("body").read())
            content_block = resp_body.get("content", [])
            text_content = "".join([item.get("text", "") for item in content_block if item.get("type") == "text"])
            
            return ChatResponse(
                content=text_content,
                model=model,
                success=True,
                usage=resp_body.get("usage")
            )

        except Exception as exc:
            return ChatResponse(content=f"Bedrock Error: {exc}", model=model, success=False)

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
