"""
login_logic.py
==============
Browser session manager — login, restore, save, keep-alive.

Imports DB operations from database.py.
Imports browser setup from browser.py.
Owns: login heuristic, edge storage, session snapshot, keep-alive loop.
"""

import asyncio
import threading
import sys
import json
import re
import os
import time
import logging
from typing import Dict, Any

from playwright.async_api import async_playwright, Page
from dotenv import load_dotenv

from database import (
    get_login_info,
    save_login_info,
    delete_login_info,
    list_login_info,
    DB_NAME,
    LOGIN_COLLECTION,
)
from browser import launch_browser, make_context, make_page

load_dotenv()

logger = logging.getLogger(__name__)

# ============================================
# EDGE STORAGE — harvest + inject
# ============================================

_HARVEST_JS = """
    async () => {
        const data = { sessionStorage: {}, indexedDB: {} };

        for (let i = 0; i < sessionStorage.length; i++) {
            const k = sessionStorage.key(i);
            data.sessionStorage[k] = sessionStorage.getItem(k);
        }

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
    """Inject sessionStorage + IndexedDB before page JS runs."""
    if not edge_storage:
        return
    script = _INJECT_JS_TEMPLATE.replace("{EDGE_DATA}", json.dumps(edge_storage))
    try:
        await page.add_init_script(script)
        logger.info("💿 Edge storage injection registered")
    except Exception as e:
        logger.warning(f"⚠️ Edge storage injection failed: {e}")


# ============================================
# SAVE SESSION SNAPSHOT
# ============================================

async def _save_session(context, page: Page, site_url: str, email: str, token_store: Dict):
    try:
        playwright_state = await context.storage_state()
        edge_storage     = await _harvest_edge_storage(page)

        await save_login_info(
            site_url=site_url,
            email=email,
            playwright_state=playwright_state,
            intercepted_tokens=token_store.copy(),
            edge_storage=edge_storage,
            last_url=page.url,
        )

        logger.info(
            f"💾 Snapshot saved | URL: {page.url} | "
            f"Cookies: {len(playwright_state.get('cookies', []))} | "
            f"Tokens: {list(token_store.keys())}"
        )
    except Exception as e:
        logger.error(f"❌ Snapshot save failed: {e}")


# ============================================
# KEEP BROWSER OPEN + AUTO-SAVE
# ============================================

async def _keep_open(browser, context, page: Page, site_url: str, email: str, token_store: Dict):
    logger.info("✅ Browser is open — close it manually when done")
    logger.info("🔄 Auto-saving every 5 minutes...")
    while True:
        if not browser.is_connected():
            logger.info("🔴 Browser closed")
            break
        await asyncio.sleep(300)
        try:
            await _save_session(context, page, site_url, email, token_store)
            logger.info(f"🔄 Auto-saved at {time.strftime('%H:%M:%S')}")
        except Exception:
            pass


# ============================================
# UNIVERSAL LOGIN HEURISTIC
# ============================================

async def _smart_login_form(page: Page, email: str, password: str) -> bool:
    """
    Handles any standard web login form — single-step, multi-step, or OTP.
    Returns True if login submitted successfully, False otherwise.
    """
    logger.info("🔍 Universal login heuristic starting...")

    try:
        # ── Step 1: Find email/username field ────────────────────────────────
        email_selectors = [
            "input[type='email']",
            "input[name*='email']",
            "input[name*='user']",
            "input[autocomplete='username']",
            "input[type='text']",
        ]
        email_field = None
        for sel in email_selectors:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                email_field = loc
                logger.info(f"📧 Email field found: {sel}")
                break

        if not email_field:
            logger.error("❌ No email/username field found")
            return False

        await email_field.fill(email)
        logger.info(f"📧 Filled: {email}")

        # ── Step 2: Multi-step detection ──────────────────────────────────────
        pwd_locator = page.locator("input[type='password']").first
        if not await pwd_locator.is_visible():
            logger.info("🔄 Password not visible — looking for Next/Continue...")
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
                logger.info("↩️ No Next button — pressing Enter")
                await email_field.press("Enter")
                await asyncio.sleep(2)

        # ── Step 3: Fill password ─────────────────────────────────────────────
        if await pwd_locator.is_visible():
            await pwd_locator.fill(password)
            logger.info("🔑 Password filled")
        else:
            logger.info("📱 OTP flow — waiting 40s for manual OTP...")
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
            logger.info("↩️ No Submit button — pressing Enter")
            await pwd_locator.press("Enter")

        logger.info("🚀 Login submitted — waiting for network idle...")
        await asyncio.sleep(2)
        await page.wait_for_load_state("networkidle", timeout=15000)
        return True

    except Exception as e:
        logger.error(f"❌ Login heuristic error: {e}")
        return False


# ============================================
# HEADLESS LOGIN + RESTORE — for crawl_engine
# ============================================
 
async def _login_and_return(
    site_url: str,
    email: str,
    password: str,
):
    """
    Full login — saves session to DB — returns (browser, context, page, token_store).
    Does NOT call _keep_open. Used by crawl_engine to crawl immediately after login.
    """
    from playwright.async_api import async_playwright as _apw
    token_store: Dict[str, Any] = {}
 
    p       = await _apw().start()
    browser = await launch_browser(p)
    context = await make_context(browser)
    page    = await make_page(context, token_store=token_store)
 
    logger.info(f"🌐 [headless] Opening {site_url}...")
    await page.goto(site_url, wait_until="domcontentloaded")
 
    await page.evaluate("""
        () => {
            const keywords = ['login', 'sign in', 'signin'];
            const candidates = [...document.querySelectorAll('a, button, [role="button"]')];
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
 
    success = await _smart_login_form(page, email, password)
    if not success:
        logger.error("❌ [headless] Login failed")
        await browser.close()
        await p.stop()
        return None, None, None, None
 
    await page.wait_for_load_state("networkidle", timeout=15000)
    await asyncio.sleep(3)
 
    if any(k in page.url.lower() for k in ["login", "signin", "sign-in"]):
        logger.error("❌ [headless] Still on login page — credentials may be wrong")
        await browser.close()
        await p.stop()
        return None, None, None, None
 
    await _save_session(context, page, site_url, email, token_store)
    logger.info("🎉 [headless] Login successful — handing off to crawl engine")
    return browser, context, page, token_store
 
 
async def _restore_and_return(site_url: str):
    """
    Restore saved session — returns (browser, context, page, token_store).
    Does NOT call _keep_open. Used by crawl_engine to crawl immediately after restore.
    """
    from playwright.async_api import async_playwright as _apw
    token_store: Dict[str, Any] = {}
 
    profile = await get_login_info(site_url)
    if not profile:
        logger.error("❌ [headless] No saved session for %s", site_url)
        return None, None, None, None
 
    playwright_state = profile.get("playwright_state")
    edge_storage     = profile.get("edge_storage", {})
    last_url         = profile.get("last_url", site_url)
    email            = profile.get("email", "")
 
    p       = await _apw().start()
    browser = await launch_browser(p)
    context = await make_context(browser, storage_state=playwright_state)
    page    = await make_page(context, token_store=token_store)
 
    if edge_storage:
        await _inject_edge_storage(page, edge_storage)
 
    base = site_url.rstrip("/")
    await page.goto(base, wait_until="domcontentloaded")
    await asyncio.sleep(2)
    await page.goto(last_url, wait_until="domcontentloaded")
    await asyncio.sleep(3)
    await page.reload(wait_until="domcontentloaded")
    await asyncio.sleep(3)
 
    logger.info(f"📍 [headless] URL after restore: {page.url}")
 
    if any(k in page.url.lower() for k in ["login", "signin", "sign-in", "auth"]):
        logger.warning("⚠️ [headless] Session expired — re-logging in...")
        password = profile.get("password", "")
        success  = await _smart_login_form(page, email, password)
        if not success or any(k in page.url.lower() for k in ["login", "signin"]):
            logger.error("❌ [headless] Re-login failed")
            await browser.close()
            await p.stop()
            return None, None, None, None
        await _save_session(context, page, site_url, email, token_store)
 
    logger.info("🎉 [headless] Session restored — handing off to crawl engine")
    return browser, context, page, token_store


# ============================================
# FRESH LOGIN
# ============================================

async def _do_fresh_login(site_url: str, email: str, password: str):
    start = time.time()

    browser, context, page, token_store = await _login_and_return(
        site_url, email, password
    )

    if browser is None:
        input("Press ENTER to exit...")
        return

    logger.info(f"⏱️ Total time: {round(time.time() - start, 2)}s")
    await _keep_open(browser, context, page, site_url, email, token_store)


# ============================================
# RESTORE SESSION
# ============================================

async def _do_restore_session(site_url: str):
    from datetime import datetime, timezone

    # Show session age for interactive visibility
    profile = await get_login_info(site_url)
    if profile:
        updated_at = profile.get("updated_at")
        if updated_at:
            age_h = (
                datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)
            ).total_seconds() / 3600
            logger.info(f"⏰ Session age: {age_h:.1f}h")

    browser, context, page, token_store = await _restore_and_return(site_url)

    if browser is None:
        return

    email = profile.get("email", "") if profile else ""
    await _keep_open(browser, context, page, site_url, email, token_store)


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
    """Restore session from MongoDB — fresh login if expired."""
    logger.info(f"📂 Loading session → {site_url}")
    _run(_do_restore_session(site_url))


