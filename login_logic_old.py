"""
login_logic.py
==============
Playwright-based browser session manager with MongoDB persistence.

- Sessions stored in MongoDB collection: login_info
- playwright-stealth for anti-bot fingerprint evasion
- Aggressive token interception (headers + body + JWT heuristic)
- Full edge storage harvest: sessionStorage + IndexedDB
- Universal login heuristic (multi-step form aware)
- site_url is the primary key — 1 doc per site
- _do_fresh_login / _do_restore_session are importable coroutines for main.py
- fresh_login / load_session are threaded wrappers for interactive/notebook use

Install deps:
    uv sync
    uv run playwright install chromium
"""

import asyncio
import threading
import sys
import json
import re
import os
import time
import logging
from typing import Optional, Dict, Any

from playwright.async_api import async_playwright, Page
from playwright_stealth import Stealth
from motor.motor_asyncio import AsyncIOMotorClient
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# ============================================
# LOGGING
# ============================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ============================================
# CONFIG
# ============================================
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
DB_NAME   = os.getenv("DB_NAME", "scraper")
COLLECTION = "login_info"

# ============================================
# DATABASE
# ============================================

def _get_db():
    client = AsyncIOMotorClient(MONGO_URI)
    return client[DB_NAME]


async def get_login_info(site_url: str) -> Optional[Dict]:
    """Retrieve saved login profile for a site."""
    db = _get_db()
    return await db[COLLECTION].find_one({"site_url": site_url})


async def save_login_info(
    site_url: str,
    email: str,
    playwright_state: Dict[str, Any],
    intercepted_tokens: Dict[str, Any] = None,
    edge_storage: Dict[str, Any] = None,
    last_url: str = None,
) -> str:
    """Upsert a full browser profile into login_info, keyed by site_url."""
    db = _get_db()

    doc = {
        "site_url":           site_url,
        "email":              email,
        "last_url":           last_url or site_url,
        "playwright_state":   playwright_state,
        "intercepted_tokens": intercepted_tokens or {},
        "edge_storage":       edge_storage or {},
        "updated_at":         datetime.now(timezone.utc),
    }

    result = await db[COLLECTION].update_one(
        {"site_url": site_url},
        {"$set": doc},
        upsert=True,
    )

    logger.info(f"💾 Login info saved for: {site_url}")

    if result.upserted_id:
        return str(result.upserted_id)
    existing = await db[COLLECTION].find_one({"site_url": site_url})
    return str(existing["_id"])


async def delete_login_info(site_url: str) -> bool:
    """Delete a saved login profile by site_url."""
    db = _get_db()
    result = await db[COLLECTION].delete_one({"site_url": site_url})
    if result.deleted_count > 0:
        logger.info(f"🗑️ Login info deleted: {site_url}")
        return True
    logger.warning(f"⚠️ No login info found for: {site_url}")
    return False


async def list_login_info() -> list:
    """Return all saved login profiles."""
    db = _get_db()
    cursor = db[COLLECTION].find(
        {}, {"site_url": 1, "email": 1, "last_url": 1, "updated_at": 1}
    )
    return await cursor.to_list(length=None)


# ============================================
# TOKEN INTERCEPTION
# ============================================

_intercepted_tokens: Dict[str, Any] = {}


