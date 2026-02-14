#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict

import yaml


ROOT = Path(__file__).resolve().parents[1]


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_api_key(explicit: str | None) -> str:
    if explicit:
        return str(explicit).strip()
    key = str(os.getenv("DEXTER_API_KEY", "")).strip()
    required = _truthy(os.getenv("DEXTER_API_KEY_REQUIRED", "false"))
    if required and key:
        return key
    return key


def _load_forge_trace_path() -> Path:
    runtime_path = ROOT / "configs" / "runtime.yaml"
    data_root = ROOT / "data"
    trace_name = "trace_stream_forge.jsonl"
    if runtime_path.exists():
        try:
            with runtime_path.open("r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            if isinstance(cfg, dict):
                storage = cfg.get("storage")
                if isinstance(storage, dict):
                    dr = storage.get("data_root")
                    if dr:
                        data_root = Path(str(dr))
                    tn = storage.get("trace_log_forge")
                    if tn:
                        trace_name = str(tn)
        except Exception:
            pass
    if not data_root.is_absolute():
        data_root = ROOT / data_root
    path = Path(trace_name)
    if not path.is_absolute():
        path = data_root / path
    return path


def _safe_json(text: str) -> Dict[str, Any] | None:
    try:
        row = json.loads(text)
    except Exception:
        return None
    return row if isinstance(row, dict) else None


def _format_forge_line(line: str, *, mode: str, max_chars: int) -> str | None:
    if mode == "raw":
        row = _safe_json(line)
        if row is None:
            return None
        return json.dumps(row, ensure_ascii=False, default=str)

    row = _safe_json(line)
    if not row:
        return None
    event = row.get("event")
    if not isinstance(event, dict):
        return None
    ts = float(row.get("received_at") or event.get("ts") or time.time())
    stamp = time.strftime("%H:%M:%S", time.localtime(ts))
    et = str(event.get("event_type", "")).strip() or "event"
    src = str(event.get("source_worker", "")).strip() or "unknown"
    payload = event.get("payload")
    details = ""
    if isinstance(payload, dict):
        pieces = []
        if "ok" in payload:
            pieces.append(f"ok={payload.get('ok')}")
        for key in ("tool", "intent", "reason", "error"):
            value = str(payload.get(key, "")).strip()
            if not value:
                continue
            if len(value) > max_chars:
                value = value[:max_chars] + "..."
            pieces.append(f"{key}={value}")
        details = " | ".join(pieces[:3])
    if details:
        return f"[{stamp}] {et} [{src}] {details}"
    return f"[{stamp}] {et} [{src}]"


def _tail_forge(path: Path, stop: threading.Event, *, from_start: bool, mode: str, max_chars: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    with path.open("r", encoding="utf-8", errors="replace") as f:
        if not from_start:
            f.seek(0, 2)
        while not stop.is_set():
            line = f.readline()
            if not line:
                time.sleep(0.12)
                continue
            rendered = _format_forge_line(line.strip(), mode=mode, max_chars=max_chars)
            if rendered:
                print(f"\n{rendered}", flush=True)


def _post_forge(*, api_url: str, intent: str, reason: str, api_key: str, insecure: bool) -> Dict[str, Any]:
    url = api_url.rstrip("/") + "/forge/submit"
    payload = {"intent": intent, "reason": reason}
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    context = None
    if insecure and url.lower().startswith("https://"):
        context = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=25, context=context) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    parsed = _safe_json(body)
    if parsed is None:
        return {"success": False, "raw": body}
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive Forge terminal")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--reason", default="forge_terminal_chat")
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--trace-from-start", action="store_true")
    parser.add_argument("--format", choices=["raw", "summary"], default="raw")
    parser.add_argument("--max-chars", type=int, default=180)
    args = parser.parse_args()

    api_url = str(args.api_url).strip() or "http://127.0.0.1:8000"
    reason = str(args.reason).strip() or "forge_terminal_chat"
    api_key = _resolve_api_key(str(args.api_key).strip())

    stop = threading.Event()
    trace_path = _load_forge_trace_path()
    t = threading.Thread(
        target=_tail_forge,
        args=(trace_path, stop),
        kwargs={
            "from_start": bool(args.trace_from_start),
            "mode": str(args.format).strip().lower(),
            "max_chars": max(40, int(args.max_chars)),
        },
        daemon=True,
    )
    t.start()

    print(f"[forge] trace={trace_path}", flush=True)
    print(f"[forge] api={api_url}", flush=True)
    print("[forge] Type intent and press Enter. Commands: /help, /reason <text>, /api <url>, /quit", flush=True)

    try:
        while True:
            try:
                raw = input("forge> ")
            except EOFError:
                break
            text = str(raw or "").strip()
            if not text:
                continue
            lower = text.lower()
            if lower in {"/quit", "quit", "exit"}:
                break
            if lower == "/help":
                print("[forge] /reason <text> sets submission reason", flush=True)
                print("[forge] /api <url> sets API base URL", flush=True)
                print("[forge] /quit exits", flush=True)
                continue
            if lower.startswith("/reason "):
                reason = text[8:].strip() or reason
                print(f"[forge] reason={reason}", flush=True)
                continue
            if lower.startswith("/api "):
                api_url = text[5:].strip() or api_url
                print(f"[forge] api={api_url}", flush=True)
                continue

            try:
                result = _post_forge(
                    api_url=api_url,
                    intent=text,
                    reason=reason,
                    api_key=api_key,
                    insecure=bool(args.insecure),
                )
                if result.get("success"):
                    print(f"[forge] submitted event_id={result.get('event_id')}", flush=True)
                else:
                    print(f"[forge] submit failed: {result}", flush=True)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                print(f"[forge] http {exc.code}: {body}", flush=True)
            except Exception as exc:
                print(f"[forge] submit error: {exc}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
