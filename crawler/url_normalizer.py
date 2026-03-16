"""
crawler/url_normalizer.py
=========================
Pure utility module. No I/O. No side effects. No external dependencies.

Takes any raw URL or path string and returns a canonical route —
a clean, normalised path string used as a unique page identifier
in the visited set and MongoDB.
"""

import re
import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

_NON_NAVIGABLE_SCHEMES = ("javascript:", "mailto:", "tel:", "data:")

# Strict patterns — provably dynamic
_RE_INTEGER   = re.compile(r"^\d+$")
_RE_UUID_DASH = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_RE_UUID_BARE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
_RE_MONGO_ID  = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)   # MongoDB ObjectId

# Heuristic patterns — probably dynamic
_RE_DIGIT_HYBRID = re.compile(r"^[a-z0-9]+[-_][a-z0-9]*\d[a-z0-9]*[-_]?.*$", re.IGNORECASE)
_RE_YEAR         = re.compile(r"^(19|20)\d{2}$")
_RE_ISO_DATE     = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_HUMAN_DATE   = re.compile(r"^[a-z]{3,9}-\d{4}$", re.IGNORECASE)   # jan-2024

_MONTH_NAMES = {
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
}

_HEURISTIC_LOGGED = False   # log once per process lifetime

# ── Internal helpers ──────────────────────────────────────────────────────────

def _strip_host(url: str) -> str:
    """Extract path component from a full URL; return path strings unchanged."""
    # Protocol-relative  //host/path
    if url.startswith("//"):
        url = "https:" + url

    parsed = urlparse(url)

    # urlparse puts everything in path when there's no scheme
    if parsed.scheme in ("http", "https", ""):
        path = parsed.path or "/"
        return path if path else "/"

    return parsed.path or "/"


def _normalize_index(path: str) -> str:
    """Collapse /index, /index.html, /index.htm from the final segment."""
    parts = path.rstrip("/").split("/")
    if parts and re.match(r"^index(\.html?)?$", parts[-1], re.IGNORECASE):
        parts = parts[:-1]

    result = "/".join(parts)
    return result if result else "/"


def _normalize_segment_strict(segment: str) -> str:
    """Replace provably-dynamic segments with {id}."""
    if _RE_INTEGER.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (integer)", segment)
        return "{id}"
    if _RE_UUID_DASH.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (uuid-dash)", segment)
        return "{id}"
    if _RE_UUID_BARE.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (uuid-bare)", segment)
        return "{id}"
    if _RE_MONGO_ID.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (mongo-id)", segment)
        return "{id}"
    return segment


def _normalize_segment_heuristic(segment: str) -> str:
    """Extend strict replacement with slug / date / long-segment patterns."""
    # Run strict first
    replaced = _normalize_segment_strict(segment)
    if replaced == "{id}":
        return "{id}"

    # Year (4-digit 19xx / 20xx)
    if _RE_YEAR.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (year)", segment)
        return "{id}"

    # ISO date  2024-01-15
    if _RE_ISO_DATE.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (iso-date)", segment)
        return "{id}"

    # Human date  jan-2024
    if _RE_HUMAN_DATE.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (human-date)", segment)
        return "{id}"

    # Bare month name  january / jan
    if segment.lower() in _MONTH_NAMES:
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (month-name)", segment)
        return "{id}"

    # Very long segment (> 40 chars) — likely a hash or token
    if len(segment) > 40:
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (long segment)", segment)
        return "{id}"

    # Digit-hybrid slug: contains digits mixed with hyphens/underscores
    if _RE_DIGIT_HYBRID.match(segment):
        logger.debug("[URL_NORMALIZER] Segment '%s' → {id}  (digit-hybrid slug)", segment)
        return "{id}"

    return segment


# ── Public API ────────────────────────────────────────────────────────────────

def normalize(url: str, heuristic: bool = False) -> str:
    """
    Return a canonical route string for any URL or path.

    Parameters
    ----------
    url       : Raw URL, protocol-relative URL, absolute path, or relative path.
    heuristic : If True, also replaces slug/date/long-segment patterns with {id}.

    Returns
    -------
    A clean absolute path starting with '/'.

    Raises
    ------
    ValueError  – empty input or non-navigable scheme.
    """
    # ── Step 1: Reject invalid inputs ────────────────────────────────────────
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Empty URL")

    lower = url.strip().lower()
    for scheme in _NON_NAVIGABLE_SCHEMES:
        if lower.startswith(scheme):
            raise ValueError(f"Non-navigable URL: {url}")

    # Log heuristic mode once
    global _HEURISTIC_LOGGED
    if heuristic and not _HEURISTIC_LOGGED:
        logger.debug("[URL_NORMALIZER] Heuristic mode active")
        _HEURISTIC_LOGGED = True

    # ── Step 2: Strip protocol and host ──────────────────────────────────────
    try:
        path = _strip_host(url.strip())
    except Exception:
        # Malformed URL — best-effort: strip query/hash manually
        logger.warning("[URL_NORMALIZER] Malformed URL, best-effort fallback: %s", url)
        path = url.strip().split("?")[0].split("#")[0]

    # ── Step 3 & 4: Strip query string and hash (urlparse already did this,
    #               but guard for the best-effort path above) ─────────────────
    path = path.split("?")[0].split("#")[0]

    # Ensure leading slash; handle relative paths
    if not path.startswith("/"):
        path = "/" + path

    # ── Step 5: Normalize index routes ───────────────────────────────────────
    path = _normalize_index(path)

    # ── Step 6: Normalize trailing slash (preserve root "/") ─────────────────
    if path != "/":
        path = path.rstrip("/")

    # ── Step 7: Segment normalisation ────────────────────────────────────────
    normalizer = _normalize_segment_heuristic if heuristic else _normalize_segment_strict

    segments  = path.split("/")   # first element is "" (before leading slash)
    segments  = ["" if i == 0 else normalizer(s) for i, s in enumerate(segments)]
    path      = "/".join(segments)

    return path if path else "/"


def is_same_route(url_a: str, url_b: str, heuristic: bool = False) -> bool:
    """
    Return True if two URLs normalise to the same canonical route.
    Convenience wrapper around normalize().
    """
    return normalize(url_a, heuristic=heuristic) == normalize(url_b, heuristic=heuristic)


def is_navigable(url: str) -> bool:
    """
    Return True if the URL is something a browser can navigate to.
    Returns False for javascript:, mailto:, tel:, data:, and bare fragments.
    """
    if not isinstance(url, str) or not url.strip():
        return False

    stripped = url.strip()

    # Bare fragment
    if stripped.startswith("#"):
        return False

    lower = stripped.lower()
    for scheme in _NON_NAVIGABLE_SCHEMES:
        if lower.startswith(scheme):
            return False

    return True