"""
crawler/nav_extractor.py
========================
Given a fully loaded Playwright page, returns a complete classified list
of every interactive nav element — with all collapsibles expanded and all
lazy-loaded nav items revealed.

Does NOT crawl. Does NOT write to MongoDB. Only answers:
"What is on this page right now?"
"""

import re
import asyncio
import logging
from dataclasses import dataclass
from typing import Callable

from playwright.async_api import Page

from crawler.url_normalizer import normalize, is_navigable
from crawler.models import QueueItem

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

MAX_SETTLE_ITERATIONS = 5
SETTLE_SCROLL_WAIT_MS = 500
EXPANSION_WAIT_MS     = 1000

CANDIDATE_SELECTORS = [
    # Explicit nav roles
    "[role='navigation'] a",
    "[role='navigation'] button",
    "[role='menuitem']",
    "[role='tab']",
    # Semantic nav elements
    "nav a",
    "nav button",
    # Common sidebar patterns
    "[class*='sidebar'] a",
    "[class*='sidebar'] button",
    "[class*='menu'] a",
    "[class*='menu'] button",
    "[class*='nav'] a",
    "[class*='nav'] button",
    # Top bar / header
    "header a",
    "header button",
    # Generic fallback
    "a[href]",
    "button",
]

ACTION_KEYWORDS = {
    "save", "delete", "remove", "export", "download", "submit",
    "cancel", "confirm", "upload", "copy", "share", "logout",
    "sign out", "log out", "close", "dismiss", "reset", "clear",
    "print", "send", "apply", "approve", "reject", "archive",
}


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class NavElement:
    label:           str
    element_type:    str        # nav_link | expandable | tab | external_link
    href:            str | None
    canonical_route: str | None
    is_external:     bool
    selector:        str
    nav_path_hint:   str
    depth:           int


# ── Helpers ───────────────────────────────────────────────────────────────────

def _looks_auto_generated(id_str: str) -> bool:
    """Detect framework-generated IDs like ':r1:', 'comp-3', 'a8f3c2d1'."""
    return bool(re.match(r'^[:r]|^\w+-\d+$|^[a-f0-9]{8,}$', id_str))


def _depth_from_hint(nav_path_hint: str) -> int:
    """Primary depth signal — count '>' separators in the hint."""
    if nav_path_hint == "Page Content":
        return 0
    return nav_path_hint.count(">")


async def _compute_depth(
    element_handle,
    nav_path_hint: str,
    expanded_selectors: dict[str, int],
) -> int:
    """
    Compute element depth.
    Primary  : nav_path_hint separator count (covers nested DOM structures).
    Fallback : ancestor walk against expanded_selectors (covers sibling SPAs).
    """
    hint_depth = _depth_from_hint(nav_path_hint)
    if hint_depth > 0:
        return hint_depth

    # Fallback — only runs when hint depth is 0 for a newly appeared element
    for selector, parent_depth in expanded_selectors.items():
        try:
            escaped = selector.replace("'", "\\'")
            is_descendant = await element_handle.evaluate(
                f"el => !!el.closest('{escaped}')"
            )
            if is_descendant:
                return parent_depth + 1
        except Exception:
            continue

    return 0


