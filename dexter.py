#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def _run_launch(args: argparse.Namespace) -> int:
    script = ROOT / "launch_all.ps1"
    if not script.exists():
        print(f"Missing launcher script: {script}", file=sys.stderr)
        return 1

    cmd = [
        "powershell",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-ApiPort",
        str(args.api_port),
        "-CdpPort",
        str(args.cdp_port),
        "-ApiTimeoutSec",
        str(args.api_timeout_sec),
    ]
    if args.https:
        cmd.append("-Https")
    if args.no_kill:
        cmd.append("-NoKill")

    return subprocess.call(cmd, cwd=str(ROOT))


def _run_api(args: argparse.Namespace) -> int:
    try:
        import uvicorn  # type: ignore
    except Exception as exc:
        print(f"uvicorn import failed: {exc}", file=sys.stderr)
        return 1

    ssl_key = os.getenv("SSL_KEY_PATH") or str(ROOT / ".ssl" / "key.pem")
    ssl_cert = os.getenv("SSL_CERT_PATH") or str(ROOT / ".ssl" / "cert.pem")
    ssl_enabled = os.path.exists(ssl_key) and os.path.exists(ssl_cert)

    uvicorn.run(
        "core.runtime.app.api_server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        ssl_keyfile=ssl_key if ssl_enabled else None,
        ssl_certfile=ssl_cert if ssl_enabled else None,
    )
    return 0


def _run_runtime(args: argparse.Namespace) -> int:
    script = ROOT / "core" / "runtime" / "app" / "main.py"
    if not script.exists():
        print(f"Missing runtime script: {script}", file=sys.stderr)
        return 1

    cmd = [sys.executable, str(script)]
    if args.stream_mode:
        cmd.append("--stream-mode")
    if args.stream_channel:
        cmd.extend(["--stream-channel", args.stream_channel])
    if args.no_spawn:
        cmd.append("--no-spawn")
    return subprocess.call(cmd, cwd=str(ROOT))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dexter Reactive root entrypoint",
    )
    parser.set_defaults(
        command="launch",
        api_port=8000,
        cdp_port=9222,
        api_timeout_sec=30,
        https=False,
        no_kill=False,
    )
    sub = parser.add_subparsers(dest="command")

    launch = sub.add_parser("launch", help="Launch API + runtime terminals via launch_all.ps1")
    launch.add_argument("--api-port", type=int, default=8000)
    launch.add_argument("--cdp-port", type=int, default=9222)
    launch.add_argument("--api-timeout-sec", type=int, default=30)
    launch.add_argument("--https", action="store_true")
    launch.add_argument("--no-kill", action="store_true")

    api = sub.add_parser("api", help="Run FastAPI server directly")
    api.add_argument("--host", default="0.0.0.0")
    api.add_argument("--port", type=int, default=8000)
    api.add_argument("--reload", action="store_true")

    runtime = sub.add_parser("runtime", help="Run runtime console/worker loop")
    runtime.add_argument("--stream-mode", action="store_true")
    runtime.add_argument(
        "--stream-channel",
        choices=["all", "memory", "subconscious", "forge"],
        default="all",
    )
    runtime.add_argument("--no-spawn", action="store_true")

    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    # Default behavior stays "launch" for one-command startup.
    if getattr(args, "command", None) is None:
        args = parser.parse_args(["launch"])
    command = args.command
    if command == "launch":
        return _run_launch(args)
    if command == "api":
        return _run_api(args)
    if command == "runtime":
        return _run_runtime(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
