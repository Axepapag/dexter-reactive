from __future__ import annotations

from typing import Any, Dict, List, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .base import SkillError
from .utils import normalize_url, extract_emails, extract_phones, safe_text

def _has_meta_robots_noindex(soup: BeautifulSoup) -> bool:
    tag = soup.find("meta", attrs={"name": "robots"})
    if not tag:
        return False
    content = (tag.get("content") or "").lower()
    return "noindex" in content

def _count_words(text: str) -> int:
    return len([w for w in (text or "").split() if w.strip()])

class WebsiteQuickAudit:
    name = "website_quick_audit"
    description = "Lightweight website audit (basic SEO + conversion checks) for a single URL."

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Website URL to audit"},
                "timeout_s": {"type": "number", "default": 15},
                "user_agent": {"type": "string", "default": "DexterForgeAuditBot/1.0 (+contact: you@example.com)"},
            },
            "required": ["url"],
            "additionalProperties": False,
        }

    def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        url = normalize_url(args["url"])
        timeout_s = float(args.get("timeout_s", 15))
        ua = args.get("user_agent", "DexterForgeAuditBot/1.0 (+contact: you@example.com)")

        try:
            r = requests.get(url, timeout=timeout_s, headers={"User-Agent": ua}, allow_redirects=True)
        except Exception as e:
            raise SkillError("Fetch failed", {"url": url, "error": str(e)})

        final_url = r.url
        status = r.status_code
        html = safe_text(r.text, 400000)

        soup = BeautifulSoup(html, "html.parser")

        # Basic SEO signals
        title = (soup.title.string.strip() if soup.title and soup.title.string else "")
        desc_tag = soup.find("meta", attrs={"name": "description"})
        meta_description = (desc_tag.get("content") or "").strip() if desc_tag else ""
        h1s = [h.get_text(" ", strip=True) for h in soup.find_all("h1")]
        canon = soup.find("link", attrs={"rel": "canonical"})
        canonical = (canon.get("href") or "").strip() if canon else ""
        has_noindex = _has_meta_robots_noindex(soup)

        # Conversion cues
        a_tags = soup.find_all("a")
        cta_keywords = ("contact", "book", "schedule", "call", "quote", "estimate", "pricing", "buy", "get started")
        ctas = []
        for a in a_tags:
            txt = (a.get_text(" ", strip=True) or "").lower()
            href = (a.get("href") or "").strip()
            if any(k in txt for k in cta_keywords) or any(k in href.lower() for k in ("tel:", "mailto:", "contact", "book", "schedule")):
                ctas.append({"text": a.get_text(" ", strip=True)[:120], "href": href[:240]})
        ctas = ctas[:15]

        # Contact extraction
        text_blob = soup.get_text(" ", strip=True)
        emails = extract_emails(text_blob)[:25]
        phones = extract_phones(text_blob)[:25]

        # Images & alt text
        imgs = soup.find_all("img")
        img_count = len(imgs)
        missing_alt = sum(1 for im in imgs if not (im.get("alt") or "").strip())
        missing_alt_pct = (missing_alt / img_count) if img_count else 0.0

        # Links health (light check: just counts internal vs external)
        parsed = urlparse(final_url)
        domain = parsed.netloc.lower()
        internal = 0
        external = 0
        for a in a_tags:
            href = (a.get("href") or "").strip()
            if not href or href.startswith("#") or href.startswith("javascript:"):
                continue
            absu = urljoin(final_url, href)
            d = urlparse(absu).netloc.lower()
            if not d or d == domain:
                internal += 1
            else:
                external += 1

        # Content length
        word_count = _count_words(text_blob)

        # Heuristics / recommendations
        issues: List[Dict[str, Any]] = []
        recs: List[str] = []

        if status >= 400:
            issues.append({"severity": "high", "issue": f"HTTP status {status}", "detail": "Page returned an error status."})
        if not title:
            issues.append({"severity": "high", "issue": "Missing <title>", "detail": "Add a unique, keyword-relevant page title."})
        elif len(title) < 15 or len(title) > 65:
            issues.append({"severity": "med", "issue": "Title length suboptimal", "detail": f"Title length is {len(title)} chars; aim ~30–60."})

        if not meta_description:
            issues.append({"severity": "med", "issue": "Missing meta description", "detail": "Add a compelling 1–2 sentence description for SERPs."})
        elif len(meta_description) < 70 or len(meta_description) > 165:
            issues.append({"severity": "low", "issue": "Meta description length suboptimal", "detail": f"Meta description length is {len(meta_description)} chars; aim ~120–160."})

        if len(h1s) == 0:
            issues.append({"severity": "med", "issue": "No H1 found", "detail": "Add a single clear H1 describing the page."})
        elif len(h1s) > 1:
            issues.append({"severity": "low", "issue": "Multiple H1s", "detail": "Prefer a single H1; use H2/H3 for structure."})

        if has_noindex:
            issues.append({"severity": "high", "issue": "Page is set to noindex", "detail": "Meta robots includes noindex; verify this is intended."})

        if img_count and missing_alt_pct > 0.5:
            issues.append({"severity": "low", "issue": "Many images missing alt text", "detail": f"{missing_alt}/{img_count} images missing alt text."})

        if word_count < 250:
            issues.append({"severity": "med", "issue": "Thin content", "detail": f"Only ~{word_count} words detected; add helpful copy, FAQs, and proof."})

        if not (emails or phones):
            issues.append({"severity": "med", "issue": "No contact info found", "detail": "Add phone/email and a clear contact/booking CTA above the fold."})

        if len(ctas) == 0:
            issues.append({"severity": "med", "issue": "No obvious CTAs detected", "detail": "Add buttons like 'Get a Quote' or 'Book a Call'."})

        # Recommendations
        recs.append("Add a clear above-the-fold CTA (button) and repeat it 2–3 times down the page.")
        recs.append("Ensure title + meta description are unique and match the page intent (service + location).")
        recs.append("Add trust signals: reviews, certifications, case studies, before/after, guarantees.")
        recs.append("Add a short FAQ section addressing pricing, timelines, and common objections.")
        recs.append("Add structured internal links to core pages (Services, About, Contact).")

        return {
            "input_url": url,
            "final_url": final_url,
            "http_status": status,
            "seo": {
                "title": title,
                "meta_description": meta_description,
                "h1s": h1s[:5],
                "canonical": canonical,
                "noindex": has_noindex,
            },
            "conversion": {
                "cta_samples": ctas,
                "emails_found": emails,
                "phones_found": phones,
            },
            "content": {
                "word_count_est": word_count,
                "image_count": img_count,
                "images_missing_alt": missing_alt,
                "internal_links": internal,
                "external_links": external,
            },
            "issues": issues,
            "recommendations": recs,
        }

SKILL = WebsiteQuickAudit()
