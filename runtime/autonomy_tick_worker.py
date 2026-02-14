from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

from core.runtime.bus.event_bus import EventBus
from core.runtime.bus.events import Event
from providers.manager import SlotManager
from core.runtime.config import get_runtime_section


class AutonomyTickWorker:
    """
    Periodically emits model-targeted autonomy_tick events.
    Each target has its own interval/trigger and busy-skip behavior.
    """

    def __init__(self, bus: EventBus, slots: SlotManager):
        self.bus = bus
        self.slots = slots
        self.running = False
        self._next_due: Dict[str, float] = {}

    async def run(self) -> None:
        self.running = True
        while self.running:
            cfg = self._load_cfg()
            if not cfg["enabled"]:
                self._next_due.clear()
                await asyncio.sleep(0.5)
                continue

            now = time.time()
            current_names = set()
            for target in cfg["targets"]:
                name = target["name"]
                current_names.add(name)
                interval_sec = float(target["interval_sec"])
                if name not in self._next_due:
                    if cfg["fire_immediately"] and bool(target.get("fire_immediately", True)):
                        self._next_due[name] = now
                    else:
                        self._next_due[name] = now + interval_sec

                due = float(self._next_due.get(name, now + interval_sec))
                if now < due:
                    continue
                self._next_due[name] = now + interval_sec

                slot_name = str(target["slot"])
                if self.slots.is_slot_busy(slot_name):
                    continue

                await self.bus.publish(
                    Event(
                        event_type="autonomy_tick",
                        source_worker="autonomy_tick_worker",
                        payload={
                            "tick_type": "autonomy",
                            "target": name,
                            "slot": slot_name,
                            "trigger": str(target["trigger"]),
                            "emit_full": bool(target["emit_full"]),
                            "emit_diff": bool(target["emit_diff"]),
                            "interval_sec": interval_sec,
                            "ts": time.time(),
                        },
                    )
                )

            stale_names = [name for name in self._next_due if name not in current_names]
            for name in stale_names:
                self._next_due.pop(name, None)

            poll_interval = float(cfg["poll_interval_sec"])
            await asyncio.sleep(poll_interval)

    def _load_cfg(self) -> dict:
        raw = get_runtime_section("autonomy_tick", {})
        enabled = bool(raw.get("enabled", False))
        fire_immediately = bool(raw.get("fire_immediately", True))
        try:
            default_interval_sec = float(raw.get("default_interval_sec", raw.get("interval_sec", 60.0)))
        except Exception:
            default_interval_sec = 60.0
        default_interval_sec = max(0.1, default_interval_sec)

        try:
            poll_interval_sec = float(raw.get("poll_interval_sec", 0.25))
        except Exception:
            poll_interval_sec = 0.25
        poll_interval_sec = max(0.05, min(2.0, poll_interval_sec))

        targets = self._load_targets(raw=raw, default_interval_sec=default_interval_sec)
        return {
            "enabled": enabled,
            "fire_immediately": fire_immediately,
            "poll_interval_sec": poll_interval_sec,
            "targets": targets,
        }

    def _load_targets(self, *, raw: Dict[str, Any], default_interval_sec: float) -> List[Dict[str, Any]]:
        raw_targets = raw.get("targets")
        targets: List[Dict[str, Any]] = []

        defaults = [
            {"name": "dexter", "slot": "dexter", "trigger": "autonomy_tick_dexter", "emit_full": True, "emit_diff": False},
            {"name": "subconscious_a", "slot": "subconscious_a", "trigger": "autonomy_tick_subconscious_a", "emit_full": True, "emit_diff": False},
            {"name": "subconscious_b", "slot": "subconscious_b", "trigger": "autonomy_tick_subconscious_b", "emit_full": True, "emit_diff": False},
            {"name": "memory", "slot": "memory", "trigger": "autonomy_tick_memory", "emit_full": False, "emit_diff": True},
        ]

        if isinstance(raw_targets, dict):
            for default in defaults:
                name = default["name"]
                entry = raw_targets.get(name)
                if entry is None:
                    entry = {}
                if not isinstance(entry, dict):
                    continue
                if not bool(entry.get("enabled", True)):
                    continue
                targets.append(self._normalize_target(entry=entry, default=default, default_interval_sec=default_interval_sec))
        elif isinstance(raw_targets, list):
            for raw_entry in raw_targets:
                if not isinstance(raw_entry, dict):
                    continue
                if not bool(raw_entry.get("enabled", True)):
                    continue
                fallback_name = str(raw_entry.get("name", "")).strip().lower() or "target"
                default = {
                    "name": fallback_name,
                    "slot": str(raw_entry.get("slot", fallback_name)),
                    "trigger": str(raw_entry.get("trigger", f"autonomy_tick_{fallback_name}")),
                    "emit_full": bool(raw_entry.get("emit_full", True)),
                    "emit_diff": bool(raw_entry.get("emit_diff", False)),
                }
                targets.append(self._normalize_target(entry=raw_entry, default=default, default_interval_sec=default_interval_sec))
        else:
            for default in defaults:
                targets.append(self._normalize_target(entry={}, default=default, default_interval_sec=default_interval_sec))

        if not targets:
            for default in defaults:
                targets.append(self._normalize_target(entry={}, default=default, default_interval_sec=default_interval_sec))
        return targets

    def _normalize_target(self, *, entry: Dict[str, Any], default: Dict[str, Any], default_interval_sec: float) -> Dict[str, Any]:
        name = str(entry.get("name", default["name"])).strip().lower() or str(default["name"])
        slot = str(entry.get("slot", default["slot"])).strip() or str(default["slot"])
        trigger = str(entry.get("trigger", default["trigger"])).strip() or str(default["trigger"])
        try:
            interval_sec = float(entry.get("interval_sec", default_interval_sec))
        except Exception:
            interval_sec = default_interval_sec
        interval_sec = max(0.1, interval_sec)
        return {
            "name": name,
            "slot": slot,
            "trigger": trigger,
            "interval_sec": interval_sec,
            "emit_full": bool(entry.get("emit_full", default["emit_full"])),
            "emit_diff": bool(entry.get("emit_diff", default["emit_diff"])),
            "fire_immediately": bool(entry.get("fire_immediately", True)),
        }

    async def stop(self) -> None:
        self.running = False
