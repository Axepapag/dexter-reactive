# UNUSED_RUNTIME_CANDIDATE: legacy memory module not wired into current runtime
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import fcntl  # Unix; use msvcrt for Windows or filelock library for cross-platform
import os
import hashlib

try:
    import tiktoken
    _enc = tiktoken.get_encoding("cl100k_base")
    def estimate_tokens(obj: Any) -> int:
        text = json.dumps(obj, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj
        return len(_enc.encode(text))
except ImportError:
    # Fallback with warning logged once
    def estimate_tokens(obj: Any) -> int:
        text = json.dumps(obj, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj
        return max(1, len(text) // 4)  # Conservative approximation


@dataclass(frozen=True)
class LayerConfig:
    name: str
    token_cap: int
    priority: int  # Higher = more important (included first)


@dataclass
class BundleItem:
    id: str
    event_id: str
    source: str
    content: Any
    importance: float
    tokens: int
    ts: float
    metadata: Dict[str, Any] = field(default_factory=dict)
    version: int = 0  # Bundle version when inserted

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "source": self.source,
            "content": self.content,
            "importance": self.importance,
            "tokens": self.tokens,
            "ts": self.ts,
            "metadata": self.metadata,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> BundleItem:
        return cls(
            id=d["id"],
            event_id=d["event_id"],
            source=d["source"],
            content=d["content"],
            importance=d["importance"],
            tokens=d["tokens"],
            ts=d["ts"],
            metadata=d.get("metadata", {}),
            version=d.get("version", 0),
        )


class ContextBundle:
    """
    Thread-safe, process-safe context bundle with atomic persistence.
    Uses advisory file locking (fcntl) for cross-process safety.
    """

    def __init__(self, layer_configs: List[LayerConfig], persist_path: Path):
        self.layer_configs = {c.name: c for c in layer_configs}
        self.persist_path = Path(persist_path)
        self.persist_path.parent.mkdir(parents=True, exist_ok=True)

        # Atomic reset signaling
        self.reset_path = self.persist_path.with_suffix(".reset")
        self._last_reset_sig = self._read_reset_sig()

        # In-memory state (protected by file lock on disk)
        self._layers: Dict[str, List[BundleItem]] = {c.name: [] for c in layer_configs}
        self._version = 0
        self._seen_events: Set[str] = set()

        self._load_into_self()

    def _acquire_lock(self, timeout_sec: float = 10.0) -> Optional[int]:
        """Acquire advisory lock with timeout. Returns fd or None."""
        lock_file = self.persist_path.with_suffix(".lock")
        start = time.monotonic()
        while True:
            try:
                fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except (OSError, IOError):
                if time.monotonic() - start > timeout_sec:
                    return None
                time.sleep(0.05)

    def _release_lock(self, fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        except Exception:
            pass

    def _with_lock(self, fn: Callable[..., Any], *args, **kwargs) -> Any:
        """Execute function under lock with auto-merge from disk."""
        fd = self._acquire_lock()
        if fd is None:
            raise RuntimeError("Could not acquire bundle lock")
        try:
            self._apply_external_reset_if_needed()
            self._merge_latest_from_disk()
            result = fn(*args, **kwargs)
            self._save_locked()
            return result
        finally:
            self._release_lock(fd)

    def apply_item(
        self,
        *,
        event_id: str,
        layer: str,
        source: str,
        content: Any,
        importance: float,
        metadata: Optional[Dict[str, Any]] = None,
        ts: Optional[float] = None,
    ) -> bool:
        if layer not in self._layers:
            raise ValueError(f"Unknown layer: {layer}")

        def _add():
            if event_id in self._seen_events:
                return False

            self._version += 1
            item = BundleItem(
                id=uuid.uuid4().hex,
                event_id=event_id,
                source=source,
                content=content,
                importance=float(importance),
                tokens=estimate_tokens(content),
                ts=float(ts if ts is not None else time.time()),
                metadata=metadata or {},
                version=self._version,
            )
            self._layers[layer].append(item)
            self._seen_events.add(event_id)
            self._evict_layer(layer)
            return True

        return self._with_lock(_add)

    def _evict_layer(self, layer: str) -> None:
        cfg = self.layer_configs[layer]
        items = self._layers[layer]
        total = sum(i.tokens for i in items)
        if total <= cfg.token_cap:
            return

        # Sort by importance desc, then recency desc (keep newest, highest importance)
        items.sort(key=lambda i: (i.importance, i.ts), reverse=True)

        # Evict from end (lowest importance/oldest)
        cumulative = 0
        keep_idx = 0
        for idx, item in enumerate(items):
            cumulative += item.tokens
            if cumulative > cfg.token_cap:
                keep_idx = idx
                break

        removed = items[keep_idx+1:]
        items[:] = items[:keep_idx+1]

        # Update seen events
        for r in removed:
            self._seen_events.discard(r.event_id)

    def build_injection(self, max_tokens: int) -> Dict[str, Any]:
        with self._with_lock(lambda: None):  # Just sync state
            pass

        by_priority = sorted(self.layer_configs.values(), key=lambda c: c.priority, reverse=True)
        out: Dict[str, List[Dict]] = {}
        used = 0

        for cfg in by_priority:
            if used >= max_tokens:
                break
            layer_items = sorted(
                self._layers[cfg.name],
                key=lambda i: (i.importance, i.ts),
                reverse=True
            )
            kept = []
            for item in layer_items:
                if used + item.tokens > max_tokens:
                    continue
                kept.append(item.to_dict())
                used += item.tokens
            if kept:
                out[cfg.name] = kept

        return {
            "version": self._version,
            "layers": out,
            "used_tokens": used,
            "max_tokens": max_tokens,
        }

    def build_diff(self, previous_version: int, max_tokens: int) -> Dict[str, Any]:
        with self._with_lock(lambda: None):
            pass

        if previous_version >= self._version:
            return {"version": self._version, "layers": {}, "used_tokens": 0, "max_tokens": max_tokens}

        by_priority = sorted(self.layer_configs.values(), key=lambda c: c.priority, reverse=True)
        out: Dict[str, List[Dict]] = {}
        used = 0

        for cfg in by_priority:
            if used >= max_tokens:
                break
            # Items added after previous_version
            candidates = [i for i in self._layers[cfg.name] if i.version > previous_version]
            candidates.sort(key=lambda i: (i.importance, i.ts), reverse=True)

            kept = []
            for item in candidates:
                if used + item.tokens > max_tokens:
                    continue
                kept.append(item.to_dict())
                used += item.tokens
            if kept:
                out[cfg.name] = kept

        return {
            "version": self._version,
            "layers": out,
            "used_tokens": used,
            "max_tokens": max_tokens,
        }

    def purge_items(self, predicate: Callable[[str, BundleItem], bool]) -> int:
        def _purge():
            removed = 0
            for name, items in self._layers.items():
                new_items = []
                for item in items:
                    if predicate(name, item):
                        self._seen_events.discard(item.event_id)
                        removed += 1
                    else:
                        new_items.append(item)
                self._layers[name] = new_items
            if removed:
                self._version += 1
            return removed
        return self._with_lock(_purge)

    def _save_locked(self) -> None:
        data = {
            "version": self._version,
            "layers": {
                name: [i.to_dict() for i in items]
                for name, items in self._layers.items()
            },
            "reset_sig": self._last_reset_sig,
        }
        tmp = self.persist_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(self.persist_path)

    def _load_into_self(self) -> None:
        loaded = self._load_from_disk()
        self._replace_state_from_loaded(loaded)

    def _load_from_disk(self) -> Dict[str, Any]:
        if not self.persist_path.exists():
            return {"version": 0, "layers": {}}
        try:
            with open(self.persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"version": 0, "layers": {}}

    def _replace_state_from_loaded(self, loaded: Dict[str, Any]) -> None:
        self._version = int(loaded.get("version", 0))
        saved = loaded.get("layers", {})
        self._layers = {name: [] for name in self.layer_configs}

        if isinstance(saved, dict):
            for name in self._layers:
                v = saved.get(name)
                if isinstance(v, list):
                    self._layers[name] = [BundleItem.from_dict(i) for i in v if isinstance(i, dict)]

        self._seen_events = set()
        for items in self._layers.values():
            for item in items:
                if item.event_id:
                    self._seen_events.add(item.event_id)

    def _merge_latest_from_disk(self) -> None:
        loaded = self._load_from_disk()
        loaded_ver = int(loaded.get("version", 0))
        if loaded_ver <= self._version:
            return

        saved = loaded.get("layers", {})
        if not isinstance(saved, dict):
            return

        for name in self._layers:
            incoming = saved.get(name)
            if not isinstance(incoming, list):
                continue
            current_ids = {i.event_id for i in self._layers[name]}
            for item_dict in incoming:
                if not isinstance(item_dict, dict):
                    continue
                evt_id = item_dict.get("event_id")
                if evt_id and evt_id not in current_ids:
                    self._layers[name].append(BundleItem.from_dict(item_dict))
                    self._seen_events.add(evt_id)
            self._evict_layer(name)
        self._version = max(self._version, loaded_ver)

    def _read_reset_sig(self) -> float:
        try:
            return self.reset_path.stat().st_mtime
        except OSError:
            return 0.0

    def _apply_external_reset_if_needed(self) -> None:
        current = self._read_reset_sig()
        if current <= self._last_reset_sig:
            return
        self._last_reset_sig = current
        self._version = 0
        self._layers = {name: [] for name in self.layer_configs}
        self._seen_events = set()
