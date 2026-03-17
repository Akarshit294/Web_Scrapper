"""
database.py
===========
Central MongoDB client and all collection operations.
Every other file imports from here — nothing else touches MongoDB directly.

Collections:
    login_info  — browser sessions and credentials per site
    site_maps   — crawl results per site
"""

import os
import logging
from typing import Optional, Dict, Any
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ============================================
# CONFIG
# ============================================
MONGO_URI  = os.getenv("MONGO_URI", "mongodb://localhost:27017")
DB_NAME    = os.getenv("DB_NAME", "scraper")

LOGIN_COLLECTION   = "login_info"
SITEMAP_COLLECTION = "site_maps"

# ============================================
# CLIENT — module-level singleton
# ============================================
_client = AsyncIOMotorClient(MONGO_URI)

def _get_db():
    return _client[DB_NAME]

# ============================================
# login_info — session + credentials
# ============================================

async def get_login_info(site_url: str) -> Optional[Dict]:
    """Retrieve saved login profile for a site (keyed by site_url)."""
    db = _get_db()
    return await db[LOGIN_COLLECTION].find_one({"site_url": site_url})


async def get_login_info_by_name(name: str) -> Optional[Dict]:
    """Retrieve saved login profile by registered site name."""
    db = _get_db()
    return await db[LOGIN_COLLECTION].find_one({"name": name})


async def save_login_info(
    site_url: str,
    email: str,
    playwright_state: Dict[str, Any],
    intercepted_tokens: Dict[str, Any] = None,
    edge_storage: Dict[str, Any] = None,
    last_url: str = None,
) -> str:
    """Upsert full browser session profile, keyed by site_url."""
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

    result = await db[LOGIN_COLLECTION].update_one(
        {"site_url": site_url},
        {"$set": doc},
        upsert=True,
    )

    logger.info(f"💾 Login info saved: {site_url}")

    if result.upserted_id:
        return str(result.upserted_id)
    existing = await db[LOGIN_COLLECTION].find_one({"site_url": site_url})
    return str(existing["_id"])


async def upsert_login_creds(
    name: str,
    site_url: str,
    email: str,
    password: str,
) -> str:
    """
    Register or update credentials for a site.
    Called by register_creds.py.
    Uses $setOnInsert to never overwrite existing session data.
    """
    db  = _get_db()
    now = datetime.now(timezone.utc)

    result = await db[LOGIN_COLLECTION].update_one(
        {"name": name},
        {
            "$set": {
                "name":       name,
                "site_url":   site_url,
                "email":      email,
                "password":   password,
                "updated_at": now,
            },
            "$setOnInsert": {
                "playwright_state":   None,
                "intercepted_tokens": {},
                "edge_storage":       {},
                "last_url":           site_url,
                "registered_at":      now,
            },
        },
        upsert=True,
    )

    status = "Inserted" if result.upserted_id else "Updated"
    logger.info(f"✅ {status} creds: [{name}] {email} → {site_url}")

    if result.upserted_id:
        return str(result.upserted_id)
    existing = await db[LOGIN_COLLECTION].find_one({"name": name})
    return str(existing["_id"])


async def delete_login_info(site_url: str) -> bool:
    """Delete a saved login profile by site_url."""
    db = _get_db()
    result = await db[LOGIN_COLLECTION].delete_one({"site_url": site_url})
    if result.deleted_count > 0:
        logger.info(f"🗑️ Login info deleted: {site_url}")
        return True
    logger.warning(f"⚠️ No login info found: {site_url}")
    return False


async def list_login_info() -> list:
    """Return all saved login profiles (metadata only)."""
    db = _get_db()
    cursor = db[LOGIN_COLLECTION].find(
        {}, {"site_url": 1, "name": 1, "email": 1, "last_url": 1, "updated_at": 1}
    )
    return await cursor.to_list(length=None)


# ============================================
# site_maps — crawl results
# ============================================

async def get_site_map(site_name: str) -> Optional[Dict]:
    """Fetch existing site map document for a site."""
    db = _get_db()
    return await db[SITEMAP_COLLECTION].find_one({"site_name": site_name})


async def upsert_site_map(site_name: str, site_url: str, fields: dict):
    """Update top-level fields on the site map document."""
    db = _get_db()
    await db[SITEMAP_COLLECTION].update_one(
        {"site_name": site_name},
        {"$set": {"site_name": site_name, "site_url": site_url, **fields}},
        upsert=True,
    )
    logger.debug(f"[DB] site_map updated: {site_name} — {list(fields.keys())}")


async def append_page_to_site_map(site_name: str, page_doc: dict):
    """
    Append a single page doc to the pages array.
    Uses $push — incremental write, safe if crawl crashes midway.
    """
    db = _get_db()
    await db[SITEMAP_COLLECTION].update_one(
        {"site_name": site_name},
        {"$push": {"pages": page_doc}},
    )
    logger.debug(f"[DB] Page appended: {page_doc.get('canonical_route')}")


async def mark_pages_missing(site_name: str, canonicals: set):
    """Mark pages not found in latest crawl as status: missing."""
    db = _get_db()
    await db[SITEMAP_COLLECTION].update_one(
        {"site_name": site_name},
        {"$set": {"pages.$[p].status": "missing"}},
        array_filters=[{"p.canonical_route": {"$in": list(canonicals)}}],
    )
    logger.info(f"[DB] Marked {len(canonicals)} pages missing: {site_name}")


async def get_first_seen(previous_doc: Optional[Dict], canonical: str) -> datetime:
    """
    Look up first_seen_at from previous crawl for a canonical route.
    Returns now() if not found.
    """
    if not previous_doc:
        return datetime.now(timezone.utc)
    for page in previous_doc.get("pages", []):
        if page.get("canonical_route") == canonical:
            return page.get("first_seen_at", datetime.now(timezone.utc))
    return datetime.now(timezone.utc)


async def append_token_usage(
    site_name:       str,
    canonical_route: str,
    usage:           dict,
) -> None:
    """
    Append one token_usage record to the matching page subdocument.

    Append-only — calling this N times across N crawl runs produces an
    array of N records, preserving full cost history per page per crawl run.

    Uses $push with the positional $ operator — only the target page's
    token_usage array is modified, no other fields are touched.

    Parameters
    ----------
    site_name       : e.g. "xebit"
    canonical_route : e.g. "/dashboard/agents"
    usage           : dict from TokenCollector.to_dict()
    """
    db = _get_db()   # ← consistent with every other function in this file
    await db[SITEMAP_COLLECTION].update_one(
        {
            "site_name":             site_name,
            "pages.canonical_route": canonical_route,
        },
        {
            "$push": {
                "pages.$.token_usage": usage,
            }
        },
    )
    logger.debug(
        "[DB] token_usage appended: %s / %s (calls=%d, cost=$%.6f)",
        site_name, canonical_route,
        usage.get("call_count", 0),
        usage.get("total_cost_usd", 0.0),
    )