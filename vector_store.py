from __future__ import annotations

import sqlite3
import time
from typing import Any, Dict


def store_embedding(
    *,
    conn: sqlite3.Connection,
    item_type: str,
    item_id: Any,
    text: str,
    config: Dict[str, Any] | None = None,
    source: str = "",
) -> Dict[str, Any]:
    """
    Lightweight compatibility shim for legacy Forge skills.
    Stores canonical text in `vector_index` without requiring an embedding model.
    """
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS vector_index (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_type TEXT NOT NULL,
            item_id TEXT NOT NULL,
            text TEXT,
            source TEXT,
            ts REAL
        )
        """
    )
    cur.execute(
        "INSERT INTO vector_index (item_type, item_id, text, source, ts) VALUES (?, ?, ?, ?, ?)",
        (str(item_type), str(item_id), str(text or ""), str(source or ""), float(time.time())),
    )
    return {"success": True, "item_type": str(item_type), "item_id": str(item_id)}
