from __future__ import annotations

import re
from urllib.parse import urlparse


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?1[\s\-.]?)?(?:\(?\d{3}\)?[\s\-.]?)\d{3}[\s\-.]?\d{4}")


def safe_text(text: str | None, max_chars: int = 200000) -> str:
    txt = str(text or "")
    if max_chars <= 0:
        return txt
    return txt[:max_chars]


def extract_emails(text: str | None) -> list[str]:
    found = EMAIL_RE.findall(str(text or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in found:
        key = item.lower().strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item.strip())
    return out


def extract_phones(text: str | None) -> list[str]:
    found = PHONE_RE.findall(str(text or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in found:
        normalized = re.sub(r"\D+", "", item)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(item.strip())
    return out


def normalize_url(url: str | None) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    if value.startswith("www."):
        value = f"https://{value}"
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return value
    if " " in value:
        return ""
    if "." in value:
        return f"https://{value}"
    return ""
