"""
crawler/nav_extractor.py
========================
Stack-based nav extraction. Models the page as a layered state:

    [base page] → [overlay_1] → [overlay_2] → ...

Each level owns its pending work queue and its explored set.
After any accidental navigation, state is fully restored by replaying the
trigger selectors stored on each OverlayLevel.

Framework-agnostic — overlay detection uses semantic/structural signals
(role=dialog, aria-modal, React portals) rather than class-name matching.

Public API is unchanged:
    await extract(page, base_domain, url_normalizer, engine_queue) → list[NavElement]
"""

import re
import logging
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from playwright.async_api import Page

from crawler.url_normalizer import normalize, is_navigable
from crawler.models import QueueItem

logger = logging.getLogger(__name__)


# ── Constants ─────────────────────────────────────────────────────────────────

# Wait after every click before classifying the result.
# Split into a fast URL check (200 ms) + full DOM settle remainder.
CLICK_SETTLE_MS   = 600
OVERLAY_SETTLE_MS = 400   # wait after overlay open / close / restore step
SCROLL_WAIT_MS    = 400   # wait after scrolling nav containers
MAX_ELEMENTS      = 200   # safety cap per level — avoids runaway pages

CANDIDATE_SELECTORS = [
    # Explicit nav roles
    "[role='navigation'] a",
    "[role='navigation'] button",
    "[role='menuitem']",
    "[role='tab']",
    # Semantic nav
    "nav a",
    "nav button",
    # Common sidebar / menu patterns — a/button first (stable), then divs
    "[class*='sidebar'] a",
    "[class*='sidebar'] button",
    "[class*='menu'] a",
    "[class*='menu'] button",
    "[class*='nav'] a",
    "[class*='nav'] button",
    # Top bar / header
    "header a",
    "header button",
    # Chakra / MUI / Tailwind apps that use styled divs/spans as nav items.
    # Only included when cursor:pointer confirms they are intentionally clickable.
    # Scoped tightly to known nav containers to avoid picking up page content divs.
    "[class*='sidebar'] div[class]",
    "[class*='sidebar'] span[class]",
    "[class*='menu'] div[class]",
    "[class*='menu'] span[class]",
    "nav div[class]",
    "nav span[class]",
    "[role='navigation'] div[class]",
    # Generic fallback
    "a[href]",
    "button",
    # Broad div/span scan — catches CSS-in-JS apps (Chakra, MUI, Tailwind) where
    # the sidebar container has no semantic class name at all.
    # cursor:pointer gate in _collect_pending prevents layout divs from passing through.
    "div[class]",
    "span[class]",
]

# Labels that indicate UI actions — these never navigate.
# Keep conservative: overly broad keywords miss real nav links ("View Billing").
ACTION_KEYWORDS = {
    "save", "delete", "remove", "export", "download", "submit",
    "cancel", "confirm", "upload", "copy", "share", "logout",
    "sign out", "log out", "close", "dismiss", "reset", "clear",
    "print", "send", "apply", "approve", "reject", "archive",
    "create", "new", "add",
}


# ── Internal data structures ──────────────────────────────────────────────────

class ClickResult(Enum):
    NAVIGATED      = "navigated"
    OVERLAY_OPENED = "overlay_opened"
    OVERLAY_CLOSED = "overlay_closed"
    DOM_EXPANDED   = "dom_expanded"
    NOTHING        = "nothing"


@dataclass
class PageSnapshot:
    """Lightweight fingerprint of page state — taken before every click."""
    url:           str
    dom_count:     int
    overlay_count: int


@dataclass
class PendingElement:
    """
    Re-queryable descriptor for one element to process.
    No live Playwright handles stored — safe across DOM mutations and navigations.
    """
    selector:        str
    label:           str
    classification:  str         # nav_link | expandable | tab | external_link
    href:            str | None
    canonical_route: str | None
    is_external:     bool
    nav_path_hint:   str
    depth:           int


@dataclass
class OverlayLevel:
    """One level of the page-state stack."""
    trigger_selector:      str         # selector that opened this level ("" = base page)
    trigger_label:         str         # human label for logging
    overlay_root_selector: str         # scope queries to this container ("" = full page)
    explored:              set[str]    = field(default_factory=set)
    pending:               deque       = field(default_factory=deque)   # deque[PendingElement]


