"""
register_creds.py
=================
Edit the SITES dict below, then run:

    uv run python register_creds.py

Upserts each entry into MongoDB (scraper.login_info).
Safe to re-run — updates creds, never wipes existing session data.
"""

import asyncio
import logging
from database import upsert_login_creds

logger = logging.getLogger(__name__)

# ============================================
# ✏️  EDIT THIS
# ============================================

SITES = {
    # "xebit": {
    #     "site_url":  "https://xebit.ai",
    #     "email":     "akarshit@ulai.in",
    #     "password":  "123456",
    # },

    "orange": {
        "site_url":  "https://opensource-demo.orangehrmlive.com",
        "email":     "Admin",
        "password":  "admin123",
    },
}

# ============================================
# REGISTRATION — do not edit below
# ============================================

async def register_all():
    logger.info(f"📋 Registering {len(SITES)} site(s)...")

    for name, config in SITES.items():
        if not all(k in config for k in ("site_url", "email", "password")):
            logger.warning(f"[{name}] Missing fields — need: site_url, email, password")
            continue

        await upsert_login_creds(
            name=name,
            site_url=config["site_url"],
            email=config["email"],
            password=config["password"],
        )

    logger.info("🎉 Done! Run a site with:  uv run python main.py <name>")


if __name__ == "__main__":
    from logger import setup_logging
    setup_logging()
    asyncio.run(register_all())