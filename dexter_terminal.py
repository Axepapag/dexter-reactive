#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List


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


def _http_post_json(
    *,
    url: str,
    body: Dict[str, Any],
    api_key: str,
    insecure: bool,
    timeout_sec: int = 30,
) -> Dict[str, Any]:
    payload = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    context = ssl._create_unverified_context() if insecure and url.lower().startswith("https://") else None
    with urllib.request.urlopen(req, timeout=timeout_sec, context=context) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {"success": False, "raw": raw}


def _http_get_json(*, url: str, api_key: str, insecure: bool, timeout_sec: int = 30) -> Dict[str, Any]:
    headers: Dict[str, str] = {}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(url, headers=headers, method="GET")
    context = ssl._create_unverified_context() if insecure and url.lower().startswith("https://") else None
    with urllib.request.urlopen(req, timeout=timeout_sec, context=context) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {"ok": False, "raw": raw}


def _submit_user_message(*, base_url: str, message: str, api_key: str, insecure: bool) -> str:
    url = base_url.rstrip("/") + "/chat/user"
    result = _http_post_json(url=url, body={"message": message}, api_key=api_key, insecure=insecure)
    event_id = str(result.get("event_id", "")).strip()
    if not event_id:
        raise RuntimeError(f"invalid_chat_submit_response:{result}")
    return event_id


def _is_fire_and_forget_message(text: str) -> bool:
    low = str(text or "").strip().lower()
    return low.startswith("@sub") or low.startswith("@suba") or low.startswith("@subb") or low.startswith("@forge") or low.startswith("@memory")


def _wait_for_reply(
    *,
    base_url: str,
    correlation_id: str,
    api_key: str,
    insecure: bool,
    timeout_sec: int,
    poll_sec: float,
    limit: int,
 ) -> Dict[str, str]:
    start = time.time()
    seen: set[str] = set()
    while (time.time() - start) < timeout_sec:
        qs = urllib.parse.urlencode({"limit": max(1, min(int(limit), 200))})
        url = base_url.rstrip("/") + "/outputs?" + qs
        payload = _http_get_json(url=url, api_key=api_key, insecure=insecure)
        items = payload.get("items")
        if isinstance(items, list):
            for row in items:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("event_id", "")).strip()
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                if str(row.get("correlation_id", "")).strip() != correlation_id:
                    continue
                text = str(row.get("text", "")).strip()
                if text:
                    kind = str(row.get("kind", "response")).strip().lower() or "response"
                    return {"text": text, "kind": kind}
        time.sleep(max(0.1, poll_sec))
    raise TimeoutError(f"timeout_waiting_for_reply:{timeout_sec}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive Dexter terminal")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--timeout-sec", type=int, default=90)
    parser.add_argument("--poll-sec", type=float, default=0.5)
    parser.add_argument("--outputs-limit", type=int, default=500)
    args = parser.parse_args()

    api_url = str(args.api_url).strip() or "http://127.0.0.1:8000"
    api_key = _resolve_api_key(str(args.api_key).strip())

    print(f"[dexter] api={api_url}", flush=True)
    print("[dexter] Type message and press Enter. Commands: /help, /api <url>, /quit", flush=True)
    print("[dexter] Routing prefixes: @forge <intent>, @sub <message>, @suba <message>, @subb <message>", flush=True)

    while True:
        try:
            raw = input("Jeffrey> ")
        except EOFError:
            break
        text = str(raw or "").strip()
        if not text:
            continue
        low = text.lower()
        if low in {"/quit", "quit", "exit"}:
            break
        if low == "/help":
            print("[dexter] /api <url> sets API base URL", flush=True)
            print("[dexter] @forge <intent> sends direct to Forge", flush=True)
            print("[dexter] @sub <msg> sends direct to both subconscious workers", flush=True)
            print("[dexter] @suba <msg> sends direct to subconscious_a", flush=True)
            print("[dexter] @subb <msg> sends direct to subconscious_b", flush=True)
            print("[dexter] /quit exits", flush=True)
            continue
        if low.startswith("/api "):
            api_url = text[5:].strip() or api_url
            print(f"[dexter] api={api_url}", flush=True)
            continue
        try:
            corr = _submit_user_message(base_url=api_url, message=text, api_key=api_key, insecure=bool(args.insecure))
            if _is_fire_and_forget_message(text):
                print(f"[dexter] submitted event_id={corr} (fire-and-forget)", flush=True)
                continue
            reply = _wait_for_reply(
                base_url=api_url,
                correlation_id=corr,
                api_key=api_key,
                insecure=bool(args.insecure),
                timeout_sec=max(5, int(args.timeout_sec)),
                poll_sec=max(0.1, float(args.poll_sec)),
                limit=max(5, int(args.outputs_limit)),
            )
            if str(reply.get("kind", "response")).strip().lower() == "error":
                print(f"[dexter:error] {reply.get('text', '')}", flush=True)
            elif str(reply.get("kind", "")).strip().lower() == "forge_result":
                print(f"[Forge] {reply.get('text', '')}", flush=True)
            elif str(reply.get("kind", "")).strip().lower() == "subconscious_insight":
                print(f"[Subconscious] {reply.get('text', '')}", flush=True)
            else:
                print(f"[Dexter] {reply.get('text', '')}", flush=True)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            print(f"[dexter] http {exc.code}: {body}", flush=True)
        except TimeoutError as exc:
            print(f"[dexter] {exc}", flush=True)
        except Exception as exc:
            print(f"[dexter] error: {exc}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
