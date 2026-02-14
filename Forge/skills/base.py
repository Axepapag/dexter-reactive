from __future__ import annotations

from typing import Any, Dict


class SkillError(Exception):
    """Structured skill exception that can carry lightweight details."""

    def __init__(self, message: str, details: Dict[str, Any] | None = None):
        super().__init__(str(message))
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": False,
            "error": str(self),
            "details": dict(self.details or {}),
        }
