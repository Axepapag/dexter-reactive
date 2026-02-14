from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from core.memory.kg_store import KGStore
from core.memory.vector_store import search_similar
from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from core.runtime.config import get_runtime_section
from providers.manager import SlotManager


def _flatten_text(item_type: str, payload: Dict[str, Any]) -> str:
    if item_type == "fact":
        return str(payload.get("text", ""))
    if item_type == "triple":
        return " ".join(
            x for x in [str(payload.get("subject", "")), str(payload.get("predicate", "")), str(payload.get("object", ""))] if x
        )
    if item_type == "entity":
        return " ".join(
            x for x in [str(payload.get("name", "")), str(payload.get("type", "")), str(payload.get("description", ""))] if x
        )
    if item_type in {"pattern", "episode"}:
        return str(payload.get("text", ""))
    if item_type == "relationship":
        return " ".join(
            x for x in [str(payload.get("source", "")), str(payload.get("relation", "")), str(payload.get("target", ""))] if x
        )
    return str(payload)


def _normalize_vector(raw: List[float]) -> List[float]:
    if not raw:
        return []
    norm = sum(v * v for v in raw) ** 0.5 or 1.0
    return [float(v) / norm for v in raw]


def _coerce_vector(value: Any) -> List[float]:
    if not isinstance(value, list):
        return []
    out: List[float] = []
    for item in value:
        try:
            out.append(float(item))
        except Exception:
            return []
    return _normalize_vector(out)


