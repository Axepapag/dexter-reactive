from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: Iterable[tuple[str, str]]) -> None:
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    existing = {str(row[1]) for row in cur.fetchall()}
    for name, ddl in columns:
        if name in existing:
            continue
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def ensure_brain_schema(db_path: str) -> None:
    path = Path(str(db_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                session TEXT,
                ts REAL,
                source TEXT,
                context TEXT,
                pinned INTEGER DEFAULT 0,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                last_accessed REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS triples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session TEXT,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                ts REAL,
                confidence REAL DEFAULT 1.0,
                source TEXT,
                context TEXT,
                pinned INTEGER DEFAULT 0,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                last_accessed REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entities (
                name TEXT PRIMARY KEY,
                value TEXT,
                ts REAL,
                source TEXT,
                context TEXT,
                pinned INTEGER DEFAULT 0,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                last_accessed REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern TEXT,
                session TEXT,
                ts REAL,
                source TEXT,
                context TEXT,
                pinned INTEGER DEFAULT 0,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                last_accessed REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS fragments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT,
                session TEXT,
                ts REAL,
                source TEXT,
                context TEXT,
                pinned INTEGER DEFAULT 0,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                last_accessed REAL
            )
            """
        )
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

        common_cols = [
            ("pinned", "INTEGER DEFAULT 0"),
            ("importance", "REAL DEFAULT 0.5"),
            ("access_count", "INTEGER DEFAULT 0"),
            ("last_accessed", "REAL"),
            ("source", "TEXT"),
            ("context", "TEXT"),
            ("ts", "REAL"),
        ]
        for table in ("facts", "triples", "entities", "patterns", "fragments"):
            _ensure_columns(conn, table, common_cols)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_facts_session_ts ON facts(session, ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_triples_session_ts ON triples(session, ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_patterns_session_ts ON patterns(session, ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fragments_session_ts ON fragments(session, ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_vec_item ON vector_index(item_type, item_id)")
        conn.commit()
    finally:
        conn.close()
