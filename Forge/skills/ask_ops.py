__tool_prefix__ = "ask_ops"

from typing import Any, Dict, List


def request_user_location() -> Dict[str, Any]:
    return request_information(
        question="Please provide your current city or location.",
        fields=["city_or_location"],
        intent="location_request",
        priority="high",
    )


def request_information(
    question: str,
    fields: List[str] | None = None,
    intent: str = "information_request",
    priority: str = "normal",
) -> Dict[str, Any]:
    """
    Build a structured ask payload for UI layers.
    This does not block for input; it returns machine-readable request metadata.
    """
    clean_question = str(question or "").strip()
    if not clean_question:
        return {"success": False, "error": "question is required", "code": "ASK_MISSING_QUESTION"}
    clean_fields = [str(f).strip() for f in (fields or []) if str(f).strip()]
    return {
        "success": True,
        "data": {
            "question": clean_question,
            "fields": clean_fields,
            "intent": str(intent or "information_request").strip() or "information_request",
            "priority": str(priority or "normal").strip() or "normal",
            "response_format": "text_or_json",
        },
    }
