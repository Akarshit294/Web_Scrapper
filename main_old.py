"""
main.py
=======
Entry point. Takes a site name (registered in register_creds.py) and:
  1. Looks up credentials from MongoDB
  2. Tries to restore the existing session
  3. Falls back to fresh login if session is missing or expired

Usage:
    uv run python main.py xebit
    uv run python main.py another_site
"""

import asyncio
import sys
from datetime import datetime, timezone

from login_logic import (
    _get_db,
    COLLECTION,
    logger,
    _do_fresh_login,
    _do_restore_session,
)

# Session is considered stale after this many hours — triggers fresh login
SESSION_MAX_AGE_HOURS = 20


async def run(site_name: str):
    db = _get_db()

    # ── 1. Fetch registered credentials ──────────────────────────────────────
    profile = await db[COLLECTION].find_one({"name": site_name})

    if not profile:
        print(f"\n❌ No site registered with name '{site_name}'")
        print(f"   Add it to register_creds.py and run:  uv run python register_creds.py\n")
        sys.exit(1)

    site_url = profile["site_url"]
    email    = profile["email"]
    password = profile["password"]

    print(f"\n🌐 Site    : {site_url}")
    print(f"📧 Email   : {email}")

    # ── 2. Decide: restore or fresh login ────────────────────────────────────
    has_session = bool(profile.get("playwright_state"))
    updated_at  = profile.get("updated_at")

    session_age_hours = None
    if updated_at:
        session_age_hours = (datetime.now(timezone.utc) - updated_at.replace(tzinfo=timezone.utc)).total_seconds() / 3600

    session_stale = (
        not has_session
        or session_age_hours is None
        or session_age_hours > SESSION_MAX_AGE_HOURS
    )

    if session_stale:
        reason = (
            "no saved session"           if not has_session else
            f"session is {session_age_hours:.1f}h old (max {SESSION_MAX_AGE_HOURS}h)"
        )
        print(f"🔐 Fresh login  ({reason})\n")
        await _do_fresh_login(site_url, email, password)
    else:
        print(f"📂 Restoring session  (age: {session_age_hours:.1f}h)\n")
        await _do_restore_session(site_url)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("\n❌ Usage:  uv run python main.py <site_name>")
        print("   Example: uv run python main.py xebit\n")
        sys.exit(1)

    site_name = sys.argv[1].strip().lower()
    asyncio.run(run(site_name))