# ── Public return type ────────────────────────────────────────────────────────

@dataclass
class NavElement:
    label:           str
    element_type:    str         # nav_link | expandable | tab | external_link
    href:            str | None
    canonical_route: str | None
    is_external:     bool
    selector:        str
    nav_path_hint:   str
    depth:           int


# ── Selector / label helpers ──────────────────────────────────────────────────

def _looks_auto_generated(id_str: str) -> bool:
    """Detect framework-generated IDs like ':r1:', 'comp-3', 'a8f3c2d1'."""
    return bool(re.match(r'^[:r]|^\w+-\d+$|^[a-f0-9]{8,}$', id_str))


def _depth_from_hint(nav_path_hint: str) -> int:
    if nav_path_hint == "Page Content":
        return 0
    return nav_path_hint.count(">")


async def _get_label(handle) -> str:
    """Extract the most human-readable label from an element."""
    for method in (
        lambda: handle.inner_text(),
        lambda: handle.get_attribute("aria-label"),
        lambda: handle.get_attribute("title"),
        lambda: handle.get_attribute("alt"),
    ):
        try:
            val = await method()
            if val and val.strip():
                return val.strip()
        except Exception:
            continue
    return ""


async def _generate_selector(element_handle) -> str:
    """
    Generate the most stable CSS selector for this element.
    Priority: data-testid → id → aria-label → href → nav-container+text → text → nth-child.
    """
    try:
        testid = await element_handle.get_attribute("data-testid")
        if testid:
            return f'[data-testid="{testid}"]'
    except Exception:
        pass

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

    try:
        aria = await element_handle.get_attribute("aria-label")
        if aria:
            return f'{tag}[aria-label="{aria}"]'
    except Exception:
        pass

    try:
        href = await element_handle.get_attribute("href")
        if href and href not in ("#", "") and "javascript" not in href:
            return f'a[href="{href}"]'
    except Exception:
        pass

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

    try:
        text = (await element_handle.inner_text()).strip()[:40]
        if text:
            return f'{tag}:has-text("{text}")'
    except Exception:
        pass

    # Last resort: nth-child (least stable — logged explicitly)
    try:
        selector = await element_handle.evaluate("""
            el => {
                const idx = [...el.parentNode.children].indexOf(el) + 1;
                return `${el.parentNode.tagName.toLowerCase()} > `
                     + `${el.tagName.toLowerCase()}:nth-child(${idx})`;
            }
        """)
        label = ""
        try:
            label = (await element_handle.inner_text()).strip()[:40]
        except Exception:
            pass
        logger.debug("[NAV_EXTRACTOR] Selector fell back to nth-child: %s", label)
        return selector
    except Exception:
        return "unknown"


async def _build_nav_path_hint(element_handle) -> str:
    """Build a breadcrumb context string by walking DOM ancestors."""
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
    try:
        from urllib.parse import urlparse
        parsed = urlparse(
            href if href.startswith("http") else f"https://{base_domain}{href}"
        )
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
    lower_label = label.lower()
    if lower_label in ACTION_KEYWORDS or any(kw in lower_label for kw in ACTION_KEYWORDS):
        return "action", None, None, False

    # 2. Table cell elements — buttons/links inside <td> or <th> are row actions
    #    (edit/delete/view buttons in data tables), never navigation targets.
    try:
        in_table_cell = await element_handle.evaluate(
            "el => !!el.closest('td, th')"
        )
        if in_table_cell:
            return "action", None, None, False
    except Exception:
        pass

    # 3. Form inputs
    try:
        tag  = await element_handle.evaluate("el => el.tagName.toLowerCase()")
        kind = (await element_handle.get_attribute("type") or "").lower()
        if tag in ("input", "textarea", "select") or kind in ("submit", "reset", "hidden"):
            return "action", None, None, False
    except Exception:
        pass

    # 4. Anchor with meaningful href
    try:
        href = (await element_handle.get_attribute("href") or "").strip()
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

    # 5. No href / js href → expandable candidate
    try:
        href = (await element_handle.get_attribute("href") or "").strip()
        if not href or href in ("#", "javascript:void(0)", "javascript:"):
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

    return "action", None, None, False


# ── Scroll ────────────────────────────────────────────────────────────────────

