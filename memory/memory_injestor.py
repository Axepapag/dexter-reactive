# UNUSED_RUNTIME_CANDIDATE: legacy memory module not wired into current runtime
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from contextlib import asynccontextmanager

try:
    import aiosqlite
    HAS_AIOPG = True
except ImportError:
    HAS_AIOPG = False

from core.brain_schema import ensure_brain_schema
from core.memory_index import MemoryIndex
from core import embedding_client
from core.tool_agent_provider import AsyncAIProvider, ChatMessage
from core.utils import extract_json

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MemoryEvent:
    source: str
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict, hash=False)
    timestamp: float = field(default_factory=time.time)
    priority: int = 0

    def __post_init__(self):
        if not self.content or not self.content.strip():
            raise ValueError("MemoryEvent content cannot be empty")
        if not self.source:
            raise ValueError("MemoryEvent source cannot be empty")


class CircuitBreaker:
    """Thread-safe circuit breaker with half-open state."""

    def __init__(self, threshold: int = 5, reset_timeout: float = 60.0):
        self.threshold = threshold
        self.reset_timeout = reset_timeout
        self._failures = 0
        self._last_failure: Optional[float] = None
        self._state = "closed"  # closed, open, half-open
        self._lock = asyncio.Lock()

    async def call(self, fn, *args, **kwargs):
        async with self._lock:
            if self._state == "open":
                if self._last_failure and (time.time() - self._last_failure) > self.reset_timeout:
                    self._state = "half-open"
                    self._failures = 0
                    logger.info("Circuit breaker entering half-open state")
                else:
                    raise RuntimeError("Circuit breaker is open")

            if self._state == "half-open":
                logger.debug("Circuit breaker half-open: allowing probe request")

        try:
            result = await fn(*args, **kwargs)
            async with self._lock:
                if self._state == "half-open":
                    self._state = "closed"
                    self._failures = 0
                    logger.info("Circuit breaker closed after successful probe")
                elif self._failures > 0:
                    self._failures = max(0, self._failures - 1)  # Gradual recovery
            return result
        except Exception as e:
            async with self._lock:
                self._failures += 1
                self._last_failure = time.time()
                if self._failures >= self.threshold:
                    self._state = "open"
                    logger.error(f"Circuit breaker opened after {self._failures} failures")
            raise


class ConnectionPool:
    """Simple SQLite connection pool with timeout."""

    def __init__(self, db_path: str, max_size: int = 5):
        self.db_path = db_path
        self.max_size = max_size
        self._pool: asyncio.Queue[sqlite3.Connection] = asyncio.Queue(maxsize=max_size)
        self._in_use: Set[sqlite3.Connection] = set()
        self._lock = asyncio.Lock()

    async def initialize(self):
        for _ in range(self.max_size):
            conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            await self._pool.put(conn)

    @asynccontextmanager
    async def acquire(self):
        conn = await asyncio.wait_for(self._pool.get(), timeout=10.0)
        async with self._lock:
            self._in_use.add(conn)
        try:
            yield conn
        finally:
            async with self._lock:
                self._in_use.discard(conn)
            await self._pool.put(conn)

    async def close_all(self):
        while not self._pool.empty():
            try:
                conn = self._pool.get_nowait()
                conn.close()
            except Exception:
                pass


