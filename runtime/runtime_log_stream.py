from __future__ import annotations

import asyncio
import io
import sys
import threading
import traceback
from typing import Any, Callable, Optional

Emitter = Callable[[str, Any], None]


class _StreamMirror(io.TextIOBase):
    def __init__(self, stream_name: str, wrapped: io.TextIOBase, emitter: Emitter, component: str):
        self._stream_name = stream_name
        self._wrapped = wrapped
        self._emitter = emitter
        self._component = component
        self._buffer = ""
        self._lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def write(self, data: str) -> int:
        if not isinstance(data, str):
            data = str(data)
        with self._lock:
            self._wrapped.write(data)
            self._wrapped.flush()
            self._buffer += data

            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                self._emit(line)

            # Safety valve for long single-line writes with no newline.
            if len(self._buffer) >= 65536:
                self._emit(self._buffer)
                self._buffer = ""
        return len(data)

    def flush(self) -> None:
        with self._lock:
            self._wrapped.flush()
            if self._buffer:
                self._emit(self._buffer)
                self._buffer = ""

    def _emit(self, line: str) -> None:
        if line == "":
            return
        try:
            self._emitter(
                "runtime_log",
                {
                    "component": self._component,
                    "stream": self._stream_name,
                    "message": line,
                },
            )
        except Exception:
            return


def install_runtime_log_stream(emitter: Emitter, component: str = "dexter") -> None:
    if isinstance(sys.stdout, _StreamMirror) and isinstance(sys.stderr, _StreamMirror):
        return

    original_stdout = sys.stdout
    original_stderr = sys.stderr

    sys.stdout = _StreamMirror("stdout", original_stdout, emitter, component)
    sys.stderr = _StreamMirror("stderr", original_stderr, emitter, component)

    def _emit_exception(prefix: str, exc_type: type[BaseException], exc: BaseException, tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            emitter(
                "runtime_exception",
                {
                    "component": component,
                    "source": prefix,
                    "traceback": text,
                },
            )
        except Exception:
            return

    def _excepthook(exc_type, exc, tb):
        _emit_exception("sys.excepthook", exc_type, exc, tb)
        original_excepthook(exc_type, exc, tb)

    def _threading_excepthook(args):
        _emit_exception("threading.excepthook", args.exc_type, args.exc_value, args.exc_traceback)
        original_threading_excepthook(args)

    def _unraisablehook(args):
        exc_type = type(args.exc_value) if args.exc_value else Exception
        exc_value = args.exc_value if args.exc_value else Exception(str(args.err_msg or "Unraisable exception"))
        _emit_exception("sys.unraisablehook", exc_type, exc_value, args.exc_traceback)
        original_unraisablehook(args)

    original_excepthook = sys.excepthook
    sys.excepthook = _excepthook

    original_threading_excepthook = getattr(threading, "excepthook", None)
    if original_threading_excepthook:
        threading.excepthook = _threading_excepthook

    original_unraisablehook = getattr(sys, "unraisablehook", None)
    if original_unraisablehook:
        sys.unraisablehook = _unraisablehook


def install_asyncio_exception_stream(emitter: Emitter, component: str = "dexter", loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
    target_loop = loop or asyncio.get_running_loop()
    previous = target_loop.get_exception_handler()

    def _handler(active_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        try:
            message = str(context.get("message") or "Unhandled asyncio exception")
            exc = context.get("exception")
            if exc is not None:
                tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            else:
                tb_text = message
            emitter(
                "runtime_exception",
                {
                    "component": component,
                    "source": "asyncio",
                    "traceback": tb_text,
                    "message": message,
                },
            )
        except Exception:
            pass

        if previous:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    target_loop.set_exception_handler(_handler)
