"""
main.py
=======
Entry point.

Usage:
    uv run python main.py xebit          ← login / restore session (interactive)
    uv run python main.py xebit --crawl  ← login + crawl in one browser session
"""

import asyncio
import sys
from datetime import datetime, timezone

from logger import setup_logging
from database import get_login_info_by_name
from login_logic import (
    _do_fresh_login,
    _do_restore_session,
    _login_and_return,
    _restore_and_return,
)

setup_logging()

SESSION_MAX_AGE_HOURS = 20


def _is_session_stale(profile: dict) -> bool:
    has_session = bool(profile.get("playwright_state"))
    if not has_session:
        return True

    updated_at = profile.get("updated_at")
    if not updated_at:
        return True

    age_h = (
        datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)
    ).total_seconds() / 3600

    return age_h > SESSION_MAX_AGE_HOURS


async def run(site_name: str, crawl: bool = False):
    # ── 1. Look up registered credentials ────────────────────────────────────
    profile = await get_login_info_by_name(site_name)
    if not profile:
        print(f"\n❌ No site registered as '{site_name}'")
        print(f"   Add it to register_creds.py and run:  uv run python register_creds.py\n")
        sys.exit(1)

    site_url = profile["site_url"]
    email    = profile["email"]
    password = profile["password"]

    print(f"\n🌐 Site  : {site_url}")
    print(f"📧 Email : {email}")

    stale = _is_session_stale(profile)

    # ── 2. Crawl mode — one browser, login then crawl ─────────────────────────
    if crawl:
        from crawler.crawl_engine import run_crawl

        if stale:
            updated_at = profile.get("updated_at")
            reason = "no saved session" if not profile.get("playwright_state") else (
                f"session is {((datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600):.1f}h old"
            )
            print(f"🔐 Fresh login then crawl  ({reason})\n")
            browser, context, page, _ = await _login_and_return(
                site_url, email, password
            )
        else:
            updated_at = profile.get("updated_at")
            age_h = (
                datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)
            ).total_seconds() / 3600
            print(f"📂 Restoring session then crawl  (age: {age_h:.1f}h)\n")
            browser, context, page, _ = await _restore_and_return(site_url)

        if page is None:
            print("\n❌ Could not establish browser session — aborting crawl.")
            sys.exit(1)

        # Pass the already-open browser directly to run_crawl — no second login
        result = await run_crawl(
            site_name,
            browser=browser,
            context=context,
            page=page,
        )

        print(f"\n✅ Crawl complete!")
        print(f"   Pages   : {result.total_pages}")
        print(f"   New     : {result.new_pages}")
        print(f"   Updated : {result.updated_pages}")
        print(f"   Missing : {result.missing_pages}")
        print(f"   Time    : {result.duration_seconds}s")
        await browser.close()
        return

    # ── 3. Interactive mode — unchanged behaviour ─────────────────────────────
    if stale:
        updated_at = profile.get("updated_at")
        reason = "no saved session" if not profile.get("playwright_state") else (
            f"session is {((datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600):.1f}h old"
        )
        print(f"🔐 Fresh login  ({reason})\n")
        await _do_fresh_login(site_url, email, password)
    else:
        updated_at = profile.get("updated_at")
        age_h = (
            datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)
        ).total_seconds() / 3600
        print(f"📂 Restoring session  (age: {age_h:.1f}h)\n")
        await _do_restore_session(site_url)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("\n❌ Usage:  uv run python main.py <site_name> [--crawl]")
        print("   Example: uv run python main.py xebit")
        print("   Example: uv run python main.py xebit --crawl\n")
        sys.exit(1)

    site_name = sys.argv[1].strip().lower()
    crawl     = "--crawl" in sys.argv

    asyncio.run(run(site_name, crawl=crawl))