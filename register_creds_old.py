"""
register_creds.py
=================
Edit the SITES dict below with your credentials, then run:

    uv run python register_creds.py

This will upsert each entry into MongoDB (scraper.login_info).
Safe to re-run — it updates existing docs, never duplicates.
"""

import asyncio
from datetime import datetime, timezone
from login_logic import _get_db, COLLECTION, logger

# ============================================
# ✏️  EDIT THIS — add your sites + creds here
# ============================================

SITES = {
    "xebit": {
        "site_url":  "https://xebit.ai",
        "email":     "akarshit@ulai.in",
        "password":  "123456",
    },

    # Add more sites below:
    # "another_site": {
    #     "site_url":  "https://example.com",
    #     "email":     "me@example.com",
    #     "password":  "pass123",
    # },
}

# ============================================
# REGISTRATION LOGIC — do not edit below
# ============================================

async def register_all():
    db = _get_db()
    print(f"\n📋 Registering {len(SITES)} site(s) into MongoDB...\n")

    for name, config in SITES.items():
        if not all(k in config for k in ("site_url", "email", "password")):
            print(f"  ⚠️  [{name}] Missing fields — skipping (need: site_url, email, password)")
            continue

        doc = {
            "name":               name,
            "site_url":           config["site_url"],
            "email":              config["email"],
            "password":           config["password"],
            # These are populated later by fresh_login / load_session
            "playwright_state":   None,
            "intercepted_tokens": {},
            "edge_storage":       {},
            "last_url":           config["site_url"],
            "registered_at":      datetime.now(timezone.utc),
            "updated_at":         datetime.now(timezone.utc),
        }

        result = await db[COLLECTION].update_one(
            {"name": name},
            {
                # Always overwrite identity fields
                "$set": {
                    "name":          doc["name"],
                    "site_url":      doc["site_url"],
                    "email":         doc["email"],
                    "password":      doc["password"],
                    "updated_at":    doc["updated_at"],
                },
                # Only set these on first insert — don't wipe existing session data
                "$setOnInsert": {
                    "playwright_state":   None,
                    "intercepted_tokens": {},
                    "edge_storage":       {},
                    "last_url":           doc["last_url"],
                    "registered_at":      doc["registered_at"],
                },
            },
            upsert=True,
        )

        status = "✅ Inserted" if result.upserted_id else "🔄 Updated"
        print(f"  {status}  [{name}]  {config['email']}  →  {config['site_url']}")

    print(f"\n🎉 Done! Run a site with:  uv run python main.py <name>")
    print(f"   Example:               uv run python main.py xebit\n")


if __name__ == "__main__":
    asyncio.run(register_all())