async def _generate_selector(element_handle) -> str:
    """Generate the most stable CSS selector possible for this element."""

    # 1. data-testid
    try:
        testid = await element_handle.get_attribute("data-testid")
        if testid:
            return f'[data-testid="{testid}"]'
    except Exception:
        pass

    # 2. id (skip auto-generated)
    try:
        el_id = await element_handle.get_attribute("id")
        if el_id and not _looks_auto_generated(el_id):
            return f'#{el_id}'
    except Exception:
        pass

    try:
        tag = await element_handle.evaluate("el => el.tagName.toLowerCase()")
    except Exception:
        return "unknown"

    # 3. aria-label + tag
    try:
        aria = await element_handle.get_attribute("aria-label")
        if aria:
            return f'{tag}[aria-label="{aria}"]'
    except Exception:
        pass

    # 4. href (anchors only)
    try:
        href = await element_handle.get_attribute("href")
        if href and href not in ("#", "") and "javascript" not in href:
            return f'a[href="{href}"]'
    except Exception:
        pass

    # 5. nearest nav container class + tag + text
    try:
        text = (await element_handle.inner_text()).strip()[:40]
        parent_cls = await element_handle.evaluate("""
            el => {
                const nav = el.closest(
                    'nav, [class*="sidebar"], [class*="menu"], header, [role="navigation"]'
                );
                return nav ? nav.className.split(' ')[0] : null;
            }
        """)
        if text and parent_cls:
            return f'[class*="{parent_cls}"] {tag}:has-text("{text}")'
    except Exception:
        pass

    # 6. text only
    try:
        text = (await element_handle.inner_text()).strip()[:40]
        if text:
            return f'{tag}:has-text("{text}")'
    except Exception:
        pass

    # 7. nth-child (last resort)
    try:
        selector = await element_handle.evaluate("""
            el => {
                const idx = [...el.parentNode.children].indexOf(el) + 1;
                return `${el.parentNode.tagName.toLowerCase()} > `
                     + `${el.tagName.toLowerCase()}:nth-child(${idx})`;
            }
        """)
        try:
            label = (await element_handle.inner_text()).strip()[:40]
        except Exception:
            label = "unknown"
        logger.debug("[NAV_EXTRACTOR] Selector fell back to nth-child: %s", label)
        return selector
    except Exception:
        return "unknown"


async def _get_label(element_handle) -> str:
    """Extract human-readable label from element."""
    for method in (
        lambda: element_handle.inner_text(),
        lambda: element_handle.get_attribute("aria-label"),
        lambda: element_handle.get_attribute("title"),
        lambda: element_handle.get_attribute("alt"),
    ):
        try:
            val = await method()
            if val and val.strip():
                return val.strip()
        except Exception:
            continue
    return ""


async def _build_nav_path_hint(element_handle) -> str:
    """Build breadcrumb context string by walking DOM ancestors."""
    try:
        parts = await element_handle.evaluate("""
            el => {
                const parts = [];
                let node = el.parentElement;
                while (node) {
                    const role = node.getAttribute('role') || '';
                    const tag  = node.tagName.toLowerCase();
                    const cls  = node.className || '';
                    if (tag === 'nav' || role === 'navigation' ||
                        cls.includes('sidebar') || cls.includes('menu') ||
                        tag === 'header') {
                        const label = node.getAttribute('aria-label')
                                    || node.getAttribute('data-label')
                                    || node.innerText?.trim().split('\\n')[0]?.slice(0, 30);
                        if (label) parts.unshift(label.trim());
                    }
                    node = node.parentElement;
                }
                return parts;
            }
        """)
        return " > ".join(parts) if parts else "Page Content"
    except Exception:
        return "Page Content"


