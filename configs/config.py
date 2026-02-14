from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_CFG_PATH = _ROOT / "configs" / "runtime.yaml"
_CACHE: Dict[str, Any] = {"mtime": None, "data": {}}


def load_runtime_cfg() -> Dict[str, Any]:
    try:
        mtime = _CFG_PATH.stat().st_mtime
    except OSError:
        return {}
    if _CACHE["data"] is None or _CACHE["mtime"] != mtime:
        with _CFG_PATH.open("r", encoding="utf-8") as f:
            _CACHE["data"] = yaml.safe_load(f) or {}
        _CACHE["mtime"] = mtime
    return _CACHE["data"] or {}


def get_runtime_section(name: str, default: Dict[str, Any] | None = None) -> Dict[str, Any]:
    cfg = load_runtime_cfg()
    section = cfg.get(name)
    if isinstance(section, dict):
        return section
    return default or {}