class EmbeddingWorker:
    PLURAL_TO_TYPE = {
        "facts": "fact",
        "triples": "triple",
        "entities": "entity",
        "patterns": "pattern",
        "episodes": "episode",
        "relationships": "relationship",
    }

    def __init__(self, bus: EventBus, slots: SlotManager, db_path: Path):
        self.bus = bus
        self.slots = slots
        self.kg = KGStore(db_path)
        self.queue = self.bus.subscribe("embedding_worker", ["structured_knowledge_ready", "memory_processing_resumed"])
        self.running = False
        self._session: Optional[aiohttp.ClientSession] = None
        self._circuit_open = False
        self._last_error: str = ""

    async def run(self) -> None:
        self.running = True
        while self.running:
            event: Event = await self.queue.get()
            if event.event_type == "memory_processing_resumed":
                self._circuit_open = False
                self._last_error = ""
                continue
            if self._circuit_open:
                continue
            await self._process(event)

    async def _process(self, event: Event) -> None:
        p = event.payload or {}
        structured = p.get("structured") if isinstance(p.get("structured"), dict) else {}
        criteria = p.get("criteria") if isinstance(p.get("criteria"), dict) else {}
        if not structured:
            return

        try:
            self.kg.persist_structured(structured, source=event.source_worker)
            vectors = await self._build_vectors(structured)
            if not vectors:
                raise RuntimeError("embedding_empty_vector_batch")
            self.kg.persist_vectors(vectors, source=event.source_worker)

            query_text = str(criteria.get("query_text", "")).strip()
            if not query_text:
                return

            query_vector = await self._embed_text(query_text)
            if not query_vector:
                raise RuntimeError("embedding_query_vector_empty")

            retrieval_cfg = self._retrieval_cfg()
            all_vectors = self.kg.load_all_vectors()
            raw_hits = search_similar(
                query_vector=query_vector,
                all_vectors=all_vectors,
                top_k=max(int(retrieval_cfg["top_k"]), int(retrieval_cfg["max_candidates"])),
            )
            min_score = float(retrieval_cfg["min_score"])
            filtered_hits = [hit for hit in raw_hits if float(hit.get("score", 0.0) or 0.0) >= min_score]
            if not filtered_hits and bool(retrieval_cfg["fallback_keep_best"]) and raw_hits:
                filtered_hits = [raw_hits[0]]
            kept_hits = filtered_hits[: int(retrieval_cfg["top_k"])]
            hydrated = self.kg.hydrate_vector_hits(kept_hits)

            await self.bus.publish(
                Event(
                    event_type="memory_retrieval_ready",
                    source_worker="embedding_worker",
                    correlation_id=event.correlation_id or event.event_id,
                    causation_id=event.event_id,
                    payload={
                        "query_text": query_text,
                        "criteria": criteria,
                        "hits": hydrated,
                        "retrieval_meta": {
                            "top_k": int(retrieval_cfg["top_k"]),
                            "max_candidates": int(retrieval_cfg["max_candidates"]),
                            "min_score": min_score,
                            "raw_hits": len(raw_hits),
                            "kept_hits": len(kept_hits),
                            "total_vectors": len(all_vectors),
                        },
                        "ts": time.time(),
                    },
                )
            )
        except Exception as exc:
            await self._trip_circuit(error=str(exc), parent=event)

    def _retrieval_cfg(self) -> Dict[str, Any]:
        raw = get_runtime_section("memory_retrieval", {})
        cfg = raw if isinstance(raw, dict) else {}
        try:
            top_k = int(cfg.get("top_k", 10))
        except Exception:
            top_k = 10
        try:
            max_candidates = int(cfg.get("max_candidates", 30))
        except Exception:
            max_candidates = 30
        try:
            min_score = float(cfg.get("min_score", 0.22))
        except Exception:
            min_score = 0.22
        top_k = max(1, min(top_k, 100))
        max_candidates = max(top_k, min(max_candidates, 400))
        min_score = max(0.0, min(min_score, 1.0))
        return {
            "top_k": top_k,
            "max_candidates": max_candidates,
            "min_score": min_score,
            "fallback_keep_best": bool(cfg.get("fallback_keep_best", False)),
        }

    async def _trip_circuit(self, *, error: str, parent: Event) -> None:
        self._circuit_open = True
        self._last_error = str(error)
        payload = {
            "component": "embedding_worker",
            "error": self._last_error,
            "status": "paused",
            "ts": time.time(),
        }
        await self.bus.publish(
            Event(
                event_type="memory_hard_error",
                source_worker="embedding_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=payload,
            )
        )
        await self.bus.publish(
            Event(
                event_type="memory_processing_paused",
                source_worker="embedding_worker",
                correlation_id=parent.correlation_id or parent.event_id,
                causation_id=parent.event_id,
                payload=payload,
            )
        )

    async def _build_vectors(self, structured: Dict[str, Any]) -> List[Dict[str, Any]]:
        now = time.time()
        pending: List[Dict[str, Any]] = []
        for plural, item_type in self.PLURAL_TO_TYPE.items():
            rows = structured.get(plural)
            if not isinstance(rows, list):
                continue
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                payload = dict(raw)
                record_ref = str(payload.get("record_ref") or self.kg.make_record_ref(item_type=item_type, payload=payload))
                text = _flatten_text(item_type, payload)
                if not text.strip():
                    continue
                pending.append(
                    {
                        "item_type": item_type,
                        "item_ref": record_ref,
                        "text": text,
                        "importance": float(payload.get("importance", 0.7) or 0.7),
                        "confidence": payload.get("confidence"),
                        "ts": float(payload.get("ts", now) or now),
                    }
                )
        if not pending:
            return []

        vectors = await self._embed_texts([row["text"] for row in pending])
        if len(vectors) != len(pending):
            raise RuntimeError("embedding_vector_count_mismatch")

        out: List[Dict[str, Any]] = []
        for idx, row in enumerate(pending):
            vector = vectors[idx]
            if not vector:
                raise RuntimeError("embedding_vector_empty")
            out.append(
                {
                    "item_type": str(row.get("item_type", "")),
                    "item_ref": str(row.get("item_ref", "")),
                    "vector": vector,
                    "importance": float(row.get("importance", 0.7) or 0.7),
                    "confidence": row.get("confidence"),
                    "ts": float(row.get("ts", now) or now),
                }
            )
        return out

    def _resolve_embedding_connection(self) -> Dict[str, Any]:
        return self.slots.resolve_slot_connection("embedding")

    async def _ensure_session(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession()

    async def _request_json(
        self,
        *,
        endpoint: str,
        payload: Dict[str, Any],
        timeout_sec: float,
        headers: Dict[str, str],
    ) -> Optional[Dict[str, Any]]:
        await self._ensure_session()
        if self._session is None:
            return None
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with self._session.post(endpoint, headers=headers, json=payload, timeout=timeout) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"embed_http_{resp.status}:{text[:300]}")
            return json.loads(text)

    def _extract_ollama_vectors(self, data: Any) -> List[List[float]]:
        if not isinstance(data, dict):
            return []
        raw_many = data.get("embeddings")
        if isinstance(raw_many, list):
            if raw_many and isinstance(raw_many[0], (int, float)):
                vec = _coerce_vector(raw_many)
                return [vec] if vec else []
            out: List[List[float]] = []
            for row in raw_many:
                vec = _coerce_vector(row)
                if vec:
                    out.append(vec)
            return out

        one = _coerce_vector(data.get("embedding"))
        if one:
            return [one]

        raw_data = data.get("data")
        if isinstance(raw_data, list):
            out = []
            for row in raw_data:
                if not isinstance(row, dict):
                    continue
                vec = _coerce_vector(row.get("embedding"))
                if vec:
                    out.append(vec)
            return out
        return []

    async def _embed_ollama_single(
        self,
        *,
        base_url: str,
        model: str,
        text: str,
        timeout_sec: float,
        headers: Dict[str, str],
    ) -> List[float]:
        data = await self._request_json(
            endpoint=f"{base_url}/api/embeddings",
            payload={"model": model, "prompt": text},
            timeout_sec=timeout_sec,
            headers=headers,
        )
        vectors = self._extract_ollama_vectors(data)
        return vectors[0] if vectors else []

    async def _embed_ollama(self, texts: List[str], conn: Dict[str, Any]) -> List[List[float]]:
        base_url = str(conn.get("base_url", "")).rstrip("/")
        model = str(conn.get("model", "")).strip()
        if not base_url or not model:
            raise RuntimeError("embedding_config_missing_base_or_model")
        timeout_sec = max(3.0, float(conn.get("timeout_ms", 45000) or 45000) / 1000.0)
        headers = {"Content-Type": "application/json"}
        api_key = conn.get("api_key")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        batch = await self._request_json(
            endpoint=f"{base_url}/api/embed",
            payload={"model": model, "input": texts},
            timeout_sec=timeout_sec,
            headers=headers,
        )
        vectors = self._extract_ollama_vectors(batch)
        if len(vectors) == len(texts):
            return vectors

        tasks = [
            self._embed_ollama_single(
                base_url=base_url,
                model=model,
                text=text,
                timeout_sec=timeout_sec,
                headers=headers,
            )
            for text in texts
        ]
        return list(await asyncio.gather(*tasks))

    async def _embed_openai_compatible(self, texts: List[str], conn: Dict[str, Any]) -> List[List[float]]:
        base_url = str(conn.get("base_url", "")).rstrip("/")
        model = str(conn.get("model", "")).strip()
        if not base_url or not model:
            raise RuntimeError("embedding_config_missing_base_or_model")
        timeout_sec = max(3.0, float(conn.get("timeout_ms", 45000) or 45000) / 1000.0)
        headers = {"Content-Type": "application/json"}
        api_key = conn.get("api_key")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        data = await self._request_json(
            endpoint=f"{base_url}/embeddings",
            payload={"model": model, "input": texts},
            timeout_sec=timeout_sec,
            headers=headers,
        )
        if not isinstance(data, dict):
            return []
        raw_data = data.get("data")
        if not isinstance(raw_data, list):
            return []
        out: List[List[float]] = []
        for row in raw_data:
            if not isinstance(row, dict):
                continue
            vec = _coerce_vector(row.get("embedding"))
            if vec:
                out.append(vec)
        return out

    async def _embed_texts(self, texts: List[str]) -> List[List[float]]:
        normalized_texts = [str(t or "").strip() for t in texts]
        if not normalized_texts:
            return []
        conn = self._resolve_embedding_connection()
        provider = str(conn.get("provider", "")).strip().lower()
        if provider in {"ollama", "ollama_cloud"}:
            vectors = await self._embed_ollama(normalized_texts, conn)
        elif provider:
            vectors = await self._embed_openai_compatible(normalized_texts, conn)
        else:
            raise RuntimeError("embedding_provider_missing")

        out: List[List[float]] = []
        for idx, _ in enumerate(normalized_texts):
            vec = vectors[idx] if idx < len(vectors) else []
            out.append(vec)
        return out

    async def _embed_text(self, text: str) -> List[float]:
        vectors = await self._embed_texts([text])
        if vectors and vectors[0]:
            return vectors[0]
        return []

    async def _close_session(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def stop(self) -> None:
        self.running = False
        await self._close_session()
