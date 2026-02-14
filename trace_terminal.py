#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import textwrap
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable

import yaml


ROOT = Path(__file__).resolve().parents[1]

_MEMORY_EVENT_TYPES = {
    "structured_knowledge_ready",
    "memory_retrieval_ready",
    "context_injection_ready_diff",
}
_FORGE_EVENT_TYPES = {
    "forge_request",
    "forge_plan_resolved",
    "forge_execute_attempt",
    "forge_repair_suggested",
    "forge_skill_invocation",
    "forge_skill_result",
    "tool_result_received",
    "dexter_terminal_request",
}


def _compact(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _safe_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _normalize_set(values: Iterable[str] | None) -> set[str]:
    out: set[str] = set()
    for value in values or []:
        text = str(value or "").strip().lower()
        if text:
            out.add(text)
    return out


def _load_storage() -> Dict[str, Path]:
    runtime_path = ROOT / "configs" / "runtime.yaml"
    storage_defaults: Dict[str, str] = {
        "data_root": str(ROOT / "data"),
        "trace_log": "trace_stream.jsonl",
        "trace_log_memory": "trace_stream_memory.jsonl",
        "trace_log_subconscious": "trace_stream_subconscious.jsonl",
        "trace_log_forge": "trace_stream_forge.jsonl",
    }

    data = {}
    if runtime_path.exists():
        try:
            with runtime_path.open("r", encoding="utf-8") as f:
                parsed = yaml.safe_load(f) or {}
            if isinstance(parsed, dict):
                storage = parsed.get("storage")
                if isinstance(storage, dict):
                    data = storage
        except Exception:
            data = {}

    merged = dict(storage_defaults)
    for k, v in data.items():
        if isinstance(v, (str, int, float)):
            merged[k] = str(v)

    data_root = Path(merged.get("data_root", str(ROOT / "data")))
    if not data_root.is_absolute():
        data_root = ROOT / data_root

    out: Dict[str, Path] = {"data_root": data_root}
    for key in ("trace_log", "trace_log_memory", "trace_log_subconscious", "trace_log_forge"):
        rel = Path(str(merged.get(key, "")))
        if not rel.is_absolute():
            rel = data_root / rel
        out[key] = rel
    return out


def _trace_path(channel: str) -> Path:
    storage = _load_storage()
    if channel == "bus":
        channel = "all"
    if channel == "memory":
        return storage["trace_log_memory"]
    if channel == "subconscious":
        return storage["trace_log_subconscious"]
    if channel == "forge":
        return storage["trace_log_forge"]
    return storage["trace_log"]


def _safe_json(line: str) -> Dict[str, Any] | None:
    try:
        data = json.loads(line)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _extract_event(record: Dict[str, Any]) -> Dict[str, Any]:
    evt = record.get("event")
    return evt if isinstance(evt, dict) else {}


def _is_internal_event(event: Dict[str, Any]) -> bool:
    src = str(event.get("source_worker", "")).strip().lower()
    et = str(event.get("event_type", "")).strip().lower()
    if src in {"memory_worker", "embedding_worker", "forge_worker"}:
        return False
    if et in _MEMORY_EVENT_TYPES or et in _FORGE_EVENT_TYPES:
        return False
    return True


def _summary(event: Dict[str, Any], max_chars: int) -> str:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return ""
    parts = []
    if "ok" in payload:
        parts.append(f"ok={payload.get('ok')}")
    for key in ("tool", "reason", "error", "text", "insight", "intent"):
        if key not in payload:
            continue
        raw = str(payload.get(key, "")).strip()
        if not raw:
            continue
        if len(raw) > max_chars:
            raw = raw[:max_chars] + "..."
        parts.append(f"{key}={raw}")
    return " | ".join(parts[:3])


def _wrap_text(text: str, width: int) -> str:
    raw = str(text or "")
    if width <= 20:
        return raw
    lines = raw.splitlines() or [raw]
    out: list[str] = []
    for line in lines:
        if not line.strip():
            out.append("")
            continue
        out.extend(
            textwrap.wrap(
                line,
                width=width,
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    return "\n".join(out)


def _event_ts(record: Dict[str, Any], event: Dict[str, Any]) -> float:
    return _safe_float(record.get("received_at") or event.get("ts") or time.time(), time.time())


def _event_stamp(ts: float) -> str:
    local = time.localtime(ts)
    frac = int((ts - int(ts)) * 1000)
    return f"{time.strftime('%H:%M:%S', local)}.{frac:03d}"


def _event_header(record: Dict[str, Any], event: Dict[str, Any]) -> str:
    ts = _event_ts(record, event)
    stamp = _event_stamp(ts)
    et = str(event.get("event_type", "")).strip() or "event"
    src = str(event.get("source_worker", "")).strip() or "unknown"
    corr = _compact(event.get("correlation_id"))
    cause = _compact(event.get("causation_id"))
    parts = [f"[{stamp}] {et} [{src}]"]
    if corr:
        parts.append(f"corr={corr}")
    if cause:
        parts.append(f"cause={cause}")
    return " | ".join(parts)


def _print_pretty_event(record: Dict[str, Any], event: Dict[str, Any], *, wrap_width: int, spacer_lines: int) -> None:
    header = _event_header(record, event)
    divider = "=" * min(max(60, len(header)), 140)
    print(divider, flush=True)
    print(header, flush=True)

    payload = event.get("payload")
    if isinstance(payload, dict):
        et = str(event.get("event_type", "")).strip().lower()
        # Human-first view for subconscious streams.
        if et == "subconscious_insight":
            for key in ("query", "insight", "reasoning", "recommended_next_action", "forge_intent"):
                value = _compact(payload.get(key))
                if value:
                    print(f"{key}: {_wrap_text(value, wrap_width)}", flush=True)
            meta = payload.get("research_meta")
            if isinstance(meta, dict):
                print("research_meta:", flush=True)
                print(_wrap_text(json.dumps(meta, ensure_ascii=False, indent=2, default=str), wrap_width), flush=True)

        print("payload:", flush=True)
        pretty_payload = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        print(_wrap_text(pretty_payload, wrap_width), flush=True)
    else:
        print("payload: <none>", flush=True)

    if spacer_lines > 0:
        print("\n" * spacer_lines, end="", flush=True)


def _print_subconscious_llm(record: Dict[str, Any], event: Dict[str, Any], *, wrap_width: int, spacer_lines: int) -> None:
    et = str(event.get("event_type", "")).strip().lower()
    if et != "subconscious_insight":
        return
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return
    ts = _event_ts(record, event)
    stamp = _event_stamp(ts)
    worker = str(payload.get("worker") or event.get("source_worker") or "subconscious").strip()
    insight = str(payload.get("insight", "")).strip()
    query = str(payload.get("query", "")).strip()
    if not insight:
        return
    print(f"[{stamp}] {worker}", flush=True)
    print(_wrap_text(insight, wrap_width), flush=True)
    if query:
        print(f"q: {_wrap_text(query, wrap_width)}", flush=True)
    if spacer_lines > 0:
        print("\n" * spacer_lines, end="", flush=True)


def _print_event(
    record: Dict[str, Any],
    *,
    mode: str,
    max_chars: int,
    wrap_width: int,
    spacer_lines: int,
) -> None:
    if mode == "raw":
        print(json.dumps(record, ensure_ascii=False, default=str), flush=True)
        return

    evt = _extract_event(record)
    if not evt:
        return
    if mode == "subconscious_llm":
        _print_subconscious_llm(record, evt, wrap_width=wrap_width, spacer_lines=spacer_lines)
        return
    if mode == "pretty":
        _print_pretty_event(record, evt, wrap_width=wrap_width, spacer_lines=spacer_lines)
        return
    ts = _event_ts(record, evt)
    stamp = _event_stamp(ts)
    et = str(evt.get("event_type", "")).strip() or "event"
    src = str(evt.get("source_worker", "")).strip() or "unknown"
    details = _summary(evt, max_chars=max_chars)
    if details:
        print(f"[{stamp}] {et} [{src}] {details}", flush=True)
    else:
        print(f"[{stamp}] {et} [{src}]", flush=True)


def _passes_filters(
    *,
    record: Dict[str, Any],
    event: Dict[str, Any],
    event_types: set[str],
    sources: set[str],
    contains: str,
) -> bool:
    if event_types:
        et = str(event.get("event_type", "")).strip().lower()
        if et not in event_types:
            return False
    if sources:
        src = str(event.get("source_worker", "")).strip().lower()
        if src not in sources:
            return False
    if contains:
        blob = json.dumps(record, ensure_ascii=False, default=str).lower()
        if contains not in blob:
            return False
    return True


def _read_tail_lines(path: Path, limit: int) -> list[str]:
    if limit <= 0:
        return []
    out: deque[str] = deque(maxlen=max(1, int(limit)))
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                out.append(line.rstrip("\n"))
    except Exception:
        return []
    return list(out)


def _tail(
    path: Path,
    *,
    channel: str,
    from_start: bool,
    poll_ms: int,
    mode: str,
    max_chars: int,
    bootstrap_lines: int,
    event_types: set[str],
    sources: set[str],
    contains: str,
    wrap_width: int,
    spacer_lines: int,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()

    print(f"[trace:{channel}] file={path}", flush=True)
    print("[trace] Ctrl+C to exit.", flush=True)
    if not from_start and bootstrap_lines > 0:
        lines = _read_tail_lines(path, bootstrap_lines)
        if lines:
            print(f"[trace] showing last {len(lines)} events...", flush=True)
        for line in lines:
            row = _safe_json(line.strip())
            if not row:
                continue
            evt = _extract_event(row)
            if channel == "internal" and not _is_internal_event(evt):
                continue
            if not _passes_filters(record=row, event=evt, event_types=event_types, sources=sources, contains=contains):
                continue
            _print_event(
                row,
                mode=mode,
                max_chars=max_chars,
                wrap_width=wrap_width,
                spacer_lines=spacer_lines,
            )

    with path.open("r", encoding="utf-8", errors="replace") as f:
        if not from_start:
            f.seek(0, 2)
        while True:
            line = f.readline()
            if not line:
                time.sleep(max(0.02, poll_ms / 1000.0))
                continue
            row = _safe_json(line.strip())
            if not row:
                continue
            evt = _extract_event(row)
            if channel == "internal" and not _is_internal_event(evt):
                continue
            if not _passes_filters(record=row, event=evt, event_types=event_types, sources=sources, contains=contains):
                continue
            _print_event(
                row,
                mode=mode,
                max_chars=max_chars,
                wrap_width=wrap_width,
                spacer_lines=spacer_lines,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Tail Dexter trace channels")
    parser.add_argument("--channel", choices=["memory", "subconscious", "forge", "internal", "all", "bus"], default="all")
    parser.add_argument("--from-start", action="store_true")
    parser.add_argument("--poll-ms", type=int, default=120)
    parser.add_argument("--format", choices=["raw", "summary", "pretty", "subconscious_llm"], default="raw")
    parser.add_argument("--max-chars", type=int, default=180)
    parser.add_argument("--bootstrap-lines", type=int, default=30)
    parser.add_argument("--event-type", action="append", default=[], help="repeatable exact event_type filter")
    parser.add_argument("--source", action="append", default=[], help="repeatable exact source_worker filter")
    parser.add_argument("--contains", default="", help="case-insensitive substring filter over full record JSON")
    parser.add_argument("--wrap-width", type=int, default=140)
    parser.add_argument("--spacer-lines", type=int, default=1)
    args = parser.parse_args()

    channel = str(args.channel)
    event_types = _normalize_set(args.event_type)
    sources = _normalize_set(args.source)
    contains = str(args.contains or "").strip().lower()
    mode = str(args.format).strip().lower()
    if mode == "subconscious_llm":
        event_types.add("subconscious_insight")
        if not sources:
            sources.update({"subconscious_a", "subconscious_b"})
    try:
        _tail(
            _trace_path(channel),
            channel=channel,
            from_start=bool(args.from_start),
            poll_ms=max(20, int(args.poll_ms)),
            mode=mode,
            max_chars=max(40, int(args.max_chars)),
            bootstrap_lines=max(0, int(args.bootstrap_lines)),
            event_types=event_types,
            sources=sources,
            contains=contains,
            wrap_width=max(30, int(args.wrap_width)),
            spacer_lines=max(0, int(args.spacer_lines)),
        )
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