async def _intercept_tokens(response):
    """
    Scans every network response for auth tokens across 3 layers:
      1. Response headers  — Authorization, x-auth-token, x-csrf-token
      2. JSON body keys    — 20+ known token key names
      3. JWT heuristic     — any string starting with eyJ + 2 dots, regardless of key name
    Recursively searches nested dicts to handle GraphQL / wrapped responses.
    """
    try:
        url = response.url.lower()
        if not any(k in url for k in [
            "auth", "login", "signin", "token",
            "session", "refresh", "verify", "graphql",
        ]):
            return

        if response.status not in [200, 201]:
            return

        # ── Layer 1: Headers ──────────────────────────────────────────────────
        for h_key, h_val in response.headers.items():
            h_lower = h_key.lower()
            if h_lower in {
                "authorization", "x-auth-token",
                "x-csrf-token", "authorization-token",
            }:
                clean = h_val.split(" ", 1)[-1] if "bearer" in h_val.lower() else h_val
                _intercepted_tokens[f"header_{h_lower}"] = clean
                logger.info(f"🎯 Header token: {h_key}")

        # ── Layer 2 + 3: JSON body ────────────────────────────────────────────
        if "application/json" not in response.headers.get("content-type", ""):
            return

        try:
            body = await response.json()
        except Exception:
            return

        known_keys = {
            "accessToken", "access_token", "token", "jwt",
            "idToken", "id_token", "refresh_token", "refreshToken",
            "authToken", "auth_token", "session_id", "sessionId",
            "sessionToken", "session_token", "csrf_token", "csrfToken",
            "bearer", "bearerToken",
        }

        def _search(d: dict, prefix: str = ""):
            for k, v in d.items():
                full_key = f"{prefix}{k}"
                if k in known_keys or k.lower() in known_keys:
                    _intercepted_tokens[f"body_{full_key}"] = v
                    logger.info(f"🎯 Body token: {k}")
                elif (
                    isinstance(v, str)
                    and v.startswith("eyJ")
                    and v.count(".") == 2
                    and len(v) > 50
                ):
                    _intercepted_tokens[f"discovered_jwt_{full_key}"] = v
                    logger.info(f"🎯 JWT discovered in key: {k}")
                elif isinstance(v, dict):
                    _search(v, prefix=f"{k}_")

        if isinstance(body, dict):
            _search(body)

    except Exception:
        pass  # must never crash the main session


# ============================================
# EDGE STORAGE — harvest + inject
# ============================================

_HARVEST_JS = """
    async () => {
        const data = { sessionStorage: {}, indexedDB: {} };

        // sessionStorage
        for (let i = 0; i < sessionStorage.length; i++) {
            const k = sessionStorage.key(i);
            data.sessionStorage[k] = sessionStorage.getItem(k);
        }

        // IndexedDB — only auth-related databases to avoid dumping cache
        try {
            const dbs = await indexedDB.databases();
            for (const dbInfo of dbs) {
                const name = dbInfo.name.toLowerCase();
                if (!name.includes('auth') && !name.includes('firebase') && !name.includes('amplify')) continue;

                const dbObj = await new Promise((res, rej) => {
                    const r = indexedDB.open(dbInfo.name, dbInfo.version);
                    r.onsuccess = () => res(r.result);
                    r.onerror   = () => rej(r.error);
                });

                const dbData = { version: dbInfo.version, stores: {} };
                for (const storeName of dbObj.objectStoreNames) {
                    dbData.stores[storeName] = await new Promise((res) => {
                        const tx  = dbObj.transaction(storeName, 'readonly');
                        const req = tx.objectStore(storeName).getAll();
                        req.onsuccess = () => res(req.result);
                        req.onerror   = () => res([]);
                    });
                }
                dbObj.close();
                data.indexedDB[dbInfo.name] = dbData;
            }
        } catch(e) { console.error('IDB harvest failed:', e); }

        return data;
    }
"""

_INJECT_JS_TEMPLATE = """
    const edgeData = {EDGE_DATA};

    if (edgeData.sessionStorage) {
        for (const [k, v] of Object.entries(edgeData.sessionStorage)) {
            window.sessionStorage.setItem(k, v);
        }
    }

    if (edgeData.indexedDB) {
        for (const [dbName, dbData] of Object.entries(edgeData.indexedDB)) {
            const req = window.indexedDB.open(dbName, dbData.version || 1);

            req.onupgradeneeded = (e) => {
                const db = e.target.result;
                for (const storeName of Object.keys(dbData.stores)) {
                    if (!db.objectStoreNames.contains(storeName))
                        db.createObjectStore(storeName);
                }
            };

            req.onsuccess = (e) => {
                const db = e.target.result;
                for (const [storeName, records] of Object.entries(dbData.stores)) {
                    if (!db.objectStoreNames.contains(storeName)) continue;
                    const store = db.transaction(storeName, 'readwrite').objectStore(storeName);
                    for (const record of records) {
                        record && record.key !== undefined
                            ? store.put(record.value, record.key)
                            : store.put(record);
                    }
                }
            };
        }
    }
"""


