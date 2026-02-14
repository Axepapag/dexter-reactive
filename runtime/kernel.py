from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List

from providers.manager import SlotManager

from core.Forge.Forgeee import ForgeWorker
from core.runtime.autonomy_tick_worker import AutonomyTickWorker
from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.event_log import EventLog
from core.runtime.config import get_storage_paths, load_runtime_config
from core.memory.context_injector_worker import ContextInjectorWorker
from core.runtime.dexter_worker import DexterWorker
from core.memory.embedding_worker import EmbeddingWorker
from core.memory.memory_worker import MemoryWorker
from core.runtime.runtime_trace_summary_worker import RuntimeTraceSummaryWorker
from core.runtime.trace_worker import TraceWorker
from core.subconsciouss import SubconsciousWorker
from utils.tts import TTS


class RuntimeKernel:
    def __init__(self, root: Path):
        self.root = self._resolve_repo_root(Path(root))
        self.runtime_cfg = load_runtime_config()
        self.storage = get_storage_paths()
        event_log_path = self._storage_path(self.storage.get("event_log", "events.jsonl"))
        self.event_log = EventLog(event_log_path)
        self.bus = EventBus(self.event_log)
        self.slots = SlotManager(self.root / "configs" / "slots.yaml")

        trace_path = self._storage_path(self.storage.get("trace_log", "trace_stream.jsonl"))
        channel_paths = {
            "memory": self._storage_path(self.storage.get("trace_log_memory", "trace_stream_memory.jsonl")),
            "subconscious": self._storage_path(self.storage.get("trace_log_subconscious", "trace_stream_subconscious.jsonl")),
            "forge": self._storage_path(self.storage.get("trace_log_forge", "trace_stream_forge.jsonl")),
        }
        kg_db_path = self._storage_path(self.storage.get("kg_db", "kg.db"))
        data_root = Path(str(self.storage.get("data_root", self.root / "data")))
        if not data_root.is_absolute():
            data_root = self.root / data_root
        data_root.mkdir(parents=True, exist_ok=True)
        tts_cfg = self.runtime_cfg.get("output_tts", {})
        if not isinstance(tts_cfg, dict):
            tts_cfg = {}

        self.subconscious_a = SubconsciousWorker("subconscious_a", self.bus, self.slots, self.root)
        self.subconscious_b = SubconsciousWorker("subconscious_b", self.bus, self.slots, self.root)
        self.forge_worker = ForgeWorker(self.bus, self.slots)
        self.context_injector_worker = ContextInjectorWorker(self.bus)
        self.autonomy_tick_worker = AutonomyTickWorker(self.bus, self.slots)
        self.memory_worker = MemoryWorker(self.bus, self.slots)
        self.embedding_worker = EmbeddingWorker(self.bus, self.slots, kg_db_path)
        self.dexter_worker = DexterWorker(
            self.bus,
            self.slots,
            forge_worker=self.forge_worker,
            subconscious_a=self.subconscious_a,
            subconscious_b=self.subconscious_b,
            memory_worker=self.memory_worker,
        )
        self.trace_worker = TraceWorker(self.bus, trace_path, channel_paths=channel_paths)
        self.trace_summary_worker = RuntimeTraceSummaryWorker(self.bus)
        self.tts_worker = TTS(self.bus, self.slots, tts_cfg, data_root) if bool(tts_cfg.get("enabled", False)) else None

        self._workers: List[Any] = [
            self.context_injector_worker,
            self.autonomy_tick_worker,
            self.dexter_worker,
            self.memory_worker,
            self.embedding_worker,
            self.subconscious_a,
            self.subconscious_b,
            self.forge_worker,
            self.trace_worker,
            self.trace_summary_worker,
        ]
        if self.tts_worker is not None:
            self._workers.append(self.tts_worker)
        self._tasks: List[asyncio.Task] = []
        self.started = False

    def _resolve_repo_root(self, root: Path) -> Path:
        if (root / "configs").exists():
            return root.resolve()
        probe = root.resolve()
        for _ in range(5):
            if (probe / "configs").exists():
                return probe
            if probe.parent == probe:
                break
            probe = probe.parent
        return root.resolve()

    def _storage_path(self, value: Any) -> Path:
        text = str(value or "").strip()
        if not text:
            text = "data"
        path = Path(text)
        if not path.is_absolute():
            data_root = Path(str(self.storage.get("data_root", self.root / "data")))
            if not data_root.is_absolute():
                data_root = self.root / data_root
            path = data_root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def start(self) -> None:
        if self.started:
            return
        await self.slots.start()
        self._tasks = [asyncio.create_task(w.run()) for w in self._workers]
        self.started = True

    async def stop(self) -> None:
        if not self.started:
            return
        for worker in self._workers:
            stopper = getattr(worker, "stop", None)
            if stopper is None:
                continue
            try:
                await stopper()
            except Exception:
                pass
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self.slots.stop()
        self.started = False