def _is_same_domain(href: str, base_domain: str) -> bool:
    """Return True if href resolves to the same domain."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(href if href.startswith("http") else f"https://{base_domain}{href}")
        return base_domain in (parsed.netloc or "")
    except Exception:
        return False


async def _classify(
    element_handle,
    base_domain: str,
    label: str,
) -> tuple[str, str | None, str | None, bool]:
    """
    Classify element. Returns (element_type, href, canonical_route, is_external).
    element_type may be 'action' — caller must skip those.
    """

    # 1. Action keywords
    if label.lower() in ACTION_KEYWORDS or any(kw in label.lower() for kw in ACTION_KEYWORDS):
        return "action", None, None, False

    # 2. Form inputs
    try:
        tag  = await element_handle.evaluate("el => el.tagName.toLowerCase()")
        kind = (await element_handle.get_attribute("type") or "").lower()
        if tag in ("input", "textarea", "select") or kind in ("submit", "reset", "hidden"):
            return "action", None, None, False
    except Exception:
        pass

    # 3. Anchor with meaningful href
    try:
        href = await element_handle.get_attribute("href") or ""
        href = href.strip()
        if href and href not in ("#", "") and not href.lower().startswith("javascript"):
            if not is_navigable(href):
                return "action", href, None, False
            if _is_same_domain(href, base_domain):
                canonical = normalize(href)
                return "nav_link", href, canonical, False
            else:
                return "external_link", href, None, True
    except Exception:
        pass

    # 4. Tab role
    try:
        role = (await element_handle.get_attribute("role") or "").lower()
        if role == "tab":
            return "tab", None, None, False
    except Exception:
        pass

    # 5. No href or empty/js href → expandable candidate
    try:
        href = await element_handle.get_attribute("href") or ""
        if not href or href.strip() in ("#", "javascript:void(0)", "javascript:"):
            return "expandable", None, None, False
    except Exception:
        return "expandable", None, None, False

    # 6. Inside nav container → treat as nav_link
    try:
        in_nav = await element_handle.evaluate("""
            el => !!el.closest('nav, [role="navigation"], [class*="sidebar"]')
        """)
        if in_nav:
            return "nav_link", None, None, False
    except Exception:
        pass

    # 7. Anything else → action (skip)
    return "action", None, None, False


async def _scroll_page(page: Page) -> None:
    """Scroll main window + overflow containers inside nav regions."""
    try:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass

    try:
        containers = await page.query_selector_all(
            "nav, [role='navigation'], [class*='sidebar']"
        )
        for container in containers:
            try:
                await container.evaluate("""
                    el => {
                        const walk = node => {
                            const style = window.getComputedStyle(node);
                            if (style.overflow === 'scroll' || style.overflow === 'auto' ||
                                style.overflowY === 'scroll' || style.overflowY === 'auto') {
                                node.scrollTop = node.scrollHeight;
                            }
                            for (const child of node.children) walk(child);
                        };
                        walk(el);
                    }
                """)
            except Exception:
                pass  # scroll is best-effort
    except Exception:
        pass

    await page.wait_for_timeout(SETTLE_SCROLL_WAIT_MS)


async def _expand(
    element_handle,
    selector: str,
    label: str,
    page: Page,
    base_domain: str,
    working_list: list[NavElement],
    processed_expandables: set[str],
    expanded_selectors: dict[str, int],
    engine_queue: list,
    url_before_extraction: str,
    current_depth: int,
) -> None:
    """
    Attempt to expand an expandable element.
    Handles accidental navigation and false expandables.
    """
    # Always mark as processed immediately
    processed_expandables.add(selector)

    # Safety check — re-read href in case it was lazy-set since classification
    try:
        live_href = (await element_handle.get_attribute("href") or "").strip()
        if live_href and live_href not in ("#", "javascript:", "javascript:void(0)"):
            canonical = normalize(live_href) if is_navigable(live_href) else None
            is_ext    = not _is_same_domain(live_href, base_domain)
            nav_path_hint = await _build_nav_path_hint(element_handle)
            depth     = await _compute_depth(element_handle, nav_path_hint, expanded_selectors)
            working_list.append(NavElement(
                label           = label,
                element_type    = "nav_link",
                href            = live_href,
                canonical_route = canonical,
                is_external     = is_ext,
                selector        = selector,
                nav_path_hint   = nav_path_hint,
                depth           = depth,
            ))
            return
    except Exception:
        pass

    url_before_click = page.url
    dom_count_before = await page.evaluate("document.querySelectorAll('*').length")

    logger.debug("[NAV_EXTRACTOR] Expanding: %s (%s)", label, selector)

    try:
        await element_handle.click()
    except Exception as exc:
        logger.warning("[NAV_EXTRACTOR] Expansion click raised exception for '%s': %s", label, exc)
        return

    # Wait up to EXPANSION_WAIT_MS for URL change or new DOM nodes
    try:
        await page.wait_for_function(
            f"""() => document.querySelectorAll('*').length > {dom_count_before}
                    || location.href !== {repr(url_before_click)}""",
            timeout=EXPANSION_WAIT_MS,
        )
    except Exception:
        pass  # timeout is acceptable — check state manually

    # Accidental navigation?
    if page.url != url_before_click:
        new_url = page.url
        logger.warning(
            "[NAV_EXTRACTOR] Accidental navigation → %s — going back", new_url
        )

        try:
            canonical_acc = normalize(new_url)
        except ValueError:
            canonical_acc = new_url

        engine_queue.append(QueueItem(
            url              = new_url,
            canonical        = canonical_acc,
            nav_path         = [],
            click_path       = [],
            source_url       = url_before_click,
            element_label    = label,
            element_selector = selector,
        ))

        try:
            await page.go_back()
            await page.wait_for_load_state("networkidle")
        except Exception as exc:
            logger.error(
                "[NAV_EXTRACTOR] go_back() failed after accidental nav to %s: %s",
                new_url, exc,
            )
            return

        # Reclassify as nav_link
        try:
            nav_path_hint = await _build_nav_path_hint(element_handle)
            depth         = await _compute_depth(element_handle, nav_path_hint, expanded_selectors)
        except Exception:
            nav_path_hint = "Page Content"
            depth         = current_depth

        try:
            raw_href = normalize(new_url)
        except ValueError:
            raw_href = new_url

        working_list.append(NavElement(
            label           = label,
            element_type    = "nav_link",
            href            = new_url,
            canonical_route = raw_href,
            is_external     = False,
            selector        = selector,
            nav_path_hint   = nav_path_hint,
            depth           = depth,
        ))
        return

    # DOM grew? → expansion confirmed
    dom_count_after = await page.evaluate("document.querySelectorAll('*').length")
    new_nodes       = dom_count_after - dom_count_before

    if new_nodes > 0:
        expanded_selectors[selector] = current_depth
        logger.debug(
            "[NAV_EXTRACTOR] Expansion confirmed: %s — %d new DOM nodes",
            label, new_nodes,
        )
    else:
        logger.debug("[NAV_EXTRACTOR] False expandable skipped: %s", label)


# ── Deduplication ─────────────────────────────────────────────────────────────

def _deduplicate(elements: list[NavElement]) -> list[NavElement]:
    """
    Apply deduplication rules (in order):
    1. Same canonical_route      → keep lowest depth
    2. Same selector             → keep first
    3. Same label + nav_path_hint → keep first
    4. External links by href    → keep first
    """
    seen_canonical: dict[str, NavElement] = {}
    seen_selector:  set[str]              = set()
    seen_label_hint: set[tuple]           = set()
    seen_ext_href:  set[str]              = set()
    result: list[NavElement]              = []

    # Pass 1 — canonical route dedup (keep lowest depth)
    for el in elements:
        if el.canonical_route:
            existing = seen_canonical.get(el.canonical_route)
            if existing is None or el.depth < existing.depth:
                seen_canonical[el.canonical_route] = el

    # Pass 2 — build final list respecting all rules
    for el in elements:
        # Rule 1: canonical_route — keep only the winner from pass 1
        if el.canonical_route and seen_canonical.get(el.canonical_route) is not el:
            continue

        # Rule 2: selector
        if el.selector in seen_selector:
            continue
        seen_selector.add(el.selector)

        # Rule 3: label + nav_path_hint
        key = (el.label, el.nav_path_hint)
        if key in seen_label_hint:
            continue
        seen_label_hint.add(key)

        # Rule 4: external links by href
        if el.is_external:
            if el.href in seen_ext_href:
                continue
            seen_ext_href.add(el.href or "")

        result.append(el)

    return result


# ── Public API ────────────────────────────────────────────────────────────────

async def extract(
    page: Page,
    base_domain: str,
    url_normalizer: Callable,
    engine_queue: list,
) -> list[NavElement]:
    """
    Extract all interactive nav elements from the current page.

    Parameters
    ----------
    page           : Fully loaded Playwright page.
    base_domain    : e.g. "xebit.ai" — used for scope checks.
    url_normalizer : normalize() from url_normalizer.py (passed in for testability).
    engine_queue   : Crawl engine's BFS queue — accidental nav URLs are appended here.

    Returns
    -------
    Deduplicated list of NavElement objects.
    """
    current_url = page.url
    logger.info("[NAV_EXTRACTOR] Starting extraction on %s", current_url)

    working_list:         list[NavElement]  = []
    processed_expandables: set[str]         = set()
    expanded_selectors:   dict[str, int]    = {}

    prev_count = -1

    for iteration in range(MAX_SETTLE_ITERATIONS):

        # ── 1. SCROLL ──────────────────────────────────────────────────────
        await _scroll_page(page)

        # ── 2. EXTRACT ─────────────────────────────────────────────────────
        # Collect all candidates, deduplicated by JS identity
        seen_node_ids: set[int] = set()
        candidates = []

        for css in CANDIDATE_SELECTORS:
            try:
                handles = await page.query_selector_all(css)
            except Exception:
                continue

            for handle in handles:
                try:
                    node_id = await handle.evaluate("el => { if (!el.__neid) el.__neid = ++window.__neidCtr || (window.__neidCtr=1); return el.__neid; }")
                    if node_id in seen_node_ids:
                        continue
                    seen_node_ids.add(node_id)
                    candidates.append(handle)
                except Exception:
                    continue

        for handle in candidates:
            try:
                label = await _get_label(handle)

                selector = await _generate_selector(handle)

                # Skip already-processed expandables
                if selector in processed_expandables:
                    continue

                element_type, href, canonical_route, is_external = await _classify(
                    handle, base_domain, label
                )

                # Skip actions
                if element_type == "action":
                    continue

                nav_path_hint = await _build_nav_path_hint(handle)
                depth         = await _compute_depth(handle, nav_path_hint, expanded_selectors)

                if element_type == "expandable":
                    await _expand(
                        element_handle         = handle,
                        selector               = selector,
                        label                  = label,
                        page                   = page,
                        base_domain            = base_domain,
                        working_list           = working_list,
                        processed_expandables  = processed_expandables,
                        expanded_selectors     = expanded_selectors,
                        engine_queue           = engine_queue,
                        url_before_extraction  = current_url,
                        current_depth          = depth,
                    )
                else:
                    working_list.append(NavElement(
                        label           = label,
                        element_type    = element_type,
                        href            = href,
                        canonical_route = canonical_route,
                        is_external     = is_external,
                        selector        = selector,
                        nav_path_hint   = nav_path_hint,
                        depth           = depth,
                    ))

            except Exception as exc:
                try:
                    label_for_log = await handle.inner_text()
                except Exception:
                    label_for_log = "unknown"
                logger.warning(
                    "[NAV_EXTRACTOR] Stale element skipped: %s — %s",
                    label_for_log.strip()[:40], exc,
                )
                continue

        # ── 3. COMPARE ─────────────────────────────────────────────────────
        current_count = len(working_list)
        new_elements  = current_count - max(prev_count, 0)
        logger.info(
            "[NAV_EXTRACTOR] Settle loop iteration %d — %d new elements",
            iteration, new_elements,
        )

        if current_count == prev_count:
            break   # settled

        prev_count = current_count

        if iteration == MAX_SETTLE_ITERATIONS - 1:
            logger.warning(
                "[NAV_EXTRACTOR] Settle loop hit max %d iterations on %s",
                MAX_SETTLE_ITERATIONS, current_url,
            )
    else:
        # Loop completed without break — already logged above
        pass

    result = _deduplicate(working_list)

    logger.info(
        "[NAV_EXTRACTOR] Extraction complete — %d elements in %d iteration(s)",
        len(result), iteration + 1,
    )

    return result