async def _harvest_edge_storage(page: Page) -> Dict:
    try:
        data = await page.evaluate(_HARVEST_JS)
        logger.info(
            f"💿 Edge storage harvested — "
            f"sessionStorage: {len(data.get('sessionStorage', {}))} keys | "
            f"IDBs: {len(data.get('indexedDB', {}))}"
        )
        return data
    except Exception as e:
        logger.warning(f"⚠️ Edge storage harvest failed: {e}")
        return {"sessionStorage": {}, "indexedDB": {}}


async def _inject_edge_storage(page: Page, edge_storage: Dict):
    if not edge_storage:
        return
    script = _INJECT_JS_TEMPLATE.replace("{EDGE_DATA}", json.dumps(edge_storage))
    try:
        await page.add_init_script(script)
        logger.info("💿 Edge storage injection registered (fires before page JS)")
    except Exception as e:
        logger.warning(f"⚠️ Edge storage injection failed: {e}")


# ============================================
# SAVE SESSION (full state snapshot)
# ============================================

async def _save_session(context, page: Page, site_url: str, email: str):
    try:
        playwright_state = await context.storage_state()
        edge_storage     = await _harvest_edge_storage(page)

        await save_login_info(
            site_url=site_url,
            email=email,
            playwright_state=playwright_state,
            intercepted_tokens=_intercepted_tokens.copy(),
            edge_storage=edge_storage,
            last_url=page.url,
        )

        logger.info(
            f"💾 Snapshot saved | "
            f"URL: {page.url} | "
            f"Cookies: {len(playwright_state.get('cookies', []))} | "
            f"Tokens: {list(_intercepted_tokens.keys())}"
        )
    except Exception as e:
        logger.error(f"❌ Snapshot save failed: {e}")


# ============================================
# KEEP BROWSER OPEN + AUTO-SAVE EVERY 5 MIN
# ============================================

async def _keep_open(browser, context, page: Page, site_url: str, email: str):
    logger.info("✅ Browser is open — close it manually when done")
    logger.info("🔄 Auto-saving every 5 minutes...")
    while True:
        if not browser.is_connected():
            logger.info("🔴 Browser closed")
            break
        await asyncio.sleep(300)
        try:
            await _save_session(context, page, site_url, email)
            logger.info(f"🔄 Auto-saved at {time.strftime('%H:%M:%S')}")
        except Exception:
            pass


# ============================================
# UNIVERSAL LOGIN HEURISTIC
# ============================================

async def _smart_login_form(page: Page, email: str, password: str) -> bool:
    """
    Handles any standard web login form — single-step, multi-step, or OTP.
    Returns True if login was submitted successfully, False otherwise.

    Flow:
      1. Locate email/username field (tries 5 selectors in priority order)
      2. Detect multi-step — if password not visible, click Next/Continue/Send OTP
      3. Fill password → click Submit (or Enter as fallback)
      4. OTP fallback — if no password field ever appears, wait 40s for manual OTP
    """
    logger.info("🔍 Universal login heuristic starting...")

    try:
        # ── Step 1: Find email field ──────────────────────────────────────────
        email_selectors = [
            "input[type='email']",
            "input[name*='email']",
            "input[name*='user']",
            "input[autocomplete='username']",
            "input[type='text']",       # broad fallback
        ]
        email_field = None
        for sel in email_selectors:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                email_field = loc
                logger.info(f"📧 Email field found via: {sel}")
                break

        if not email_field:
            logger.error("❌ No email/username field found")
            return False

        await email_field.fill(email)
        logger.info(f"📧 Filled: {email}")

        # ── Step 2: Multi-step detection ──────────────────────────────────────
        pwd_locator = page.locator("input[type='password']").first
        if not await pwd_locator.is_visible():
            logger.info("🔄 Password not visible — checking for Next/Continue button...")
            next_btn = page.locator("button, a, input[type='submit']").filter(
                has_text=re.compile(
                    r"\b(next|continue|request otp|send otp)\b", re.IGNORECASE
                )
            ).first

            if await next_btn.count() > 0 and await next_btn.is_visible():
                await next_btn.click()
                try:
                    await pwd_locator.wait_for(state="visible", timeout=5000)
                except Exception:
                    pass
            else:
                logger.info("↩️  No Next button found — pressing Enter as fallback")
                await email_field.press("Enter")
                await asyncio.sleep(2)

        # ── Step 3: Fill password ─────────────────────────────────────────────
        if await pwd_locator.is_visible():
            await pwd_locator.fill(password)
            logger.info("🔑 Password filled")
        else:
            logger.info("📱 No password field — OTP flow detected. Waiting 40s for manual OTP...")
            await asyncio.sleep(40)
            return True

        # ── Step 4: Submit ────────────────────────────────────────────────────
        submit = page.locator("button, input[type='submit']").filter(
            has_text=re.compile(
                r"\b(log in|login|sign in|signin|submit)\b", re.IGNORECASE
            )
        ).first

        if await submit.count() > 0 and await submit.is_visible():
            await submit.click()
        else:
            logger.info("↩️  No Submit button — pressing Enter")
            await pwd_locator.press("Enter")

        logger.info("🚀 Login submitted — waiting for network idle...")
        await asyncio.sleep(2)
        await page.wait_for_load_state("networkidle", timeout=15000)
        return True

    except Exception as e:
        logger.error(f"❌ Login heuristic error: {e}")
        return False


