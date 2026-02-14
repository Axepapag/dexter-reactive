import os
from typing import Any, Dict, List

# Try importing playwright
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

def _require_playwright():
    if not PLAYWRIGHT_AVAILABLE:
        raise RuntimeError("playwright library not found. Please install it via 'pip install playwright' and 'playwright install'")

def _truthy(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _open_shared_or_local_browser(*, headless: bool, timeout_ms: int, cdp_url: str, prefer_shared: bool):
    playwright_ctx = sync_playwright().start()
    try:
        if prefer_shared:
            browser = playwright_ctx.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(timeout_ms)
            return playwright_ctx, browser, context, page, True
    except Exception:
        pass

    browser = playwright_ctx.chromium.launch(headless=headless)
    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    return playwright_ctx, browser, context, page, False


def _normalize_step(step: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(step, dict):
        return {"action": ""}
    action = str(step.get("action", "")).strip().lower()
    if action:
        if action == "navigate":
            mapped = dict(step)
            mapped["action"] = "goto"
            if "url" not in mapped:
                mapped["url"] = step.get("target")
            return mapped
        if action == "extract_text":
            mapped = dict(step)
            mapped["action"] = "get_text"
            return mapped
        return step
    # Forge planner aliases
    if "navigate" in step:
        return {"action": "goto", "url": step.get("navigate")}
    if "extract" in step:
        return {"action": "get_text", "selector": step.get("extract")}
    if "screenshot" in step:
        return {"action": "screenshot", "path": step.get("screenshot")}
    if "click" in step:
        return {"action": "click", "selector": step.get("click")}
    if "type" in step and "selector" in step:
        return {"action": "type", "selector": step.get("selector"), "text": step.get("type")}
    return step


def browser_run_workflow(
    steps: List[Dict[str, Any]] | None = None,
    actions: List[Dict[str, Any]] | None = None,
    url: str | None = None,
    headless: bool = True,
    timeout_ms: int = 15000,
    use_shared_browser: bool = True,
    cdp_url: str = "http://127.0.0.1:9222",
) -> Dict[str, Any]:
    """
    Executes a sequence of browser actions.
    Steps format: [{'action': 'goto', 'url': '...'}, {'action': 'click', 'selector': '...'}, ...]
    """
    _require_playwright()
    workflow_steps: List[Dict[str, Any]] = list(steps or actions or [])
    if url and not workflow_steps:
        workflow_steps = [{"action": "goto", "url": url}]

    env_use_shared = _truthy(os.getenv("FORGE_BROWSER_USE_SHARED"), use_shared_browser)
    env_cdp = os.getenv("DEXTERBOX_CDP_URL", "").strip() or cdp_url
    results = {"success": True, "logs": [], "screenshots": [], "shared_session": False, "cdp_url": env_cdp}
    
    try:
        p, browser, context, page, shared = _open_shared_or_local_browser(
            headless=headless,
            timeout_ms=timeout_ms,
            cdp_url=env_cdp,
            prefer_shared=env_use_shared,
        )
        results["shared_session"] = shared
        results["logs"].append(
            f"browser_session={'shared_cdp' if shared else 'local_playwright'} cdp_url={env_cdp}"
        )
        try:
            for i, raw_step in enumerate(workflow_steps):
                step = _normalize_step(raw_step)
                action = step.get("action", "").lower()
                results["logs"].append(f"Executing step {i+1}: {action}")
                
                if action == "goto":
                    page.goto(step.get("url"), wait_until="domcontentloaded")
                
                elif action == "click":
                    if step.get("selector"):
                        page.click(step["selector"])
                    elif step.get("text"):
                        page.get_by_text(step["text"]).click()
                        
                elif action == "type":
                    page.fill(step["selector"], step.get("text", ""))
                        
                elif action == "press":
                    page.press(step["selector"], step.get("key", "Enter"))
                        
                elif action == "screenshot":
                    path = step.get("path", f"browser_step_{i}.png")
                    page.screenshot(path=path)
                    results["screenshots"].append(path)
                        
                elif action == "get_text":
                    text = page.inner_text(step["selector"])
                    results[f"step_{i}_text"] = text
            return results
        finally:
            # Keep shared browser alive; close only local browser sessions.
            if not shared:
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
            try:
                p.stop()
            except Exception:
                pass
            
    except Exception as e:
        return {"success": False, "error": str(e), "logs": results["logs"]}

def browser_open_url(url: str, headless: bool = False) -> Dict[str, Any]:
    """
    Simple helper to open a URL and take a screenshot.
    """
    return browser_run_workflow([
        {"action": "goto", "url": url},
        {"action": "screenshot", "path": "url_preview.png"}
    ], headless=headless)

def run_test(headless: bool = True) -> Dict[str, Any]:
    """
    Runs a simple test to verify browser automation capabilities by visiting example.com.
    """
    return browser_run_workflow([
        {"action": "goto", "url": "https://example.com"},
        {"action": "screenshot", "path": "browser_test_screenshot.png"}
    ], headless=headless)
