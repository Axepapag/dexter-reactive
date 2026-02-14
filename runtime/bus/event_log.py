from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable

from core.runtime.bus.events import Event
from core.runtime.log_sanitizer import sanitize_for_logs


class EventLog:
    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    async def append(self, event: Event) -> None:
        data = json.dumps(sanitize_for_logs(event.to_dict()), ensure_ascii=False)
        await self._write_line(data)

    async def _write_line(self, line: str) -> None:
        def _write() -> None:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

        import asyncio

        await asyncio.to_thread(_write)

    async def replay(self) -> Iterable[Dict]:
        if not self.log_path.exists():
            return []

        def _read() -> list[Dict]:
            out: list[Dict] = []
            with self.log_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
            return out

        import asyncio

        return await asyncio.to_thread(_read)
