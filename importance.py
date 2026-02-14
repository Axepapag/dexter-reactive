from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Dict


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_ident(name: str) -> str:
    text = str(name or "").strip()
    if not _IDENT_RE.match(text):
        raise ValueError(f"invalid_identifier:{text}")
    return text


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def upsert_importance(
    *,
    conn: sqlite3.Connection,
    table: str,
    key_col: str,
    key_val: Any,
    created_ts: float | None = None,
    source: str = "",
    pinned: bool = False,
    config: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    t = _validate_ident(table)
    k = _validate_ident(key_col)
    ts = float(created_ts or time.time())
    base = 0.95 if pinned else 0.58
    cur = conn.cursor()
    cur.execute(
        f"""
        UPDATE {t}
        SET importance = CASE
            WHEN importance IS NULL THEN ?
            WHEN importance < ? THEN ?
            ELSE importance
        END,
            access_count = COALESCE(access_count, 0),
            last_accessed = COALESCE(last_accessed, ?)
        WHERE {k} = ?
        """,
        (base, base, base, ts, key_val),
    )
    return {"success": True, "table": t, "key_col": k, "key_val": key_val}


def record_access(
    conn: sqlite3.Connection,
    table: str,
    key_col: str,
    key_val: Any,
    config: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    t = _validate_ident(table)
    k = _validate_ident(key_col)
    now = time.time()
    cur = conn.cursor()
    cur.execute(f"SELECT importance, access_count FROM {t} WHERE {k} = ?", (key_val,))
    row = cur.fetchone()
    if not row:
        return {"success": False, "error": "row_not_found", "table": t, "key_val": key_val}
    importance = float(row[0] or 0.5)
    access_count = int(row[1] or 0) + 1
    boosted = _clamp(importance + 0.01)
    cur.execute(
        f"UPDATE {t} SET importance = ?, access_count = ?, last_accessed = ? WHERE {k} = ?",
        (boosted, access_count, now, key_val),
    )
    return {"success": True, "importance": boosted, "access_count": access_count}


def recompute_table(
    conn: sqlite3.Connection,
    table: str,
    key_col: str = "id",
    config: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    t = _validate_ident(table)
    k = _validate_ident(key_col)
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT {k}, importance, access_count, pinned, last_accessed FROM {t}")
    except Exception as exc:
        return {"success": False, "error": str(exc), "table": t}
    rows = cur.fetchall()
    now = time.time()
    updated = 0
    for key_val, importance, access_count, pinned, last_accessed in rows:
        base = 0.95 if bool(pinned) else 0.45
        access = int(access_count or 0)
        recency_hours = max(0.0, (now - float(last_accessed or now)) / 3600.0)
        recency_bonus = 0.2 / (1.0 + (recency_hours / 72.0))
        access_bonus = min(0.25, float(access) * 0.02)
        blended = _clamp(max(float(importance or 0.0), base + access_bonus + recency_bonus))
        cur.execute(f"UPDATE {t} SET importance = ? WHERE {k} = ?", (blended, key_val))
        updated += 1
    return {"success": True, "table": t, "updated": updated}