def delete_session(site_url: str = "https://xebit.ai"):
    """Delete saved session from MongoDB."""
    loop = asyncio.new_event_loop()
    loop.run_until_complete(delete_login_info(site_url))
    loop.close()


def list_sessions():
    """List all saved sessions from MongoDB."""
    from datetime import datetime, timezone

    async def _list():
        sessions = await list_login_info()
        if not sessions:
            print("📭 No saved sessions")
            return
        print(f"\n📋 {len(sessions)} session(s) in '{DB_NAME}.{LOGIN_COLLECTION}':")
        for s in sessions:
            updated = s.get("updated_at")
            age_str = ""
            if updated:
                age_h   = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
                age_str = f"({age_h:.1f}h ago)"
            print(f"   → {s.get('site_url')}")
            print(f"        name     : {s.get('name', 'n/a')}")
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
print("\n📌 Commands:")
print("   fresh_login('email', 'password')               ← first-time login")
print("   fresh_login('email', 'pass', 'https://...')    ← any site")
print("   load_session()                                  ← restore xebit.ai")
print("   load_session('https://anysite.com')             ← restore any site")
print("   list_sessions()                                 ← all sessions + age")
print("   delete_session()                                ← clear xebit.ai session")
print("\n⚠️  JWT tokens expire ~24h — run fresh_login() daily")
print("🔴 Close the browser manually when done!")