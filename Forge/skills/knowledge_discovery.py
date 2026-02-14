#!/usr/bin/env python3
"""
Knowledge Discovery Skill
Build lightweight insights from local runtime logs with graceful fallbacks.
"""

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List


def _repo_root() -> Path:
    return Path(os.path.dirname(os.path.abspath(__file__))).parent.parent


def _tail_jsonl(path: Path, limit: int) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[-max(1, limit * 3):]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except Exception:
            continue
    return rows[-max(1, limit):]


def _extract_terms(text: str) -> List[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_\\-]{2,}", text or "")
    return [w.lower() for w in words]


def mine_memories(limit: int = 30) -> Dict[str, Any]:
    """
    Analyze recent local events and produce high-signal term/entity hints.
    Works even if external discovery engines are unavailable.
    """
    repo_root = _repo_root()
    events_path = repo_root / "data" / "events.jsonl"
    rows = _tail_jsonl(events_path, limit=max(5, int(limit)))
    if not rows:
        return {
            "success": False,
            "error": "no_events_found",
            "path": str(events_path),
        }

    event_types = Counter()
    sources = Counter()
    terms = Counter()
    recent_inputs: List[str] = []
    for row in rows:
        event_types[str(row.get("event_type", "unknown"))] += 1
        sources[str(row.get("source_worker", "unknown"))] += 1
        payload = row.get("payload")
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("text", "") or payload.get("message", "") or "")
        if text:
            recent_inputs.append(text[:280])
            for t in _extract_terms(text):
                if t in {"the", "and", "for", "with", "that", "this", "you", "are"}:
                    continue
                terms[t] += 1

    return {
        "success": True,
        "events_scanned": len(rows),
        "path": str(events_path),
        "top_event_types": event_types.most_common(12),
        "top_sources": sources.most_common(12),
        "top_terms": terms.most_common(30),
        "sample_texts": recent_inputs[-8:],
    }


def run_test() -> Dict[str, Any]:
    return mine_memories(limit=20)