async def _scroll_page(page: Page) -> None:
    """Scroll main window and any overflow nav containers to reveal lazy items."""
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
                            const s = window.getComputedStyle(node);
                            if (s.overflow === 'scroll' || s.overflow === 'auto' ||
                                s.overflowY === 'scroll' || s.overflowY === 'auto') {
                                node.scrollTop = node.scrollHeight;
                            }
                            for (const child of node.children) walk(child);
                        };
                        walk(el);
                    }
                """)
            except Exception:
                pass
    except Exception:
        pass
    await page.wait_for_timeout(SCROLL_WAIT_MS)


# ── Page state snapshot ───────────────────────────────────────────────────────

async def _snapshot_page(page: Page) -> PageSnapshot:
    """
    Capture a lightweight fingerprint of the current page state.
    Overlay detection is framework-agnostic — uses three independent signals:

    Signal 1  role=dialog / role=alertdialog   (ARIA semantic)
    Signal 2  aria-modal=true                  (ARIA spec)
    Signal 3  React/Vue portals                (direct body child, position:fixed,
                                                z-index > 100, contains interactives)

    Each element is counted at most once (WeakSet dedup).
    """
    try:
        data = await page.evaluate("""
            () => {
                let overlayCount = 0;
                const seen = new WeakSet();

                // Signal 1: semantic dialog roles
                document.querySelectorAll('[role="dialog"], [role="alertdialog"]')
                    .forEach(el => {
                        if (seen.has(el)) return;
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' &&
                            s.visibility !== 'hidden' &&
                            s.opacity !== '0') {
                            seen.add(el);
                            overlayCount++;
                        }
                    });

                // Signal 2: aria-modal
                document.querySelectorAll('[aria-modal="true"]').forEach(el => {
                    if (seen.has(el)) return;
                    const s = window.getComputedStyle(el);
                    if (s.display !== 'none' && s.visibility !== 'hidden') {
                        seen.add(el);
                        overlayCount++;
                    }
                });

                // Signal 3: portals — direct body children,
                //           position:fixed, z-index > 100, interactive content
                [...document.body.children].forEach(el => {
                    if (seen.has(el)) return;
                    const s = window.getComputedStyle(el);
                    const z = parseInt(s.zIndex) || 0;
                    if (s.position === 'fixed' && z > 100) {
                        const hasInteractive = el.querySelector(
                            'button, a, input, [role="button"], [tabindex]'
                        );
                        if (hasInteractive) {
                            seen.add(el);
                            overlayCount++;
                        }
                    }
                });

                return {
                    url:          location.href,
                    domCount:     document.querySelectorAll('*').length,
                    overlayCount: overlayCount,
                };
            }
        """)
        return PageSnapshot(
            url           = data["url"],
            dom_count     = data["domCount"],
            overlay_count = data["overlayCount"],
        )
    except Exception:
        return PageSnapshot(url=page.url, dom_count=0, overlay_count=0)


# ── Overlay root detection ────────────────────────────────────────────────────

async def _find_overlay_root_selector(page: Page) -> str:
    """
    Return a stable CSS selector for the topmost visible overlay container.
    Used to scope element queries to inside the overlay.
    Returns "" if detection fails (safe fallback — queries scope to full page).
    """
    try:
        selector = await page.evaluate("""
            () => {
                const stableSelector = el => {
                    if (el.id && !/^[:r]|\\w+-\\d+$|[a-f0-9]{8,}/.test(el.id))
                        return `#${el.id}`;
                    const aria = el.getAttribute('aria-label');
                    if (aria) return `[aria-label="${aria}"]`;
                    const testid = el.getAttribute('data-testid');
                    if (testid) return `[data-testid="${testid}"]`;
                    const role = el.getAttribute('role');
                    if (role === 'dialog' || role === 'alertdialog')
                        return `[role="${role}"]`;
                    if (el.getAttribute('aria-modal') === 'true')
                        return '[aria-modal="true"]';
                    // Class-based last resort
                    const cls = [...(el.classList || [])].find(c => c.length > 3);
                    if (cls) return `[class*="${cls}"]`;
                    return null;
                };

                // Check role=dialog — reverse so last DOM element = topmost
                const dialogs = [...document.querySelectorAll(
                    '[role="dialog"], [role="alertdialog"], [aria-modal="true"]'
                )].reverse();
                for (const d of dialogs) {
                    const s = window.getComputedStyle(d);
                    if (s.display !== 'none' &&
                        s.visibility !== 'hidden' &&
                        s.opacity !== '0') {
                        const sel = stableSelector(d);
                        if (sel) return sel;
                    }
                }

                // Fallback: portal body children with high z-index
                const bodyKids = [...document.body.children].reverse();
                for (const el of bodyKids) {
                    const s = window.getComputedStyle(el);
                    const z = parseInt(s.zIndex) || 0;
                    if (s.position === 'fixed' && z > 100) {
                        const hasInteractive = el.querySelector('button, a, input');
                        if (hasInteractive) {
                            const sel = stableSelector(el);
                            if (sel) return sel;
                        }
                    }
                }
                return null;
            }
        """)
        return selector or ""
    except Exception:
        return ""


# ── Interactability check ─────────────────────────────────────────────────────

async def _is_interactable(handle, page: Page) -> bool:
    """
    Returns True only if the element is:
    - attached to the DOM
    - visible (not display:none, visibility:hidden, opacity:0)
    - not pointer-events:none
    - not disabled or aria-disabled
    - topmost at its own centre point (elementFromPoint)

    The elementFromPoint check is the key guard: it catches elements that are
    visually present but covered by an overlay, modal, or any other layer.
    """
    try:
        return await handle.evaluate("""
            el => {
                if (!document.contains(el)) return false;

                const s = window.getComputedStyle(el);
                if (s.display === 'none' ||
                    s.visibility === 'hidden' ||
                    s.opacity === '0') return false;
                if (s.pointerEvents === 'none') return false;
                if (el.disabled ||
                    el.getAttribute('aria-disabled') === 'true') return false;

                // Scroll into view so getBoundingClientRect is accurate
                el.scrollIntoView({ block: 'nearest', inline: 'nearest' });

                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) return false;

                // Clamp centre point to viewport bounds
                const cx = Math.max(1, Math.min(
                    rect.left + rect.width  / 2, window.innerWidth  - 1
                ));
                const cy = Math.max(1, Math.min(
                    rect.top  + rect.height / 2, window.innerHeight - 1
                ));

                const top = document.elementFromPoint(cx, cy);
                if (!top) return false;
                return top === el || el.contains(top);
            }
        """)
    except Exception:
        return False


# ── Click-result classifier ───────────────────────────────────────────────────

async def _classify_click_result(
    page: Page,
    pre: PageSnapshot,
) -> ClickResult:
    """
    Classify the observable effect of a click by comparing pre/post snapshots.

    Navigation detection uses framenavigated events rather than polling
    page.url — this catches transient redirects (login bounce, auth guard)
    that complete within a fixed timeout window and would otherwise be missed.

    Timeline
    --------
    0 ms    : click already fired by caller
    0–600 ms: listen for any main-frame navigation event
    600 ms  : take post-snapshot and compare overlay + DOM counts
    """
    # Collect all main-frame URLs navigated to during the settle window.
    # A list rather than a single value because some SPAs do login→redirect
    # in two hops; we want to know if *any* navigation happened.
    navigated_urls: list[str] = []

    def _on_frame_navigated(frame) -> None:
        if frame == page.main_frame:
            navigated_urls.append(frame.url)

    page.on("framenavigated", _on_frame_navigated)
    try:
        await page.wait_for_timeout(CLICK_SETTLE_MS)
    finally:
        page.remove_listener("framenavigated", _on_frame_navigated)

    # Any navigation that landed somewhere different from where we started?
    final_url = navigated_urls[-1] if navigated_urls else page.url
    if final_url != pre.url:
        return ClickResult.NAVIGATED

    try:
        post = await _snapshot_page(page)
    except Exception:
        return ClickResult.NOTHING

    if post.overlay_count > pre.overlay_count:
        return ClickResult.OVERLAY_OPENED

    if post.overlay_count < pre.overlay_count:
        return ClickResult.OVERLAY_CLOSED

    # DOM grew meaningfully — threshold of 3 filters animation/attribute noise
    if post.dom_count > pre.dom_count + 3:
        return ClickResult.DOM_EXPANDED

    return ClickResult.NOTHING


# ── Overlay close cascade ─────────────────────────────────────────────────────

async def _close_overlay(page: Page, overlay_root_selector: str) -> bool:
    """
    Try to close the current overlay using a cascade of methods,
    verifying closure after each attempt.

    Tries: Escape key → close button inside overlay → backdrop click.
    Returns True when overlay_count drops (verified), False if all methods fail.
    """
    pre = await _snapshot_page(page)

    # ── 1. Escape key ──────────────────────────────────────────────────────
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(OVERLAY_SETTLE_MS)
    post = await _snapshot_page(page)
    if post.overlay_count < pre.overlay_count:
        logger.debug("[NAV_EXTRACTOR] Overlay closed via Escape")
        return True

    # ── 2. Explicit close button inside the overlay ────────────────────────
    root = overlay_root_selector or "body"
    close_patterns = [
        f'{root} button[aria-label*="close" i]',
        f'{root} button[aria-label*="dismiss" i]',
        f'{root} [class*="close-button"]',
        f'{root} [class*="closeButton"]',
        f'{root} button:has-text("×")',
        f'{root} button:has-text("✕")',
        f'{root} button:has-text("✗")',
    ]
    for sel in close_patterns:
        try:
            btn = page.locator(sel).first
            if await btn.is_visible(timeout=300):
                await btn.click()
                await page.wait_for_timeout(OVERLAY_SETTLE_MS)
                post = await _snapshot_page(page)
                if post.overlay_count < pre.overlay_count:
                    logger.debug(
                        "[NAV_EXTRACTOR] Overlay closed via close button: %s", sel
                    )
                    return True
        except Exception:
            continue

    # ── 3. Click the backdrop / scrim ──────────────────────────────────────
    backdrop_selectors = [
        '[class*="backdrop"]',
        '[class*="overlay-bg"]',
        '[class*="scrim"]',
        '[class*="mask"]',
        '[data-overlay-backdrop]',
    ]
    for sel in backdrop_selectors:
        try:
            backdrop = page.locator(sel).first
            if await backdrop.is_visible(timeout=300):
                await backdrop.click()
                await page.wait_for_timeout(OVERLAY_SETTLE_MS)
                post = await _snapshot_page(page)
                if post.overlay_count < pre.overlay_count:
                    logger.debug(
                        "[NAV_EXTRACTOR] Overlay closed via backdrop: %s", sel
                    )
                    return True
        except Exception:
            continue

    logger.warning(
        "[NAV_EXTRACTOR] Could not close overlay: %s", overlay_root_selector
    )
    return False


# ── State restore ─────────────────────────────────────────────────────────────

async def _restore_state(
    page: Page,
    base_url: str,
    overlay_stack: list[OverlayLevel],
) -> bool:
    """
    After an accidental navigation, restore the page to the exact overlay state
    recorded in overlay_stack by replaying trigger selectors bottom-to-top.

    overlay_stack[0] is always the base level (no trigger).
    Returns True if fully restored.
    """
    # ── Step 1: return to base page ────────────────────────────────────────
    try:
        await page.go_back()
        await page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        try:
            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(1_000)
        except Exception as exc:
            logger.error(
                "[NAV_EXTRACTOR] Restore: could not return to base page: %s", exc
            )
            return False

    # ── Step 2: replay overlay triggers (skip base level) ─────────────────
    for level in overlay_stack[1:]:
        if not level.trigger_selector:
            continue
        try:
            trigger = page.locator(level.trigger_selector).first
            if not await trigger.is_visible(timeout=2_000):
                logger.warning(
                    "[NAV_EXTRACTOR] Restore: trigger not visible: '%s'",
                    level.trigger_label,
                )
                return False

            pre = await _snapshot_page(page)
            await trigger.click()
            await page.wait_for_timeout(OVERLAY_SETTLE_MS)
            post = await _snapshot_page(page)

            if post.overlay_count <= pre.overlay_count:
                logger.warning(
                    "[NAV_EXTRACTOR] Restore: trigger '%s' did not open overlay",
                    level.trigger_label,
                )
                return False

        except Exception as exc:
            logger.error(
                "[NAV_EXTRACTOR] Restore: failed replaying trigger '%s': %s",
                level.trigger_label, exc,
            )
            return False

    logger.debug(
        "[NAV_EXTRACTOR] State restored: %d overlay level(s)",
        len(overlay_stack) - 1,
    )
    return True


# ── Element collection ────────────────────────────────────────────────────────

async def _collect_pending(
    page: Page,
    base_domain: str,
    overlay_root_selector: str,
    already_explored: set[str],
    already_pending: set[str],
) -> list[PendingElement]:
    """
    Scan the current scope for interactive elements and return them as
    PendingElement descriptors. No live handles stored.

    overlay_root_selector : Scope queries inside this container.
                            Empty string = full page.
    already_explored      : Selectors already fully processed — skip.
    already_pending       : Selectors already in the pending queue — don't re-add.
    """
    await _scroll_page(page)

    seen_node_ids: set[int] = set()
    result: list[PendingElement] = []
    root_prefix = f"{overlay_root_selector} " if overlay_root_selector else ""

    for css in CANDIDATE_SELECTORS:
        scoped = f"{root_prefix}{css}"
        try:
            handles = await page.query_selector_all(scoped)
        except Exception:
            continue

        for handle in handles:
            if len(result) >= MAX_ELEMENTS:
                logger.warning(
                    "[NAV_EXTRACTOR] MAX_ELEMENTS cap (%d) reached — truncating",
                    MAX_ELEMENTS,
                )
                return result

            try:
                # Deduplicate by stable DOM node identity
                node_id = await handle.evaluate(
                    "el => {"
                    "  if (!el.__neid) el.__neid = ++window.__neidCtr"
                    "    || (window.__neidCtr = 1);"
                    "  return el.__neid;"
                    "}"
                )
                if node_id in seen_node_ids:
                    continue
                seen_node_ids.add(node_id)

                label = await _get_label(handle)

                # Skip elements with no human-readable label — they cannot be
                # classified, logged, or re-resolved after a DOM mutation.
                # This also prevents clicking icon-only buttons (e.g. logout).
                if not label:
                    continue

                # div/span elements are only nav items when cursor:pointer is
                # set. Without this guard every layout div inside a sidebar
                # gets queued, producing enormous and meaningless candidate lists.
                try:
                    tag = await handle.evaluate("el => el.tagName.toLowerCase()")
                    if tag in ("div", "span"):
                        cursor = await handle.evaluate(
                            "el => window.getComputedStyle(el).cursor"
                        )
                        if cursor != "pointer":
                            continue
                except Exception:
                    pass

                selector = await _generate_selector(handle)

                if selector in already_explored or selector in already_pending:
                    continue

                element_type, href, canonical_route, is_external = await _classify(
                    handle, base_domain, label
                )
                if element_type == "action":
                    continue

                nav_path_hint = await _build_nav_path_hint(handle)
                depth         = _depth_from_hint(nav_path_hint)

                result.append(PendingElement(
                    selector        = selector,
                    label           = label,
                    classification  = element_type,
                    href            = href,
                    canonical_route = canonical_route,
                    is_external     = is_external,
                    nav_path_hint   = nav_path_hint,
                    depth           = depth,
                ))

            except Exception:
                continue

    return result


# ── Descriptor resolver ───────────────────────────────────────────────────────

async def _resolve_descriptor(
    descriptor: PendingElement,
    page: Page,
    overlay_root_selector: str,
) -> object | None:
    """
    Re-query a live element handle from the current DOM.

    1. Try the stored selector. If it resolves, verify the label matches.
    2. If selector is stale or points to wrong element, fall back to
       label-based text search within the same scope.

    Returns None if the element cannot be found or verified.
    This makes the crawler resilient to React re-renders and DOM shifts.
    """
    scope = (
        page.locator(overlay_root_selector)
        if overlay_root_selector
        else page
    )

    # 1. Selector + label verification
    try:
        handle = await scope.locator(descriptor.selector).first.element_handle(
            timeout=500
        )
        if handle:
            actual_label = await _get_label(handle)
            if (not descriptor.label
                    or actual_label.strip() == descriptor.label.strip()):
                return handle
            logger.debug(
                "[NAV_EXTRACTOR] Selector '%s' resolved to wrong element "
                "(expected '%s', got '%s') — trying label fallback",
                descriptor.selector, descriptor.label, actual_label,
            )
    except Exception:
        pass

    # 2. Label-based fallback
    if descriptor.label:
        for tag in ("button", "a", "[role='menuitem']", "[role='tab']"):
            try:
                handle = await scope.locator(
                    f'{tag}:has-text("{descriptor.label}")'
                ).first.element_handle(timeout=500)
                if handle:
                    logger.debug(
                        "[NAV_EXTRACTOR] Resolved '%s' via label fallback",
                        descriptor.label,
                    )
                    return handle
            except Exception:
                continue

    logger.warning(
        "[NAV_EXTRACTOR] Could not resolve descriptor: "
        "selector='%s' label='%s'",
        descriptor.selector, descriptor.label,
    )
    return None


# ── Deduplication ─────────────────────────────────────────────────────────────

def _deduplicate(elements: list[NavElement]) -> list[NavElement]:
    """
    Dedup rules (applied in order):
    1. Same canonical_route → keep lowest depth
    2. Same selector        → keep first
    3. Same label + nav_path_hint → keep first
    4. External links by href → keep first
    """
    seen_canonical:  dict[str, NavElement] = {}
    seen_selector:   set[str]              = set()
    seen_label_hint: set[tuple]            = set()
    seen_ext_href:   set[str]              = set()
    result: list[NavElement]               = []

    # Pass 1: canonical dedup — keep lowest depth
    for el in elements:
        if el.canonical_route:
            existing = seen_canonical.get(el.canonical_route)
            if existing is None or el.depth < existing.depth:
                seen_canonical[el.canonical_route] = el

    # Pass 2: apply all rules
    for el in elements:
        if el.canonical_route and seen_canonical.get(el.canonical_route) is not el:
            continue
        if el.selector in seen_selector:
            continue
        seen_selector.add(el.selector)
        key = (el.label, el.nav_path_hint)
        if key in seen_label_hint:
            continue
        seen_label_hint.add(key)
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

    Uses a stack-based model to handle any layered UI patterns —
    modals, drawers, popovers, nested overlays — robustly and
    without framework-specific knowledge.

    Parameters
    ----------
    page           : Fully loaded Playwright page.
    base_domain    : e.g. "xebit.ai" — used for scope / domain checks.
    url_normalizer : normalize() from url_normalizer.py (injected for testability).
    engine_queue   : Crawl engine BFS queue — URLs discovered via clicking appended here.

    Returns
    -------
    Deduplicated list of NavElement objects. Never raises.
    """
    base_url    = page.url
    result_list: list[NavElement] = []

    logger.info("[NAV_EXTRACTOR] Starting stack-based extraction on %s", base_url)

    try:
        # ── Seed the base level ───────────────────────────────────────────────
        base_pending = await _collect_pending(
            page, base_domain,
            overlay_root_selector = "",
            already_explored      = set(),
            already_pending       = set(),
        )
        base_level = OverlayLevel(
            trigger_selector      = "",
            trigger_label         = "base",
            overlay_root_selector = "",
        )
        base_level.pending = deque(base_pending)

        overlay_stack: list[OverlayLevel] = [base_level]

        logger.info(
            "[NAV_EXTRACTOR] Base level seeded — %d candidates", len(base_pending)
        )

        # ── Main processing loop ──────────────────────────────────────────────
        while overlay_stack:
            current = overlay_stack[-1]

            # ── Level exhausted ───────────────────────────────────────────────
            if not current.pending:
                if len(overlay_stack) == 1:
                    logger.debug("[NAV_EXTRACTOR] Base level exhausted — done")
                    break

                logger.debug(
                    "[NAV_EXTRACTOR] Overlay level exhausted — closing: '%s'",
                    current.trigger_label,
                )
                await _close_overlay(page, current.overlay_root_selector)
                overlay_stack.pop()
                continue

            descriptor = current.pending.popleft()
            current.explored.add(descriptor.selector)

            # ── nav_link / external_link: harvest href, never click ───────────
            # crawl_engine builds the proper QueueItem + click_path from
            # the NavElement we return, so we don't add to engine_queue here.
            if descriptor.classification in ("nav_link", "external_link"):
                result_list.append(NavElement(
                    label           = descriptor.label,
                    element_type    = descriptor.classification,
                    href            = descriptor.href,
                    canonical_route = descriptor.canonical_route,
                    is_external     = descriptor.is_external,
                    selector        = descriptor.selector,
                    nav_path_hint   = descriptor.nav_path_hint,
                    depth           = descriptor.depth,
                ))
                continue

            # ── expandable / tab: resolve live handle then click ──────────────
            handle = await _resolve_descriptor(
                descriptor, page, current.overlay_root_selector
            )
            if not handle:
                continue

            # Topmost check — skip if covered by an overlay or otherwise blocked
            if not await _is_interactable(handle, page):
                logger.debug(
                    "[NAV_EXTRACTOR] Not interactable (covered / disabled): '%s'",
                    descriptor.label,
                )
                continue

            pre_snap = await _snapshot_page(page)

            try:
                await handle.click()
            except Exception as exc:
                logger.warning(
                    "[NAV_EXTRACTOR] Click failed on '%s': %s",
                    descriptor.label, exc,
                )
                continue

            click_result = await _classify_click_result(page, pre_snap)

            logger.debug(
                "[NAV_EXTRACTOR] '%s' → %s",
                descriptor.label, click_result.value,
            )

            # ── NAVIGATED ─────────────────────────────────────────────────────
            if click_result == ClickResult.NAVIGATED:
                new_url = page.url
                try:
                    canonical = normalize(new_url)
                except ValueError:
                    canonical = new_url

                # Return as nav_link — crawl_engine builds click_path from it
                result_list.append(NavElement(
                    label           = descriptor.label,
                    element_type    = "nav_link",
                    href            = new_url,
                    canonical_route = canonical,
                    is_external     = False,
                    selector        = descriptor.selector,
                    nav_path_hint   = descriptor.nav_path_hint,
                    depth           = descriptor.depth,
                ))

                logger.info(
                    "[NAV_EXTRACTOR] Navigation to %s detected — restoring state",
                    new_url,
                )

                restored = await _restore_state(page, base_url, overlay_stack)
                if not restored:
                    logger.error(
                        "[NAV_EXTRACTOR] State restore failed — stopping extraction"
                    )
                    break

            # ── OVERLAY_OPENED ────────────────────────────────────────────────
            elif click_result == ClickResult.OVERLAY_OPENED:
                overlay_root = await _find_overlay_root_selector(page)

                new_pending = await _collect_pending(
                    page, base_domain,
                    overlay_root_selector = overlay_root,
                    already_explored      = set(),
                    already_pending       = set(),
                )
                new_level = OverlayLevel(
                    trigger_selector      = descriptor.selector,
                    trigger_label         = descriptor.label,
                    overlay_root_selector = overlay_root,
                )
                new_level.pending = deque(new_pending)
                overlay_stack.append(new_level)

                logger.info(
                    "[NAV_EXTRACTOR] Overlay opened by '%s' "
                    "(root: '%s') — %d candidates inside",
                    descriptor.label, overlay_root, len(new_pending),
                )

            # ── OVERLAY_CLOSED ────────────────────────────────────────────────
            elif click_result == ClickResult.OVERLAY_CLOSED:
                # A click inside the current overlay closed it
                # (e.g. a "back" button, a self-dismissing menu item)
                logger.debug(
                    "[NAV_EXTRACTOR] Overlay closed by click on '%s'",
                    descriptor.label,
                )
                if len(overlay_stack) > 1:
                    overlay_stack.pop()

            # ── DOM_EXPANDED ──────────────────────────────────────────────────
            elif click_result == ClickResult.DOM_EXPANDED:
                # New content appeared inline on this level (accordion, lazy nav)
                # Re-collect scoped to current level and prepend new elements
                # so they are processed before the rest of the existing queue.
                pending_selectors = {d.selector for d in current.pending}
                new_elements = await _collect_pending(
                    page, base_domain,
                    overlay_root_selector = current.overlay_root_selector,
                    already_explored      = current.explored,
                    already_pending       = pending_selectors,
                )
                current.pending.extendleft(reversed(new_elements))

                logger.debug(
                    "[NAV_EXTRACTOR] DOM expanded by '%s' — %d new elements prepended",
                    descriptor.label, len(new_elements),
                )

            # ── NOTHING ───────────────────────────────────────────────────────
            # else: no observable change — move on silently

    except Exception as exc:
        logger.error(
            "[NAV_EXTRACTOR] Unhandled extraction error on %s: %s", base_url, exc
        )

    result = _deduplicate(result_list)

    logger.info(
        "[NAV_EXTRACTOR] Extraction complete on %s — %d elements discovered",
        base_url, len(result),
    )

    return result