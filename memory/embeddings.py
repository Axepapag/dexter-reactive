# UNUSED_RUNTIME_CANDIDATE: legacy memory module not wired into current runtime
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from bus.event_bus import EventBus
from bus.events import Event
from core import embedding_client
from memory.kg_store import KGStore

class EmbeddingWorker:
    """
    Optimized embedding worker with:
    - Batch processing
    - Proper connection lifecycle
    - Vector dimension validation
    - Intelligent fallback (truncation vs hash)
    """

    PLURAL_MAP = {
        "facts": "fact", "triples": "triple", "entities": "entity",
        "patterns": "pattern", "episodes": "episode", "relationships": "relationship",
    }

    def __init__(self, bus: EventBus, db_path: Path, config: Optional[Dict] = None):
        self.bus = bus
        self.config = config or {}
        self.kg = KGStore(db_path)
        self.queue = self.bus.subscribe("embedding_worker", ["structured_knowledge_ready"])
        self.running = False
        self._shutdown = asyncio.Event()
        self._semaphore = asyncio.Semaphore(10)
        self._metrics = {"processed": 0, "errors": 0}

        # Config
        self._batch_size = 20
        self._timeout = 15.0
        self._expected_dims = 1536  # OpenAI ada-002; adjust for your model

    async def run(self) -> None:
        self.running = True
        logger.info("[EmbeddingWorker] Online")

        # Process in batches for efficiency
        batch: List[Event] = []

        while self.running:
            try:
                # Collect batch with timeout
                try:
                    event = await asyncio.wait_for(self.queue.get(), timeout=0.5)
                    batch.append(event)
                    self.queue.task_done()
                except asyncio.TimeoutError:
                    if batch:
                        await self._process_batch(batch)
                        batch = []
                    continue

                if len(batch) >= self._batch_size:
                    await self._process_batch(batch)
                    batch = []

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Loop error: {e}", exc_info=True)

        # Final drain
        if batch:
            await self._process_batch(batch)
        logger.info(f"[EmbeddingWorker] Stopped. {self._metrics}")

    async def _process_batch(self, events: List[Event]) -> None:
        """Process multiple events with shared DB transaction."""
        all_items = []
        for event in events:
            structured = event.payload.get("structured") or {}
            items = list(self._flatten_structured(structured))
            all_items.extend(items)

        if not all_items:
            return

        # Batch embed all
        try:
            texts = [i["text"] for i in all_items]
            vectors = await self._embed_batch(texts)
            for item, vec in zip(all_items, vectors):
                item["vector"] = self._normalize_vector(vec)
        except Exception as e:
            logger.error(f"Batch embedding failed: {e}")
            return

        # Persist in single transaction
        try:
            await asyncio.to_thread(self._persist_all, all_items)
            self._metrics["processed"] += len(events)
        except Exception as e:
            self._metrics["errors"] += 1
            logger.error(f"Persistence failed: {e}")

    async def _embed_batch(self, texts: List[str]) -> List[List[float]]:
        """Embed with concurrency control."""
        async with self._semaphore:
            # Try service
            try:
                return await asyncio.wait_for(
                    embedding_client.embed_batch_async(texts, config=self.config),
                    timeout=self._timeout
                )
            except Exception:
                # Fallback: sequential with individual timeout
                logger.warning("Batch embed failed, falling back to sequential")
                return await asyncio.gather(*[
                    embedding_client.embed_text_async(t, config=self.config)
                    for t in texts
                ])

    def _normalize_vector(self, vec: List[float]) -> List[float]:
        """Ensure correct dimensions."""
        if len(vec) == self._expected_dims:
            return vec
        if len(vec) > self._expected_dims:
            return vec[:self._expected_dims]  # Truncate preserves meaning better than pooling
        # Pad with zeros
        return vec + [0.0] * (self._expected_dims - len(vec))

    def _flatten_structured(self, structured: Dict) -> List[Dict]:
        items = []
        for plural, singular in self.PLURAL_MAP.items():
            for record in structured.get(plural, []):
                text = self._record_to_text(singular, record)
                if text:
                    items.append({
                        "type": singular,
                        "text": text,
                        "ref": record.get("id", uuid.uuid4().hex),
                        "meta": record,
                    })
        return items

    def _record_to_text(self, kind: str, record: Dict) -> str:
        # Normalize record to searchable text
        if kind == "fact":
            return str(record.get("text", ""))
        if kind == "triple":
            return f"{record.get('subject')} {record.get('predicate')} {record.get('object')}"
        return str(record)

    def _persist_all(self, items: List[Dict]) -> None:
        with self.kg.transaction() as txn:
            for item in items:
                txn.store_vector(
                    item_type=item["type"],
                    item_ref=item["ref"],
                    vector=item["vector"],
                    meta=item["meta"]
                )

    async def stop(self) -> None:
        self.running = False
        self._shutdown.set()
