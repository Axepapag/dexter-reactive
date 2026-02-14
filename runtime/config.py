from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Dict

import yaml


ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "configs"

_runtime_cache: Dict[str, Any] | None = None
_runtime_mtime: float = 0.0
_slots_cache: Dict[str, Any] | None = None
_slots_mtime: float = 0.0
_layers_cache: Dict[str, Any] | None = None
_layers_mtime: float = 0.0


RUNTIME_DEFAULTS: Dict[str, Any] = {
    "storage": {
        "data_root": str(ROOT / "data"),
        "event_log": "events.jsonl",
        "trace_log": "trace_stream.jsonl",
        "trace_log_memory": "trace_stream_memory.jsonl",
        "trace_log_subconscious": "trace_stream_subconscious.jsonl",
        "trace_log_forge": "trace_stream_forge.jsonl",
        "context_snapshot": "context_snapshot.json",
        "personal_log": str(ROOT / "data" / "dexter_personal_log.jsonl"),
        "kg_db": "kg.db",
    },
    "log_sanitizer": {
        "vector_policy": "omit",
        "vector_key_substrings": ["vector", "embedding"],
    },
    "subconscious_research": {
        "enabled": True,
        "max_turns": 4,
        "max_seconds": 28.0,
        "max_web_fetches": 3,
        "max_file_ops": 3,
        "max_file_list_entries": 60,
        "max_file_read_chars": 5000,
        "web_timeout_sec": 12.0,
        "web_max_bytes": 260000,
        "web_excerpt_chars": 2200,
        "allow_outside_workspace": True,
        "publish_when_noop": True,
        "planner_history_items": 8,
        "planner_evidence_items": 4,
        "planner_chars_limit": 18000,
        "max_payload_evidence_items": 6,
        "max_payload_action_items": 10,
    },
    "forge_web": {
        "timeout_sec": 12.0,
        "max_bytes": 260000,
        "summary_chars": 2200,
    },
    "forge_context": {
        "enabled": True,
        "include_parent_bundle": True,
        "include_snapshot_bundle": True,
        "include_skills_manifest": True,
        "include_skill_load_errors": True,
        "max_tool_activity_items": 0,
        "max_conversation_items": 0,
    },
    "memory_retrieval": {
        "top_k": 10,
        "max_candidates": 30,
        "min_score": 0.22,
        "fallback_keep_best": False,
        "stage_raw_structured_into_context": False,
    },
    "memory_importance": {
        "retrieval_score_weight": 0.55,
        "focus_overlap_weight": 0.25,
        "base_importance_weight": 0.10,
        "recency_weight": 0.10,
        "recency_half_life_days": 180.0,
        "low_similarity_floor": 0.08,
        "low_similarity_penalty": 0.35,
        "high_overlap_boost_threshold": 0.45,
        "high_overlap_boost": 0.08,
    },
    "autonomy_tick": {
        "enabled": True,
        "fire_immediately": False,
        "default_interval_sec": 60.0,
        "poll_interval_sec": 0.25,
        "targets": {
            "dexter": {
                "enabled": True,
                "interval_sec": 60.0,
                "slot": "dexter",
                "trigger": "autonomy_tick_dexter",
                "emit_full": True,
                "emit_diff": False,
            },
            "subconscious_a": {
                "enabled": True,
                "interval_sec": 60.0,
                "slot": "subconscious_a",
                "trigger": "autonomy_tick_subconscious_a",
                "emit_full": True,
                "emit_diff": False,
            },
            "subconscious_b": {
                "enabled": True,
                "interval_sec": 60.0,
                "slot": "subconscious_b",
                "trigger": "autonomy_tick_subconscious_b",
                "emit_full": True,
                "emit_diff": False,
            },
            "memory": {
                "enabled": True,
                "interval_sec": 60.0,
                "slot": "memory",
                "trigger": "autonomy_tick_memory",
                "emit_full": False,
                "emit_diff": True,
            },
        },
    },
}


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def load_runtime_config(force_reload: bool = False) -> Dict[str, Any]:
    global _runtime_cache, _runtime_mtime
    path = CONFIG_DIR / "runtime.yaml"
    current = _mtime(path)
    if not force_reload and _runtime_cache is not None and current <= _runtime_mtime:
        return deepcopy(_runtime_cache)
    raw = _load_yaml(path)
    merged = _deep_merge(RUNTIME_DEFAULTS, raw)
    _runtime_cache = merged
    _runtime_mtime = current
    return deepcopy(merged)


def load_slots_config(force_reload: bool = False) -> Dict[str, Any]:
    global _slots_cache, _slots_mtime
    path = CONFIG_DIR / "slots.yaml"
    current = _mtime(path)
    if not force_reload and _slots_cache is not None and current <= _slots_mtime:
        return deepcopy(_slots_cache)
    raw = _load_yaml(path)
    _slots_cache = raw
    _slots_mtime = current
    return deepcopy(raw)


def load_context_layers_config(force_reload: bool = False) -> Dict[str, Any]:
    global _layers_cache, _layers_mtime
    path = CONFIG_DIR / "context_layers.yaml"
    current = _mtime(path)
    if not force_reload and _layers_cache is not None and current <= _layers_mtime:
        return deepcopy(_layers_cache)
    raw = _load_yaml(path)
    _layers_cache = raw
    _layers_mtime = current
    return deepcopy(raw)


def get_runtime_section(name: str, default: Any = None) -> Any:
    cfg = load_runtime_config()
    return cfg.get(name, default)


def get_storage_paths() -> Dict[str, Any]:
    return dict(load_runtime_config().get("storage", {}) or {})