# ============================================
# BROWSER FACTORY HELPERS
# ============================================

async def _make_context(playwright, storage_state=None):
    """Launch Chromium with sane defaults and optional saved session."""

    browser = await playwright.chromium.launch(
        headless=False,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-infobars",
        ],
    )

    context = await browser.new_context(
        viewport={"width": 1920, "height": 1080},
        screen={"width": 1920, "height": 1080},
        device_scale_factor=1,
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        storage_state=storage_state,
    )

    return browser, context


async def _make_page(context, edge_storage: Dict = None):
    """Create a new stealth page, attach token interceptor, inject edge storage."""
    page = await context.new_page()

    await Stealth().apply_stealth_async(page)
    page.on("response", lambda r: asyncio.create_task(_intercept_tokens(r)))

    if edge_storage:
        await _inject_edge_storage(page, edge_storage)

    return page


# ============================================
# FRESH LOGIN
# ============================================

async def _do_fresh_login(site_url: str, email: str, password: str):
    global _intercepted_tokens
    _intercepted_tokens = {}
    start = time.time()

    async with async_playwright() as p:
        browser, context = await _make_context(p)
        page = await _make_page(context)

        # ── Open site ─────────────────────────────────────────────────────────
        logger.info(f"🌐 Opening {site_url}...")
        await page.goto(site_url, wait_until="domcontentloaded")

        # ── Click Login button if not already on login page ───────────────────
        logger.info("🔍 Looking for login entry point...")
        await page.evaluate("""
            () => {
                const keywords = ['login', 'sign in', 'signin'];
                const candidates = [
                    ...document.querySelectorAll('a, button, [role="button"]'),
                ];
                for (const el of candidates) {
                    const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                    if (text.includes('search')) continue;
                    if (keywords.some(k => text === k) && text.length < 20) {
                        el.click(); return;
                    }
                }
            }
        """)
        await asyncio.sleep(2)
        await page.wait_for_load_state("networkidle", timeout=15000)

        # ── Universal login ───────────────────────────────────────────────────
        success = await _smart_login_form(page, email, password)
        if not success:
            logger.error("❌ Login failed. Inspect the browser.")
            input("Press ENTER to close browser...")
            await browser.close()
            return

        await page.wait_for_load_state("networkidle", timeout=15000)
        await asyncio.sleep(3)

        # ── Verify ────────────────────────────────────────────────────────────
        final_url = page.url
        logger.info(f"🏁 Final URL: {final_url}")

        if any(k in final_url.lower() for k in ["login", "signin", "sign-in"]):
            logger.error("⚠️ Still on login page — credentials may be wrong")
            input("Press ENTER to close browser...")
            await browser.close()
            return

        logger.info(f"🎉 LOGIN SUCCESSFUL! Tokens: {list(_intercepted_tokens.keys())}")
        await _save_session(context, page, site_url, email)
        logger.info(f"⏱️ Total time: {round(time.time() - start, 2)}s")

        await _keep_open(browser, context, page, site_url, email)


# ============================================
# RESTORE SESSION
# ============================================

