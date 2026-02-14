from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import quote_plus
import time
import requests
from bs4 import BeautifulSoup

from .base import SkillError
from .utils import extract_emails, extract_phones, safe_text

class LeadgenLocalScrape:
    name = "leadgen_local_scrape"
    description = "Finds local businesses via public web search results and normalizes basic lead fields."

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "e.g., 'roofing company Austin TX'"},
                "limit": {"type": "integer", "default": 25, "minimum": 5, "maximum": 50},
                "timeout_s": {"type": "number", "default": 20},
                "user_agent": {"type": "string", "default": "DexterLeadBot/1.0 (+contact: you@example.com)"},
                "sleep_s": {"type": "number", "default": 1.0, "description": "polite delay between requests"},
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    def _ddg_html(self, query: str, timeout_s: float, ua: str) -> str:
        # DuckDuckGo HTML results (no API key). Might be blocked at scale; use responsibly.
        url = "https://duckduckgo.com/html/?q=" + quote_plus(query)
        r = requests.get(url, timeout=timeout_s, headers={"User-Agent": ua})
        if r.status_code >= 400:
            raise SkillError("Search failed", {"status": r.status_code})
        return safe_text(r.text, 400000)

    def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = args["query"].strip()
        limit = int(args.get("limit", 25))
        timeout_s = float(args.get("timeout_s", 20))
        ua = args.get("user_agent", "DexterLeadBot/1.0 (+contact: you@example.com)")
        sleep_s = float(args.get("sleep_s", 1.0))

        if not query:
            raise SkillError("query is required")

        html = self._ddg_html(query, timeout_s, ua)
        soup = BeautifulSoup(html, "html.parser")

        results = []
        for res in soup.select(".result"):
            a = res.select_one("a.result__a")
            snippet = res.select_one(".result__snippet")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            href = a.get("href") or ""
            snip = snippet.get_text(" ", strip=True) if snippet else ""
            results.append({"title": title, "url": href, "snippet": snip})

        # Dedup and cap
        seen = set()
        leads = []
        for r in results:
            u = r["url"]
            if not u or u in seen:
                continue
            seen.add(u)
            leads.append(r)
            if len(leads) >= limit:
                break

        # Light enrichment: fetch page and extract emails/phones (polite delay)
        enriched = []
        for i, lead in enumerate(leads):
            page_url = lead["url"]
            emails = []
            phones = []
            try:
                time.sleep(sleep_s)
                pr = requests.get(page_url, timeout=timeout_s, headers={"User-Agent": ua}, allow_redirects=True)
                text = safe_text(pr.text, 200000)
                emails = extract_emails(text)[:10]
                phones = extract_phones(text)[:10]
            except Exception:
                pass

            enriched.append({
                "name_guess": lead["title"][:120],
                "website": page_url,
                "snippet": lead.get("snippet", "")[:300],
                "emails": emails,
                "phones": phones,
            })

        return {
            "query": query,
            "count": len(enriched),
            "leads": enriched,
            "notes": {
                "source": "public_web_search",
                "respect_robots": "Recommended: implement robots.txt checks + caching for production.",
            }
        }

SKILL = LeadgenLocalScrape()
