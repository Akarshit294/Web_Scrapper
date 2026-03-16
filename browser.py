"""
browser.py
==========
Central Playwright browser and page factory.
Every file that needs a browser imports from here.

Responsibilities:
    - Launch Chromium with anti-detection flags
    - Create browser context with optional saved session state
    - Create stealth pages with token interception always attached
    - Token interception logic (caller passes their own token_store dict)

What callers attach themselves (after make_page):
    - login_logic.py  : edge storage injection
    - crawl_engine.py : framenavigated listener, request tracking listeners
"""

import asyncio
import logging
from typing import Dict, Any, Optional

from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

# ============================================
# BROWSER LAUNCH ARGS
# ============================================
_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-infobars",
]

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# ============================================
# TOKEN INTERCEPTION
# ============================================
_KNOWN_TOKEN_KEYS = {
    "accessToken", "access_token", "token", "jwt",
    "idToken", "id_token", "refresh_token", "refreshToken",
    "authToken", "auth_token", "session_id", "sessionId",
    "sessionToken", "session_token", "csrf_token", "csrfToken",
    "bearer", "bearerToken",
}

_AUTH_URL_KEYWORDS = [
    "auth", "login", "signin", "token",
    "session", "refresh", "verify", "graphql",
]


async def _intercept_tokens(response, token_store: Dict[str, Any]):
    """
    Scans network responses for auth tokens across 3 layers:
      1. Response headers  — Authorization, x-auth-token, x-csrf-token
      2. JSON body keys    — 20+ known token key names
      3. JWT heuristic     — any eyJ... string with 2 dots, any key name
    Populates caller-provided token_store dict in place.
    """
    try:
        url = response.url.lower()
        if not any(k in url for k in _AUTH_URL_KEYWORDS):
            return
        if response.status not in [200, 201]:
            return

        # ── Layer 1: Response headers ─────────────────────────────────────────
        for h_key, h_val in response.headers.items():
            h_lower = h_key.lower()
            if h_lower in {
                "authorization", "x-auth-token",
                "x-csrf-token", "authorization-token",
            }:
                clean = h_val.split(" ", 1)[-1] if "bearer" in h_val.lower() else h_val
                token_store[f"header_{h_lower}"] = clean
                logger.info(f"🎯 Header token intercepted: {h_key}")

        # ── Layer 2 + 3: JSON body ────────────────────────────────────────────
        if "application/json" not in response.headers.get("content-type", ""):
            return
        try:
            body = await response.json()
        except Exception:
            return

        def _search(d: dict, prefix: str = ""):
            for k, v in d.items():
                full_key = f"{prefix}{k}"
                if k in _KNOWN_TOKEN_KEYS or k.lower() in _KNOWN_TOKEN_KEYS:
                    token_store[f"body_{full_key}"] = v
                    logger.info(f"🎯 Body token intercepted: {k}")
                elif (
                    isinstance(v, str)
                    and v.startswith("eyJ")
                    and v.count(".") == 2
                    and len(v) > 50
                ):
                    token_store[f"discovered_jwt_{full_key}"] = v
                    logger.info(f"🎯 JWT discovered in key: {k}")
                elif isinstance(v, dict):
                    _search(v, prefix=f"{k}_")

        if isinstance(body, dict):
            _search(body)

    except Exception:
        pass  # must never crash the session


# ============================================
# FACTORY FUNCTIONS
# ============================================

async def launch_browser(playwright) -> Browser:
    """Launch Chromium with anti-detection flags."""
    return await playwright.chromium.launch(
        headless=False,
        args=_LAUNCH_ARGS,
    )


async def make_context(
    browser: Browser,
    storage_state: Optional[Dict] = None,
) -> BrowserContext:
    """
    Create a browser context.
    Pass storage_state to restore a saved session (cookies + localStorage).
    """
    return await browser.new_context(
        viewport={"width": 1920, "height": 1080},
        screen={"width": 1920, "height": 1080},
        device_scale_factor=1,
        user_agent=_USER_AGENT,
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        storage_state=storage_state,
    )


async def make_page(
    context: BrowserContext,
    token_store: Dict[str, Any],
) -> Page:
    """
    Create a new page with stealth and token interception always attached.

    Args:
        context:     the browser context to open the page in
        token_store: caller-owned dict — token interception populates it in place

    After receiving the page, callers attach their own additional listeners:
        login_logic.py  → inject edge storage if restoring session
        crawl_engine.py → page.on("framenavigated", ...) + request tracking
    """
    page = await context.new_page()

    # Always: stealth fingerprint evasion
    await Stealth().apply_stealth_async(page)

    # Always: token interception — writes into caller's token_store
    page.on(
        "response",
        lambda r: asyncio.create_task(_intercept_tokens(r, token_store))
    )

    logger.debug("🌐 New stealth page created with token interception attached")
    return page