async def _do_restore_session(site_url: str):
    global _intercepted_tokens
    _intercepted_tokens = {}

    profile = await get_login_info(site_url)
    if not profile:
        logger.error("❌ No saved session found. Run fresh_login() first.")
        return

    playwright_state = profile.get("playwright_state")
    edge_storage     = profile.get("edge_storage", {})
    last_url         = profile.get("last_url", site_url)
    email            = profile.get("email", "")

    updated_at = profile.get("updated_at")
    if updated_at:
        age_h = (datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600
        logger.info(f"⏰ Session age: {age_h:.1f}h")

    logger.info(f"🌐 Restoring to: {last_url}")

    async with async_playwright() as p:
        browser, context = await _make_context(p, storage_state=playwright_state)
        page = await _make_page(context, edge_storage=edge_storage)

        # Load base domain first — cookies must be in scope before navigating
        base = site_url.rstrip("/")
        await page.goto(base, wait_until="domcontentloaded")
        await asyncio.sleep(2)

        # Navigate to last known URL, then reload so app picks up all tokens
        await page.goto(last_url, wait_until="domcontentloaded")
        await asyncio.sleep(3)
        await page.reload(wait_until="domcontentloaded")
        await asyncio.sleep(3)

        logger.info(f"📍 URL after restore: {page.url}")

        # ── Session expired fallback ──────────────────────────────────────────
        if any(k in page.url.lower() for k in ["login", "signin", "sign-in", "auth"]):
            logger.warning("⚠️ Session expired — attempting re-login...")
            success = await _smart_login_form(page, email, "")
            if not success or any(k in page.url.lower() for k in ["login", "signin"]):
                logger.error("❌ Re-login failed. Run fresh_login() with credentials.")
                await browser.close()
                return

        logger.info(f"🎉 SESSION RESTORED! URL: {page.url}")
        await _keep_open(browser, context, page, site_url, email)


# ============================================
# THREAD RUNNER
# ============================================

def _run(coro):
    def _target():
        loop = (
            asyncio.ProactorEventLoop()
            if sys.platform == "win32"
            else asyncio.new_event_loop()
        )
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(coro)
        finally:
            loop.close()

    threading.Thread(target=_target, daemon=True).start()


# ============================================
# PUBLIC API
# ============================================

def fresh_login(email: str, password: str, site_url: str = "https://xebit.ai"):
    """First-time login — intercepts tokens, saves full session to MongoDB."""
    logger.info(f"🔐 Fresh login → {site_url}")
    _run(_do_fresh_login(site_url, email, password))


def load_session(site_url: str = "https://xebit.ai"):
    """Auto-login using the saved session from MongoDB."""
    logger.info(f"📂 Loading session → {site_url}")
    _run(_do_restore_session(site_url))


def delete_session(site_url: str = "https://xebit.ai"):
    """Delete a saved session from MongoDB."""
    loop = asyncio.new_event_loop()
    loop.run_until_complete(delete_login_info(site_url))
    loop.close()


def list_sessions():
    """List all saved sessions from MongoDB."""
    async def _list():
        sessions = await list_login_info()
        if not sessions:
            print("📭 No saved sessions")
            return
        print(f"\n📋 {len(sessions)} saved session(s) in '{DB_NAME}.{COLLECTION}':")
        for s in sessions:
            updated = s.get("updated_at")
            age_str = ""
            if updated:
                age_h   = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
                age_str = f"({age_h:.1f}h ago)"
            print(f"   → {s.get('site_url')}")
            print(f"        email    : {s.get('email', 'n/a')}")
            print(f"        last url : {s.get('last_url', 'n/a')}")
            print(f"        saved    : {updated} {age_str}")

    loop = asyncio.new_event_loop()
    loop.run_until_complete(_list())
    loop.close()


# ============================================
# READY
# ============================================
print("✅ login_logic.py loaded!")
print(f"\n📦 DB   : {MONGO_URI}  /  {DB_NAME}.{COLLECTION}")
print("\n📌 Commands:")
print("   fresh_login('email', 'password')               ← first-time login (xebit.ai)")
print("   fresh_login('email', 'pass', 'https://...')    ← first-time login any site")
print("   load_session()                                  ← restore xebit.ai session")
print("   load_session('https://anysite.com')             ← restore any session")
print("   list_sessions()                                 ← all sessions + age")
print("   delete_session()                                ← clear xebit.ai session")
print("\n⚠️  JWT tokens expire ~24h — run fresh_login() daily")
print("🔴 Close the browser manually when done!")