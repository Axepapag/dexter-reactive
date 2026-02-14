from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Dict


_WORD_RE = re.compile(r"[a-z0-9_]+", flags=re.IGNORECASE)


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


def _to_text(value: Any, *, max_chars: int = 1200) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            text = str(value)
    compact = " ".join(text.split())
    return compact[:max_chars]


def _tokenize(text: str) -> set[str]:
    return set(w.lower() for w in _WORD_RE.findall(str(text or "")))


def _overlap_ratio(left_text: str, right_text: str) -> float:
    left = _tokenize(left_text)
    right = _tokenize(right_text)
    if not left or not right:
        return 0.0
    intersection = len(left.intersection(right))
    union = len(left.union(right))
    if union <= 0:
        return 0.0
    return float(intersection) / float(union)


def _recency_score(item_ts: float, *, now_ts: float, half_life_days: float) -> float:
    if item_ts <= 0:
        return 0.5
    age_days = max(0.0, (now_ts - item_ts) / 86400.0)
    hl = max(1.0, float(half_life_days))
    return math.exp(-age_days / hl)


def _scoring_config(config: Dict[str, Any] | None) -> Dict[str, float]:
    cfg = config if isinstance(config, dict) else {}
    return {
        "retrieval_score_weight": _as_float(cfg.get("retrieval_score_weight", 0.55), 0.55),
        "focus_overlap_weight": _as_float(cfg.get("focus_overlap_weight", 0.25), 0.25),
        "base_importance_weight": _as_float(cfg.get("base_importance_weight", 0.10), 0.10),
        "recency_weight": _as_float(cfg.get("recency_weight", 0.10), 0.10),
        "recency_half_life_days": _as_float(cfg.get("recency_half_life_days", 180.0), 180.0),
        "low_similarity_floor": _as_float(cfg.get("low_similarity_floor", 0.08), 0.08),
        "low_similarity_penalty": _as_float(cfg.get("low_similarity_penalty", 0.35), 0.35),
        "high_overlap_boost_threshold": _as_float(cfg.get("high_overlap_boost_threshold", 0.45), 0.45),
        "high_overlap_boost": _as_float(cfg.get("high_overlap_boost", 0.08), 0.08),
    }


def flatten_item_text(item_payload: Any) -> str:
    if isinstance(item_payload, dict):
        for key in ("text", "summary", "mission", "description", "reasoning"):
            value = _to_text(item_payload.get(key), max_chars=1200)
            if value:
                return value
        pieces = [
            _to_text(item_payload.get("subject"), max_chars=240),
            _to_text(item_payload.get("predicate"), max_chars=180),
            _to_text(item_payload.get("object"), max_chars=360),
            _to_text(item_payload.get("name"), max_chars=200),
            _to_text(item_payload.get("type"), max_chars=120),
            _to_text(item_payload.get("source"), max_chars=200),
            _to_text(item_payload.get("relation"), max_chars=160),
            _to_text(item_payload.get("target"), max_chars=200),
            _to_text(item_payload.get("evidence"), max_chars=400),
        ]
        text = " ".join([p for p in pieces if p]).strip()
        if text:
            return text[:1200]
    return _to_text(item_payload, max_chars=1200)


def build_focus_text(
    *,
    criteria: Dict[str, Any] | None = None,
    mission_text: str = "",
    conversation_text: str = "",
    problem_text: str = "",
) -> str:
    source = criteria if isinstance(criteria, dict) else {}
    parts = [
        _to_text(source.get("mission_text"), max_chars=1200),
        _to_text(source.get("conversation_text"), max_chars=2000),
        _to_text(source.get("structured_text"), max_chars=1600),
        _to_text(source.get("query_text"), max_chars=2200),
        _to_text(mission_text, max_chars=1200),
        _to_text(conversation_text, max_chars=2000),
        _to_text(problem_text, max_chars=1600),
    ]
    joined = " ".join([p for p in parts if p]).strip()
    return joined[:6000]


def compute_situational_importance(
    *,
    item_payload: Any,
    retrieval_score: float,
    base_importance: float,
    item_ts: float,
    focus_text: str,
    config: Dict[str, Any] | None = None,
    now: float | None = None,
) -> float:
    cfg = _scoring_config(config)
    now_ts = float(now) if now is not None else time.time()

    item_text = flatten_item_text(item_payload)
    overlap = _overlap_ratio(item_text, focus_text)
    similarity = _clamp01(_as_float(retrieval_score, 0.0))
    base = _clamp01(_as_float(base_importance, 0.6))
    recency = _clamp01(
        _recency_score(
            _as_float(item_ts, 0.0),
            now_ts=now_ts,
            half_life_days=cfg["recency_half_life_days"],
        )
    )

    score = (
        cfg["retrieval_score_weight"] * similarity
        + cfg["focus_overlap_weight"] * overlap
        + cfg["base_importance_weight"] * base
        + cfg["recency_weight"] * recency
    )

    if overlap >= cfg["high_overlap_boost_threshold"]:
        score += cfg["high_overlap_boost"]
    if similarity < cfg["low_similarity_floor"]:
        score *= max(0.0, min(1.0, cfg["low_similarity_penalty"]))

    return _clamp01(score)

