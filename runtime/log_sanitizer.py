from __future__ import annotations

from typing import Any, Dict, Iterable

from core.runtime.config import get_runtime_section


def _vector_substrings() -> list[str]:
    cfg = get_runtime_section("log_sanitizer", {}) or {}
    vals = cfg.get("vector_key_substrings", ["vector", "embedding"])
    if not isinstance(vals, list):
        return ["vector", "embedding"]
    out: list[str] = []
    for val in vals:
        text = str(val or "").strip().lower()
        if text:
            out.append(text)
    return out or ["vector", "embedding"]


def _vector_policy() -> str:
    cfg = get_runtime_section("log_sanitizer", {}) or {}
    return str(cfg.get("vector_policy", "omit")).strip().lower() or "omit"


def _is_vector_key(key: str, patterns: Iterable[str]) -> bool:
    k = str(key or "").strip().lower()
    if not k:
        return False
    for p in patterns:
        if p in k:
            return True
    return False


def sanitize_for_logs(value: Any) -> Any:
    patterns = _vector_substrings()
    policy = _vector_policy()
    if policy != "omit":
        return value

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            out: Dict[str, Any] = {}
            for k, v in node.items():
                if _is_vector_key(k, patterns):
                    out[k] = "<omitted>"
                    continue
                out[k] = _walk(v)
            return out
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, tuple):
            return tuple(_walk(v) for v in node)
        return node

    return _walk(value)

