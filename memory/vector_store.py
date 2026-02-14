from __future__ import annotations

import math
from typing import Any, Dict, List


def cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def search_similar(
    *,
    query_vector: List[float],
    all_vectors: List[Dict[str, Any]],
    top_k: int = 8,
) -> List[Dict[str, Any]]:
    scored: List[Dict[str, Any]] = []
    for item in all_vectors:
        score = cosine(query_vector, item.get("vector") or [])
        scored.append({**item, "score": score})
    scored.sort(key=lambda i: float(i.get("score", 0.0)), reverse=True)
    return scored[:top_k]
