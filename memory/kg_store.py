from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


class KGStore:
    DEFAULT_IMPORTANCE: Dict[str, float] = {
        "fact": 0.7,
        "triple": 0.7,
        "entity": 0.65,
        "pattern": 0.6,
        "episode": 0.65,
        "relationship": 0.65,
    }

    TYPE_TO_PLURAL: Dict[str, str] = {
        "fact": "facts",
        "triple": "triples",
        "entity": "entities",
        "pattern": "patterns",
        "episode": "episodes",
        "relationship": "relationships",
    }

    PLURAL_TO_TYPE: Dict[str, str] = {v: k for k, v in TYPE_TO_PLURAL.items()}

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                text TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS triples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                subject TEXT,
                predicate TEXT,
                object TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                name TEXT,
                type TEXT,
                description TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                text TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                text TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS relationships (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_ref TEXT,
                source_node TEXT,
                target_node TEXT,
                relation TEXT,
                evidence TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                record_ref TEXT PRIMARY KEY,
                item_type TEXT,
                payload_json TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS vectors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT,
                item_ref TEXT,
                vector_json TEXT,
                importance REAL,
                confidence REAL,
                source TEXT,
                ts REAL,
                updated_ts REAL
            )
            """
        )
        self._ensure_column(cur, "facts", "record_ref", "TEXT")
        self._ensure_column(cur, "facts", "confidence", "REAL")
        self._ensure_column(cur, "facts", "updated_ts", "REAL")
        self._ensure_column(cur, "triples", "record_ref", "TEXT")
        self._ensure_column(cur, "triples", "confidence", "REAL")
        self._ensure_column(cur, "triples", "updated_ts", "REAL")
        self._ensure_column(cur, "vectors", "confidence", "REAL")
        self._ensure_column(cur, "vectors", "updated_ts", "REAL")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_facts_record_ref ON facts(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_triples_record_ref ON triples(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_entities_record_ref ON entities(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_patterns_record_ref ON patterns(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_episodes_record_ref ON episodes(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_relationships_record_ref ON relationships(record_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_vectors_item_ref ON vectors(item_type, item_ref)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_vectors_ts ON vectors(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_records_type_ts ON records(item_type, ts)")
        conn.commit()
        conn.close()

    def _ensure_column(self, cur: sqlite3.Cursor, table: str, name: str, definition: str) -> None:
        cur.execute(f"PRAGMA table_info({table})")
        existing = {str(row[1]) for row in cur.fetchall()}
        if name not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def make_record_ref(self, item_type: str, payload: Dict[str, Any]) -> str:
        canonical = self._canonical_payload(item_type=item_type, payload=payload)
        digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()
        return f"{item_type}:{digest[:24]}"

    def _canonical_payload(self, *, item_type: str, payload: Dict[str, Any]) -> str:
        if item_type == "fact":
            text = self._to_text(payload.get("text"), max_len=1200)
            return text.casefold()
        if item_type == "triple":
            s = self._to_text(payload.get("subject"), max_len=200)
            p = self._to_text(payload.get("predicate"), max_len=200)
            o = self._to_text(payload.get("object"), max_len=400)
            return f"{s}|{p}|{o}".casefold()
        if item_type == "entity":
            name = self._to_text(payload.get("name"), max_len=220)
            kind = self._to_text(payload.get("type"), max_len=140)
            desc = self._to_text(payload.get("description"), max_len=500)
            return f"{name}|{kind}|{desc}".casefold()
        if item_type in {"pattern", "episode"}:
            text = self._to_text(payload.get("text"), max_len=1400)
            return text.casefold()
        if item_type == "relationship":
            source_node = self._to_text(payload.get("source"), max_len=220)
            relation = self._to_text(payload.get("relation"), max_len=220)
            target_node = self._to_text(payload.get("target"), max_len=220)
            evidence = self._to_text(payload.get("evidence"), max_len=400)
            return f"{source_node}|{relation}|{target_node}|{evidence}".casefold()
        try:
            return json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
        except Exception:
            return str(payload)

    def persist_structured(self, items: Dict[str, List[Dict[str, Any]]], source: str) -> Dict[str, int]:
        now = time.time()
        conn = self._connect()
        cur = conn.cursor()
        counts: Dict[str, int] = {
            "facts": 0,
            "triples": 0,
            "entities": 0,
            "patterns": 0,
            "episodes": 0,
            "relationships": 0,
        }

        for plural, item_type in self.PLURAL_TO_TYPE.items():
            raw_items = items.get(plural) or []
            if not isinstance(raw_items, list):
                continue
            for raw_item in raw_items:
                normalized = self._normalize_item(item_type=item_type, raw_item=raw_item, now=now)
                if normalized is None:
                    continue
                self._upsert_type_row(cur=cur, item_type=item_type, row=normalized, source=source, now=now)
                self._upsert_record_row(cur=cur, item_type=item_type, row=normalized, source=source, now=now)
                counts[plural] = counts.get(plural, 0) + 1

        conn.commit()
        conn.close()
        return counts

    def _normalize_item(self, *, item_type: str, raw_item: Any, now: float) -> Optional[Dict[str, Any]]:
        row: Dict[str, Any]
        if isinstance(raw_item, dict):
            row = dict(raw_item)
        elif raw_item is None:
            return None
        else:
            row = {"text": self._to_text(raw_item, max_len=1200)}

        if item_type == "fact":
            text = self._to_text(row.get("text"), max_len=1200)
            if not text:
                return None
            row["text"] = text
        elif item_type == "triple":
            row["subject"] = self._to_text(row.get("subject"), max_len=200)
            row["predicate"] = self._to_text(row.get("predicate"), max_len=200)
            row["object"] = self._to_text(row.get("object"), max_len=400)
            if not (row["subject"] or row["predicate"] or row["object"]):
                return None
        elif item_type == "entity":
            name = self._to_text(row.get("name") or row.get("entity") or row.get("text"), max_len=220)
            if not name:
                return None
            row["name"] = name
            row["type"] = self._to_text(row.get("type") or row.get("label"), max_len=140)
            row["description"] = self._to_text(row.get("description"), max_len=500)
        elif item_type in {"pattern", "episode"}:
            text = self._to_text(row.get("text") or row.get("name") or row.get("value"), max_len=1400)
            if not text:
                return None
            row["text"] = text
        elif item_type == "relationship":
            source_node = self._to_text(row.get("source") or row.get("subject"), max_len=220)
            target_node = self._to_text(row.get("target") or row.get("object"), max_len=220)
            relation = self._to_text(row.get("relation") or row.get("predicate"), max_len=220)
            evidence = self._to_text(row.get("evidence"), max_len=500)
            if not (source_node or target_node or relation):
                return None
            row["source"] = source_node
            row["target"] = target_node
            row["relation"] = relation
            row["evidence"] = evidence
        else:
            return None

        row["importance"] = self._to_float(row.get("importance"), self.DEFAULT_IMPORTANCE.get(item_type, 0.6))
        row["confidence"] = self._to_optional_float(row.get("confidence"))
        row["ts"] = self._to_float(row.get("ts"), now)
        record_ref = self._to_text(row.get("record_ref"), max_len=128)
        row["record_ref"] = record_ref or self.make_record_ref(item_type=item_type, payload=row)
        return row

    def _upsert_type_row(
        self,
        *,
        cur: sqlite3.Cursor,
        item_type: str,
        row: Dict[str, Any],
        source: str,
        now: float,
    ) -> None:
        record_ref = row["record_ref"]
        importance = row["importance"]
        confidence = row.get("confidence")
        ts_value = row["ts"]

        if item_type == "fact":
            cur.execute("DELETE FROM facts WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO facts (record_ref, text, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (record_ref, row.get("text", ""), importance, confidence, source, ts_value, now),
            )
            return

        if item_type == "triple":
            cur.execute("DELETE FROM triples WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO triples (record_ref, subject, predicate, object, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_ref,
                    row.get("subject", ""),
                    row.get("predicate", ""),
                    row.get("object", ""),
                    importance,
                    confidence,
                    source,
                    ts_value,
                    now,
                ),
            )
            return

        if item_type == "entity":
            cur.execute("DELETE FROM entities WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO entities (record_ref, name, type, description, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_ref,
                    row.get("name", ""),
                    row.get("type", ""),
                    row.get("description", ""),
                    importance,
                    confidence,
                    source,
                    ts_value,
                    now,
                ),
            )
            return

        if item_type == "pattern":
            cur.execute("DELETE FROM patterns WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO patterns (record_ref, text, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (record_ref, row.get("text", ""), importance, confidence, source, ts_value, now),
            )
            return

        if item_type == "episode":
            cur.execute("DELETE FROM episodes WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO episodes (record_ref, text, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (record_ref, row.get("text", ""), importance, confidence, source, ts_value, now),
            )
            return

        if item_type == "relationship":
            cur.execute("DELETE FROM relationships WHERE record_ref = ?", (record_ref,))
            cur.execute(
                """
                INSERT INTO relationships (
                    record_ref, source_node, target_node, relation, evidence,
                    importance, confidence, source, ts, updated_ts
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_ref,
                    row.get("source", ""),
                    row.get("target", ""),
                    row.get("relation", ""),
                    row.get("evidence", ""),
                    importance,
                    confidence,
                    source,
                    ts_value,
                    now,
                ),
            )

    def _upsert_record_row(
        self,
        *,
        cur: sqlite3.Cursor,
        item_type: str,
        row: Dict[str, Any],
        source: str,
        now: float,
    ) -> None:
        record_ref = row["record_ref"]
        cur.execute("DELETE FROM records WHERE record_ref = ?", (record_ref,))
        cur.execute(
            """
            INSERT INTO records (record_ref, item_type, payload_json, importance, confidence, source, ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_ref,
                item_type,
                json.dumps(row, ensure_ascii=False, default=str),
                row.get("importance"),
                row.get("confidence"),
                source,
                row.get("ts"),
                now,
            ),
        )

    def persist_vectors(self, vectors: Iterable[Dict[str, Any]], source: str) -> int:
        now = time.time()
        conn = self._connect()
        cur = conn.cursor()
        count = 0
        for v in vectors:
            item_type = self._to_text(v.get("item_type"), max_len=40) or "unknown"
            item_ref = self._to_text(v.get("item_ref"), max_len=128)
            if not item_ref:
                continue
            vector = v.get("vector")
            if not isinstance(vector, list) or not vector:
                continue
            importance = self._to_float(v.get("importance"), self.DEFAULT_IMPORTANCE.get(item_type, 0.6))
            confidence = self._to_optional_float(v.get("confidence"))
            ts_value = self._to_float(v.get("ts"), now)
            cur.execute("DELETE FROM vectors WHERE item_type = ? AND item_ref = ?", (item_type, item_ref))
            cur.execute(
                """
                INSERT INTO vectors (item_type, item_ref, vector_json, importance, confidence, source, ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_type,
                    item_ref,
                    json.dumps(vector),
                    importance,
                    confidence,
                    source,
                    ts_value,
                    now,
                ),
            )
            count += 1
        conn.commit()
        conn.close()
        return count

    def load_all_vectors(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT item_type, item_ref, vector_json, importance, confidence, source, ts
            FROM vectors
            ORDER BY ts DESC
            """
        )
        rows = cur.fetchall()
        conn.close()
        out = []
        for r in rows:
            try:
                vec = json.loads(r["vector_json"])
            except Exception:
                vec = []
            out.append(
                {
                    "item_type": r["item_type"],
                    "item_ref": r["item_ref"],
                    "vector": vec,
                    "importance": r["importance"],
                    "confidence": r["confidence"],
                    "source": r["source"],
                    "ts": r["ts"],
                }
            )
        return out

    def hydrate_vector_hits(self, hits: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        hit_list = [dict(hit) for hit in hits if isinstance(hit, dict)]
        refs = [self._to_text(hit.get("item_ref"), max_len=128) for hit in hit_list]
        refs = [ref for ref in refs if ref]
        if not refs:
            return hit_list

        by_ref = self.fetch_records_by_refs(refs)

        hydrated: List[Dict[str, Any]] = []
        for hit in hit_list:
            item_ref = self._to_text(hit.get("item_ref"), max_len=128)
            record = by_ref.get(item_ref)
            if record:
                hit["record"] = record
                hit["payload"] = record.get("payload") or {}
                hit["record_ref"] = record.get("record_ref")
                hit["confidence"] = hit.get("confidence", record.get("confidence"))
                hit["text"] = self._record_to_text(record.get("item_type", ""), record.get("payload") or {})
            hydrated.append(hit)
        return hydrated

    def fetch_records_by_refs(self, refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        clean_refs = [self._to_text(ref, max_len=128) for ref in refs]
        clean_refs = [ref for ref in clean_refs if ref]
        if not clean_refs:
            return {}
        conn = self._connect()
        cur = conn.cursor()
        placeholders = ",".join("?" for _ in clean_refs)
        cur.execute(
            f"""
            SELECT record_ref, item_type, payload_json, importance, confidence, source, ts
            FROM records
            WHERE record_ref IN ({placeholders})
            """,
            clean_refs,
        )
        rows = cur.fetchall()
        conn.close()
        out: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            payload: Dict[str, Any] = {}
            try:
                parsed = json.loads(row["payload_json"] or "{}")
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}
            out[str(row["record_ref"])] = {
                "record_ref": row["record_ref"],
                "item_type": row["item_type"],
                "payload": payload,
                "importance": row["importance"],
                "confidence": row["confidence"],
                "source": row["source"],
                "ts": row["ts"],
            }
        return out

    def expand_graph_neighbors(self, seeds: Iterable[Dict[str, Any]], max_neighbors: int = 10) -> List[Dict[str, Any]]:
        node_terms = self._seed_node_terms(seeds)
        if not node_terms:
            return []

        node_terms = node_terms[:24]
        limit_each = max(4, int(max_neighbors))
        conn = self._connect()
        cur = conn.cursor()
        placeholders = ",".join("?" for _ in node_terms)
        params_rel = [*node_terms, *node_terms, limit_each]
        params_tri = [*node_terms, *node_terms, limit_each]
        params_ent = [*node_terms, limit_each]

        refs: List[str] = []
        metadata: Dict[str, Dict[str, Any]] = {}

        cur.execute(
            f"""
            SELECT record_ref, importance, confidence, ts
            FROM relationships
            WHERE lower(source_node) IN ({placeholders}) OR lower(target_node) IN ({placeholders})
            ORDER BY importance DESC, ts DESC
            LIMIT ?
            """,
            params_rel,
        )
        for row in cur.fetchall():
            record_ref = self._to_text(row["record_ref"], max_len=128)
            if not record_ref:
                continue
            refs.append(record_ref)
            metadata.setdefault(
                record_ref,
                {
                    "importance": row["importance"],
                    "confidence": row["confidence"],
                    "ts": row["ts"],
                    "retrieval_source": "graph_neighbor",
                    "graph_kind": "relationship",
                },
            )

        cur.execute(
            f"""
            SELECT record_ref, importance, confidence, ts
            FROM triples
            WHERE lower(subject) IN ({placeholders}) OR lower(object) IN ({placeholders})
            ORDER BY importance DESC, ts DESC
            LIMIT ?
            """,
            params_tri,
        )
        for row in cur.fetchall():
            record_ref = self._to_text(row["record_ref"], max_len=128)
            if not record_ref:
                continue
            refs.append(record_ref)
            metadata.setdefault(
                record_ref,
                {
                    "importance": row["importance"],
                    "confidence": row["confidence"],
                    "ts": row["ts"],
                    "retrieval_source": "graph_neighbor",
                    "graph_kind": "triple",
                },
            )

        cur.execute(
            f"""
            SELECT record_ref, importance, confidence, ts
            FROM entities
            WHERE lower(name) IN ({placeholders})
            ORDER BY importance DESC, ts DESC
            LIMIT ?
            """,
            params_ent,
        )
        for row in cur.fetchall():
            record_ref = self._to_text(row["record_ref"], max_len=128)
            if not record_ref:
                continue
            refs.append(record_ref)
            metadata.setdefault(
                record_ref,
                {
                    "importance": row["importance"],
                    "confidence": row["confidence"],
                    "ts": row["ts"],
                    "retrieval_source": "graph_neighbor",
                    "graph_kind": "entity",
                },
            )

        conn.close()
        unique_refs: List[str] = []
        seen: set[str] = set()
        for ref in refs:
            if ref in seen:
                continue
            seen.add(ref)
            unique_refs.append(ref)
        if not unique_refs:
            return []

        records = self.fetch_records_by_refs(unique_refs)
        out: List[Dict[str, Any]] = []
        for ref in unique_refs:
            record = records.get(ref)
            if not record:
                continue
            meta = metadata.get(ref, {})
            out.append(
                {
                    "item_type": record.get("item_type"),
                    "item_ref": ref,
                    "record_ref": ref,
                    "record": record,
                    "payload": record.get("payload") or {},
                    "importance": meta.get("importance", record.get("importance")),
                    "confidence": meta.get("confidence", record.get("confidence")),
                    "ts": meta.get("ts", record.get("ts")),
                    "score": 0.0,
                    "retrieval_source": meta.get("retrieval_source", "graph_neighbor"),
                    "graph_kind": meta.get("graph_kind"),
                    "text": self._record_to_text(record.get("item_type", ""), record.get("payload") or {}),
                }
            )
        return out[: max_neighbors]

    def _seed_node_terms(self, seeds: Iterable[Dict[str, Any]]) -> List[str]:
        terms: List[str] = []
        seen: set[str] = set()

        def _add(value: Any) -> None:
            text = self._to_text(value, max_len=220).casefold()
            if not text:
                return
            if text in seen:
                return
            seen.add(text)
            terms.append(text)

        for seed in seeds:
            if not isinstance(seed, dict):
                continue
            item_type = self._to_text(seed.get("item_type"), max_len=40)
            payload = seed.get("payload")
            if not isinstance(payload, dict):
                record = seed.get("record")
                if isinstance(record, dict):
                    payload = record.get("payload")
            if not isinstance(payload, dict):
                payload = {}

            if item_type == "entity":
                _add(payload.get("name"))
            elif item_type == "triple":
                _add(payload.get("subject"))
                _add(payload.get("object"))
            elif item_type == "relationship":
                _add(payload.get("source"))
                _add(payload.get("target"))

        return terms

    def _record_to_text(self, item_type: str, payload: Dict[str, Any]) -> str:
        if item_type == "fact":
            return self._to_text(payload.get("text"), max_len=1000)
        if item_type == "triple":
            s = self._to_text(payload.get("subject"), max_len=200)
            p = self._to_text(payload.get("predicate"), max_len=200)
            o = self._to_text(payload.get("object"), max_len=400)
            return " | ".join(part for part in (s, p, o) if part)
        if item_type == "entity":
            name = self._to_text(payload.get("name"), max_len=220)
            kind = self._to_text(payload.get("type"), max_len=140)
            description = self._to_text(payload.get("description"), max_len=500)
            core = f"{name} ({kind})" if name and kind else name or kind
            return f"{core}: {description}" if core and description else core or description
        if item_type in {"pattern", "episode"}:
            return self._to_text(payload.get("text"), max_len=1200)
        if item_type == "relationship":
            source_node = self._to_text(payload.get("source"), max_len=220)
            relation = self._to_text(payload.get("relation"), max_len=220)
            target_node = self._to_text(payload.get("target"), max_len=220)
            evidence = self._to_text(payload.get("evidence"), max_len=500)
            core = " -> ".join(part for part in (source_node, relation, target_node) if part)
            return f"{core} ({evidence})" if core and evidence else core or evidence
        return self._to_text(payload, max_len=1000)

    def _to_text(self, value: Any, max_len: int = 320) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            text = value.strip()
        else:
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except Exception:
                text = str(value)
        compact = " ".join(text.split())
        return compact[:max_len]

    def _to_float(self, value: Any, default: float) -> float:
        try:
            return float(value)
        except Exception:
            return float(default)

    def _to_optional_float(self, value: Any) -> Optional[float]:
        if value is None or value == "":
            return None
        try:
            return float(value)
        except Exception:
            return None
