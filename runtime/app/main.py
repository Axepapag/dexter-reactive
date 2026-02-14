from __future__ import annotations

import asyncio
import argparse
import time
from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[3]

from core.runtime.bus.events import Event
from core.runtime.kernel import RuntimeKernel


async def _print_outputs(sup: RuntimeKernel) -> None:
    q = sup.bus.subscribe("console_output", ["user_facing_output"])
    while True:
        evt = await q.get()
        text = (evt.payload or {}).get("text", "")
        if text:
            print(f"[Dexter] {text}", flush=True)


async def _input_loop(sup: RuntimeKernel) -> None:
    while True:
        text = await asyncio.to_thread(input, "[User] > ")
        if not text:
            continue
        if text.strip().lower() in ("quit", "exit"):
            break
        await sup.bus.publish(
            Event(
                event_type="user_input_received",
                source_worker="console",
                payload={"text": text, "ts": time.time()},
            )
        )

async def _tail_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    with path.open("r", encoding="utf-8") as f:
        f.seek(0, 2)
        while True:
            line = f.readline()
            if line:
                print(line.rstrip("\n"), flush=True)
            else:
                await asyncio.sleep(0.05)

def _spawn_stream_terminal(channel: str) -> None:
    script = REPO_ROOT / "core" / "runtime" / "app" / "main.py"
    title = f"Dexter Trace - {channel}"
    cmd = f'start "{title}" cmd /k python "{script}" --stream-mode --stream-channel {channel}'
    subprocess.Popen(cmd, shell=True)

def _trace_path(channel: str = "all") -> Path:
    import yaml
    cfg_path = REPO_ROOT / "configs" / "runtime.yaml"
    data_root = REPO_ROOT / "data"
    trace_name = "trace_stream.jsonl"
    channel = "all" if channel == "bus" else channel
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        storage = cfg.get("storage") or {}
        data_root = Path(storage.get("data_root", str(data_root)))
        if channel == "memory":
            trace_name = storage.get("trace_log_memory", "trace_stream_memory.jsonl")
        elif channel == "subconscious":
            trace_name = storage.get("trace_log_subconscious", "trace_stream_subconscious.jsonl")
        elif channel == "forge":
            trace_name = storage.get("trace_log_forge", "trace_stream_forge.jsonl")
        else:
            trace_name = storage.get("trace_log", trace_name)
    return data_root / trace_name


async def main() -> None:
    parser = argparse.ArgumentParser(description="Dexter Reactive Runtime")
    parser.add_argument("--stream-mode", action="store_true", help="tail trace log")
    parser.add_argument(
        "--stream-channel",
        choices=["all", "bus", "memory", "subconscious", "forge"],
        default="all",
        help="trace channel to tail in stream mode",
    )
    parser.add_argument("--no-spawn", action="store_true", help="do not spawn trace terminal")
    args = parser.parse_args()

    if args.stream_mode:
        await _tail_file(_trace_path(args.stream_channel))
        return

    if not args.no_spawn:
        _spawn_stream_terminal("memory")
        _spawn_stream_terminal("subconscious")
        _spawn_stream_terminal("forge")
        _spawn_stream_terminal("bus")

    sup = RuntimeKernel(REPO_ROOT)
    await sup.start()
    printer = asyncio.create_task(_print_outputs(sup))
    try:
        await _input_loop(sup)
    finally:
        printer.cancel()
        await asyncio.gather(printer, return_exceptions=True)
        await sup.stop()


if __name__ == "__main__":
    asyncio.run(main())