class MemoryIngestor:
    """
    Hardened memory ingestion with:
    - Connection pooling
    - Proper circuit breaker (half-open)
    - Batched embeddings
    - Transactional persistence
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        context_bundle: Optional[Any] = None,
    ):
        self.config = config or {}
        self.context_bundle = context_bundle
        self._cfg = self._merge_config()

        self._queue: asyncio.PriorityQueue[Tuple[int, MemoryEvent]] = asyncio.PriorityQueue(
            maxsize=self._cfg["max_queue_size"]
        )

        self._circuit = CircuitBreaker(
            threshold=self._cfg["circuit_threshold"],
            reset_timeout=self._cfg["circuit_reset_timeout"]
        )

        self._pool: Optional[ConnectionPool] = None
        self._index: Optional[MemoryIndex] = None

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._shutdown = asyncio.Event()

        # Metrics
        self._metrics = {
            "processed": 0,
            "errors": 0,
            "deduped": 0,
            "persisted": 0,
        }

    def _merge_config(self) -> Dict[str, Any]:
        defaults = {
            "max_structured": 40,
            "similar_limit": 6,
            "similar_scan": 500,
            "similar_min_score": 0.6,
            "min_fact_score": 0.55,
            "min_episode_score": 0.55,
            "min_generic_score": 0.45,
            "persist_structured": True,
            "embedding_batch_size": 10,
            "max_queue_size": 1000,
            "llm_timeout": 30.0,
            "db_timeout": 10.0,
            "circuit_threshold": 5,
            "circuit_reset_timeout": 60.0,
            "connection_pool_size": 3,
        }
        user = self.config.get("memory_pipeline", {})
        defaults.update(user)
        return defaults

    async def start(self) -> None:
        if self._running:
            return

        db_path = self._resolve_db_path()
        ensure_brain_schema(db_path)

        self._pool = ConnectionPool(db_path, self._cfg["connection_pool_size"])
        await self._pool.initialize()

        index_path = Path(db_path).parent / "memory_index.jsonl"
        self._index = MemoryIndex(str(index_path))

        self._running = True
        self._task = asyncio.create_task(self._worker())
        logger.info(f"[Ingestor] Online (queue={self._cfg['max_queue_size']},
pool={self._cfg['connection_pool_size']})")

    async def stop(self, timeout: float = 30.0, drain: bool = True) -> None:
        if not self._running:
            return

        logger.info("[Ingestor] Stopping...")
        self._running = False
        self._shutdown.set()

        if drain:
            deadline = time.monotonic() + timeout
            while not self._queue.empty() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)

        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        if self._pool:
            await self._pool.close_all()

        logger.info(f"[Ingestor] Stopped. Metrics: {self._metrics}")

    def enqueue(self, source: str, content: str, metadata: Optional[Dict] = None, priority: int = 0) -> bool:
        try:
            evt = MemoryEvent(source=source, content=str(content), metadata=metadata or {}, priority=priority)
            self._queue.put_nowait((-priority, evt))  # Negative for desc order
            return True
        except asyncio.QueueFull:
            logger.warning(f"Queue full, dropped event from {source}")
            return False

    async def _worker(self) -> None:
        while self._running:
            try:
                # Wait for item or shutdown
                get_task = asyncio.create_task(self._queue.get())
                shutdown_task = asyncio.create_task(self._shutdown.wait())

                done, pending = await asyncio.wait(
                    [get_task, shutdown_task],
                    return_when=asyncio.FIRST_COMPLETED
                )

                for task in pending:
                    task.cancel()

                if shutdown_task in done:
                    break

                _, evt = get_task.result()
                self._queue.task_done()

                try:
                    await self._process(evt)
                    self._metrics["processed"] += 1
                except Exception as e:
                    self._metrics["errors"] += 1
                    logger.error(f"Processing error: {e}", exc_info=True)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker loop error: {e}", exc_info=True)
                await asyncio.sleep(1)

    async def _process(self, evt: MemoryEvent) -> None:
        # Extract via LLM with circuit breaker
        try:
            payload = await self._extract_structured(evt)
        except RuntimeError as e:
            logger.warning(f"Skipping due to circuit breaker: {e}")
            return

        if not payload:
            return

        # Stage raw extraction
        if self.context_bundle:
            asyncio.create_task(self._stage_async({
                "type": "memory_extraction",
                "source": evt.source,
                "ts": evt.timestamp,
                "payload": payload,
            }))

        # Extract items
        items = self._extract_items(evt, payload)
        if not items:
            return

        # Batch embed
        try:
            items = await self._embed_batch(items)
        except Exception as e:
            logger.error(f"Embedding failed: {e}")
            return

        # Curate (dedupe)
        curated = self._curate_items(items)
        if not curated:
            return

        # Persist
        if self._cfg["persist_structured"]:
            await self._persist_batch(curated)
            self._metrics["persisted"] += len(curated)

        # Stage curated
        if self.context_bundle:
            for item in curated:
                asyncio.create_task(self._stage_async(item))

    async def _extract_structured(self, evt: MemoryEvent) -> Optional[Dict]:
        provider, model = self._get_llm_config()

        messages = [
            ChatMessage(role="system", content=self._build_prompt()),
            ChatMessage(role="user", content=self._format_event(evt)),
        ]

        try:
            response = await self._circuit.call(
                asyncio.wait_for,
                provider.chat(messages, model, temperature=0.2, max_tokens=2000),
                timeout=self._cfg["llm_timeout"]
            )

            if not response or not response.success:
                return None

            payload = extract_json(response.content)
            return payload
        except Exception as e:
            logger.error(f"Extraction failed: {e}")
            raise
        finally:
            try:
                await provider.close()
            except Exception:
                pass

    async def _embed_batch(self, items: List[Dict]) -> List[Dict]:
        """Batch embed items for efficiency."""
        if not items:
            return items

        batch_size = self._cfg["embedding_batch_size"]
        texts = [i.get("text", "") for i in items]

        try:
            # Assume embedding_client supports batching; if not, gather with semaphore
            vectors = await embedding_client.embed_batch_async(texts, config=self.config)
            for item, vec in zip(items, vectors):
                item["_vector"] = vec
            return items
        except AttributeError:
            # Fallback to sequential with concurrency limit
            sem = asyncio.Semaphore(5)

            async def embed_one(item: Dict) -> Dict:
                async with sem:
                    text = item.get("text", "")
                    vec = await embedding_client.embed_text_async(text, config=self.config)
                    item["_vector"] = vec
                    return item

            return await asyncio.gather(*[embed_one(i) for i in items])

    def _curate_items(self, items: List[Dict]) -> List[Dict]:
        """Deduplicate and filter by thresholds."""
        seen: Dict[str, Dict] = {}

        for item in items:
            text = str(item.get("text", "")).strip()
            if not text:
                continue

            kind = item.get("type", "memory")
            score = float(item.get("score", 0))

            # Thresholds
            if kind == "fact" and score < self._cfg["min_fact_score"]:
                continue
            if kind == "episode" and score < self._cfg["min_episode_score"]:
                continue
            if score < self._cfg["min_generic_score"]:
                continue

            # Deduplicate by normalized text
            norm = text.lower().strip()
            if norm in seen:
                self._metrics["deduped"] += 1
                if score > float(seen[norm].get("score", 0)):
                    seen[norm] = item
            else:
                seen[norm] = item

        ranked = sorted(seen.values(), key=lambda x: x.get("score", 0), reverse=True)
        return ranked[:self._cfg["max_structured"]]

    async def _persist_batch(self, items: List[Dict]) -> None:
        """Transactional batch persistence."""
        if not self._pool:
            return

        async with self._pool.acquire() as conn:
            try:
                for item in items:
                    await self._persist_item(conn, item)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    async def _persist_item(self, conn: sqlite3.Connection, item: Dict) -> None:
        # Implementation depends on your schema; use parameterized queries
        kind = item.get("type")
        cur = conn.cursor()
        # ... insert logic with proper parameterization
        # Example:
        cur.execute(
            "INSERT INTO memories (id, type, text, source, ts, meta) VALUES (?, ?, ?, ?, ?, ?)",
            (item["id"], kind, item["text"], item["source"], item["ts"], json.dumps(item.get("meta", {})))
        )

    def _build_prompt(self) -> str:
        return """You are a memory extraction engine. Output ONLY valid JSON.
Schema: {"facts": [...], "triples": [...], "entities": [...], "patterns": [...], "episodes": [...]}
Rules: Be concise. Confidence 0.0-1.0. No markdown."""

    def _format_event(self, evt: MemoryEvent) -> str:
        return f"Source: {evt.source}\nContent: {evt.content}\nMetadata: {json.dumps(evt.metadata)}"

    def _extract_items(self, evt: MemoryEvent, payload: Dict) -> List[Dict]:
        items = []
        # ... implementation from original but with validation
        return items

    async def _stage_async(self, data: Dict):
        try:
            if hasattr(self.context_bundle, 'stage_structured_knowledge'):
                self.context_bundle.stage_structured_knowledge(data)
        except Exception:
            pass

    def _resolve_db_path(self) -> str:
        # Implementation from original
        return "brain.db"
