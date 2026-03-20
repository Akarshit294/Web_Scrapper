"""
crawler/nav_extractor.py
========================
Stack-based nav extraction. Models the page as a layered state:

    [base page] → [overlay_1] → [overlay_2] → ...

Each level owns its pending work queue and its explored set.
After any accidental navigation, state is fully restored by replaying the
trigger selectors stored on each OverlayLevel.

Element discovery and classification is handled by two dedicated modules:
  - dom_cleaner.py     : extracts interactable elements from the live DOM
  - llm_classifier.py  : classifies elements via GPT-4.1-mini, returns PendingElements

All browser mechanics (clicking, waiting, overlay management, state restore)
remain rule-based in this file.

If llm_classifier returns empty (API failure), extraction falls back to the
legacy rule-based _get_pending_rules() path so the crawl never hard-fails.

Public API — unchanged, crawl_engine requires no modifications:
    await extract(page, base_domain, url_normalizer, engine_queue) → list[NavElement]
"""

import re
import logging
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from playwright.async_api import Page

from crawler import dom_cleaner, llm_classifier
from crawler.llm_classifier import PendingElement
from crawler.url_normalizer import normalize, is_navigable
from crawler.models import ClickStep

logger = logging.getLogger(__name__)


# ── Constants ─────────────────────────────────────────────────────────────────

CLICK_SETTLE_MS   = 1500   # ms window for framenavigated events after a click
OVERLAY_SETTLE_MS = 400    # ms to wait after overlay open / close / restore
SCROLL_WAIT_MS    = 400    # ms to wait after scrolling (fallback path only)


# ── Internal data structures ──────────────────────────────────────────────────

class ClickResult(Enum):
    NAVIGATED      = "navigated"
    OVERLAY_OPENED = "overlay_opened"
    OVERLAY_CLOSED = "overlay_closed"
    DOM_EXPANDED   = "dom_expanded"
    CONTENT_CHANGED = "content_changed"  # visible text changed, DOM count unchanged
    NOTHING        = "nothing"


@dataclass
class PageSnapshot:
    """Lightweight fingerprint of page state — taken before every click."""
    url:           str
    dom_count:     int
    overlay_count: int
    text_hash:     int = 0   # hash of visible body text — detects tab switches
                             # and filter changes that don't alter DOM count


@dataclass
class OverlayLevel:
    """
    One level of the page-state stack.

    trigger_selector      : CSS selector that opened this level.
                            Empty string on the base level.
    trigger_label         : Human label — for logging and restore verification.
    overlay_root_selector : Scope all queries to inside this container.
                            Empty string = full page (base level).
    close_trigger         : LLM-identified selector for the dismiss button.
                            None if no dismiss element was found.
                            Tried first in _close_overlay before Escape/geometry.
    explored              : Selectors fully processed at this level.
    pending               : deque[PendingElement] — elements yet to process.
    """
    trigger_selector:      str
    trigger_label:         str
    overlay_root_selector: str
    close_trigger:         str | None = None
    explored:              set[str]   = field(default_factory=set)
    explored_labels:       set[str]   = field(default_factory=set)
    pending:               deque      = field(default_factory=deque)


# ── Public return type ────────────────────────────────────────────────────────

@dataclass
class NavElement:
    label:            str
    element_type:     str         # nav_link | expandable | external_link
    href:             str | None
    canonical_route:  str | None
    is_external:      bool
    selector:         str
    nav_path_hint:    str
    depth:            int
    overlay_triggers: list[ClickStep] = field(default_factory=list)  # NEW


@dataclass
class ContentTrigger:
    """
    An element that changed visible page content when clicked (tab switch,
    accordion expand, filter change) without navigating or opening an overlay.
    crawl_engine uses these to re-extract content after each click and merge
    the new content into the page's full_content record.
    """
    selector:      str
    label:         str
    nav_path_hint: str


@dataclass
class ExtractionResult:
    """Return type for nav_extractor.extract()."""
    nav_elements:      list[NavElement]      # navigable elements → BFS queue
    content_triggers:  list[ContentTrigger]  # elements that changed visible content


# ── Page state snapshot ───────────────────────────────────────────────────────

async def _snapshot_page(page: Page) -> PageSnapshot:
    """
    Lightweight fingerprint of the current page state.
    Overlay count uses three independent framework-agnostic signals:
      Signal 1: role=dialog / role=alertdialog  (ARIA semantic)
      Signal 2: aria-modal=true                 (ARIA spec)
      Signal 3: React/Vue portals               (direct body child, position:fixed,
                                                 z-index > 100, contains interactives)
    text_hash is a hash of visible body innerText — detects content changes
    (tab switches, filter changes) that don't alter DOM element count.
    """
    try:
        data = await page.evaluate("""
            () => {
                let overlayCount = 0;
                const seen = new WeakSet();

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

                document.querySelectorAll('[aria-modal="true"]').forEach(el => {
                    if (seen.has(el)) return;
                    const s = window.getComputedStyle(el);
                    if (s.display !== 'none' && s.visibility !== 'hidden') {
                        seen.add(el);
                        overlayCount++;
                    }
                });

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
                    textHash:     (() => {
                        // Fast non-crypto hash of visible body text.
                        // Detects tab switches, filter changes, accordion reveals
                        // that swap content without changing DOM element count.
                        const text = document.body?.innerText || '';
                        let h = 0;
                        for (let i = 0; i < text.length; i++) {
                            h = (Math.imul(31, h) + text.charCodeAt(i)) | 0;
                        }
                        return h;
                    })(),
                };
            }
        """)
        return PageSnapshot(
            url           = data["url"],
            dom_count     = data["domCount"],
            overlay_count = data["overlayCount"],
            text_hash     = data.get("textHash", 0),
        )
    except Exception:
        return PageSnapshot(url=page.url, dom_count=0, overlay_count=0)


# ── Overlay root detection ────────────────────────────────────────────────────

async def _find_overlay_root_selector(page: Page) -> str:
    """
    Return a stable CSS selector for the topmost visible overlay container.
    Used to scope dom_cleaner queries to inside the overlay.
    Returns "" on failure — safe fallback (queries scope to full page).

    Selector stability priority:
      1. aria-label          — stable, semantic, survives re-renders
      2. data-testid         — stable, explicit test hook
      3. role=dialog/alertdialog — stable ARIA attribute
      4. aria-modal=true     — stable ARIA attribute
      5. class fragment      — usually stable within a session
      6. escaped ID          — LAST resort: React fiber IDs change after go_back
                               + re-open, making stored ID selectors stale.
                               Only used if none of the above match.
    """
    try:
        selector = await page.evaluate("""
            () => {
                const stableSelector = el => {
                    // Semantic / stable attributes first — these survive React re-renders.
                    const aria = el.getAttribute('aria-label');
                    if (aria) return `[aria-label="${aria}"]`;

                    const testid = el.getAttribute('data-testid');
                    if (testid) return `[data-testid="${testid}"]`;

                    const role = el.getAttribute('role');
                    if (role === 'dialog' || role === 'alertdialog')
                        return `[role="${role}"]`;

                    if (el.getAttribute('aria-modal') === 'true')
                        return '[aria-modal="true"]';

                    // Class fragment — usually stable within a session
                    const cls = [...(el.classList || [])].find(c => c.length > 3);
                    if (cls) return `[class*="${cls}"]`;

                    // ID — last resort because React fiber IDs (chakra-modal-:r5:)
                    // change on every re-render after go_back + re-open.
                    const id = el.id;
                    if (id && !id.startsWith(':')) {
                        try {
                            const escaped = '#' + CSS.escape(id);
                            if (document.querySelectorAll(escaped).length === 1)
                                return escaped;
                        } catch (e) { /* skip */ }
                    }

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
                            // Last resort — positional selector, stable within session
                            const idx = [...document.body.children].indexOf(el) + 1;
                            return `body > :nth-child(${idx})`;
                        }
                    }
                }
            }
        """)
        
        if selector:
            logger.debug(
                "[NAV_EXTRACTOR] Overlay root found: '%s'", selector
            )
        else:
            logger.warning(
                "[NAV_EXTRACTOR] Overlay root not found — dom_cleaner will return [] for overlay scope"
            )

        return selector or ""
    except Exception:
        return ""


# ── Interactability check ─────────────────────────────────────────────────────

async def _is_interactable(handle, page: Page) -> bool:
    """
    Returns True only if the element is:
    - attached to the DOM
    - visible (not display:none / visibility:hidden / opacity:0)
    - not pointer-events:none
    - not disabled or aria-disabled
    - topmost at its own centre point (elementFromPoint)

    elementFromPoint is the critical check: it catches elements visually present
    but covered by an overlay, modal, or any other stacking layer.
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

                el.scrollIntoView({ block: 'nearest', inline: 'nearest' });

                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) return false;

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
    pre:  PageSnapshot,
) -> ClickResult:
    """
    Classify the observable effect of a click by comparing pre/post snapshots.

    Navigation detection uses framenavigated events (not page.url polling) to
    catch transient redirects — login bounces, auth guards — that complete within
    the settle window and would otherwise appear as NOTHING.
    """
    navigated_urls: list[str] = []

    def _on_frame_navigated(frame) -> None:
        if frame == page.main_frame:
            navigated_urls.append(frame.url)

    page.on("framenavigated", _on_frame_navigated)
    try:
        await page.wait_for_timeout(CLICK_SETTLE_MS)
    finally:
        page.remove_listener("framenavigated", _on_frame_navigated)

    # Check if navigation occurred - either caught by listener or check current URL
    final_url = navigated_urls[-1] if navigated_urls else page.url
    current_url = page.url
    
    if current_url != pre.url or final_url != pre.url:
        if current_url != pre.url and not navigated_urls:
            # Navigation happened after listener was removed - log it
            logger.debug(
                "[NAV_EXTRACTOR] Late navigation detected (after settle window): %s → %s",
                pre.url, current_url
            )
        return ClickResult.NAVIGATED

    # Before snapshotting, give React portals a chance to mount.
    # Chakra/MUI modals mount after React's next render cycle, which can
    # happen after CLICK_SETTLE_MS. A short explicit wait for dialog elements
    # ensures we detect OVERLAY_OPENED correctly instead of falling to NOTHING.
    try:
        await page.wait_for_selector(
            '[role="dialog"], [aria-modal="true"]',
            state="visible",
            timeout=800,
        )
    except Exception:
        pass  # No overlay appeared — proceed to snapshot normally

    try:
        post = await _snapshot_page(page)
    except Exception:
        return ClickResult.NOTHING

    if post.overlay_count > pre.overlay_count:
        return ClickResult.OVERLAY_OPENED
    if post.overlay_count < pre.overlay_count:
        return ClickResult.OVERLAY_CLOSED
    if post.dom_count > pre.dom_count + 3:
        return ClickResult.DOM_EXPANDED
    if post.text_hash != pre.text_hash:
        return ClickResult.CONTENT_CHANGED

    return ClickResult.NOTHING


# ── Overlay close cascade ─────────────────────────────────────────────────────

async def _close_overlay(
    page:                  Page,
    overlay_root_selector: str,
    close_trigger:         str | None = None,
) -> bool:
    """
    Close the current overlay. Tries four strategies in order, verifying
    closure (overlay_count drops) after each attempt.

    1. LLM-identified close_trigger selector  — most reliable, semantic
    2. Semantic close button patterns          — aria-label / common text
    3. Escape key                              — works on most frameworks
    4. Geometry-based backdrop click           — click outside the modal bounds.
                                                 Framework-agnostic: no class names.

    Returns True when overlay_count drops. Pops the stack regardless if all
    strategies fail so a stuck overlay never blocks the entire crawl.
    """
    pre = await _snapshot_page(page)

    async def _verify_closed() -> bool:
        await page.wait_for_timeout(OVERLAY_SETTLE_MS)
        post = await _snapshot_page(page)
        return post.overlay_count < pre.overlay_count

    # ── 1. LLM-identified dismiss button ──────────────────────────────────────
    if close_trigger:
        try:
            btn = page.locator(close_trigger).first
            if await btn.is_visible(timeout=400):
                await btn.click()
                if await _verify_closed():
                    logger.debug(
                        "[NAV_EXTRACTOR] Overlay closed via LLM close_trigger: %s",
                        close_trigger,
                    )
                    return True
        except Exception:
            pass

    # ── 2. Semantic close button patterns ─────────────────────────────────────
    root = overlay_root_selector or "body"
    for sel in [
        f'{root} button[aria-label*="close" i]',
        f'{root} button[aria-label*="dismiss" i]',
        f'{root} button[aria-label*="cancel" i]',
        f'{root} button:has-text("×")',
        f'{root} button:has-text("✕")',
        f'{root} button:has-text("✗")',
        f'{root} button:has-text("Close")',
        f'{root} button:has-text("Cancel")',
    ]:
        try:
            btn = page.locator(sel).first
            if await btn.is_visible(timeout=200):
                await btn.click()
                if await _verify_closed():
                    logger.debug("[NAV_EXTRACTOR] Overlay closed via button: %s", sel)
                    return True
        except Exception:
            continue

    # ── 3. Escape key ──────────────────────────────────────────────────────────
    await page.keyboard.press("Escape")
    if await _verify_closed():
        logger.debug("[NAV_EXTRACTOR] Overlay closed via Escape")
        return True

    # ── 4. Geometry-based backdrop click ──────────────────────────────────────
    # Find the modal container, compute a point outside its bounds but inside
    # the viewport, click whatever element lives there — that IS the backdrop.
    # Framework-agnostic: no class names needed.
    # Falls back to [aria-modal="true"] if the stored selector is stale
    # (React re-render after go_back changes fiber IDs like :r5: → :r6:).
    if overlay_root_selector:
        try:
            clicked = await page.evaluate("""
                selector => {
                    // Try stored selector first; fall back to semantic queries
                    // in case React re-rendered the modal with a new fiber ID.
                    let modal = document.querySelector(selector);
                    if (!modal) {
                        modal = document.querySelector('[aria-modal="true"]')
                             || document.querySelector('[role="dialog"]')
                             || document.querySelector('[role="alertdialog"]');
                    }
                    if (!modal) return false;

                    const r = modal.getBoundingClientRect();

                    // Try four points outside the modal, pick the first in-viewport one
                    const candidates = [
                        { x: Math.max(5, r.left - 20),
                          y: r.top + r.height / 2 },
                        { x: Math.min(window.innerWidth - 5, r.right + 20),
                          y: r.top + r.height / 2 },
                        { x: r.left + r.width / 2,
                          y: Math.max(5, r.top - 20) },
                        { x: r.left + r.width / 2,
                          y: Math.min(window.innerHeight - 5, r.bottom + 20) },
                    ];

                    for (const { x, y } of candidates) {
                        if (x < 0 || y < 0 ||
                            x > window.innerWidth || y > window.innerHeight) continue;
                        const el = document.elementFromPoint(x, y);
                        if (!el || modal.contains(el)) continue;
                        el.click();
                        return true;
                    }
                    return false;
                }
            """, overlay_root_selector)
            if clicked and await _verify_closed():
                logger.debug(
                    "[NAV_EXTRACTOR] Overlay closed via geometry-based backdrop click"
                )
                return True
        except Exception:
            pass

    logger.warning(
        "[NAV_EXTRACTOR] Could not close overlay: %s", overlay_root_selector
    )
    return False


# ── State restore ─────────────────────────────────────────────────────────────

async def _restore_state(
    page:          Page,
    base_url:      str,
    overlay_stack: list[OverlayLevel],
) -> bool:
    """
    After an accidental navigation, restore the page to the exact overlay state
    by replaying trigger selectors bottom-to-top through the stack.

    overlay_stack[0] is always the base level (no trigger).
    Returns True if fully restored.
    """
    # Step 1: return to base page — wait for network to fully settle,
    # then sleep 2s to allow React to re-hydrate after bfcache restore.
    # After go_back(), the page is served from bfcache (no network requests),
    # so networkidle fires immediately — before React has re-attached event
    # handlers. Clicking anything during that window fires into the void.
    try:
        await page.go_back()
        await page.wait_for_load_state("networkidle", timeout=10_000)
        await page.wait_for_timeout(2_000)   # React re-hydration buffer
    except Exception:
        try:
            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_load_state("networkidle", timeout=10_000)
            await page.wait_for_timeout(2_000)
        except Exception as exc:
            logger.error("[NAV_EXTRACTOR] Restore: could not reach base page: %s", exc)
            return False

    # Step 2: replay overlay triggers (skip base level — it has no trigger)
    for level in overlay_stack[1:]:
        if not level.trigger_selector:
            continue
        try:
            trigger = page.locator(level.trigger_selector).first
            
            # Ensure element is stable and interactable
            try:
                await trigger.scroll_into_view_if_needed()
                await page.wait_for_timeout(300)  # Let scroll settle
            except Exception:
                pass
            
            if not await trigger.is_visible(timeout=3_000):
                logger.warning(
                    "[NAV_EXTRACTOR] Restore: trigger not visible: '%s'",
                    level.trigger_label,
                )
                return False

            pre = await _snapshot_page(page)
            await trigger.click()

            # Wait strategy: networkidle first (for async data fetches like voice
            # list API), then explicitly wait for the overlay element to appear
            # in the DOM. React portals mount after network is quiet, so
            # snapshotting immediately after networkidle sees 0 overlays.
            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                await page.wait_for_timeout(OVERLAY_SETTLE_MS)

            # Explicitly wait for a dialog/modal to appear — up to 3s.
            # This bridges the gap between networkidle and React portal mount.
            try:
                await page.wait_for_selector(
                    '[role="dialog"], [aria-modal="true"]',
                    state="visible",
                    timeout=3_000,
                )
            except Exception:
                pass  # No overlay appeared — snapshot will confirm below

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
        "[NAV_EXTRACTOR] State restored — %d overlay level(s)",
        len(overlay_stack) - 1,
    )
    return True


# ── Descriptor resolver ───────────────────────────────────────────────────────

async def _resolve_descriptor(
    descriptor:            PendingElement,
    page:                  Page,
    overlay_root_selector: str,
) -> object | None:
    """
    Re-query a live element handle from the current DOM using the stored
    selector + label. Falls back to Playwright's get_by_text(exact=True)
    if the selector is stale or resolves to the wrong element after a
    React re-render or DOM mutation.

    Returns None if the element cannot be found — caller skips it.
    """
    scope = (
        page.locator(overlay_root_selector)
        if overlay_root_selector
        else page
    )

    # 0. NEW: Try get_by_role FIRST for buttons (most reliable after go_back)
    if descriptor.label and "button" in (descriptor.selector or "").lower():
        try:
            handle = await scope.get_by_role(
                "button", name=descriptor.label, exact=True
            ).first.element_handle(timeout=500)
            if handle:
                logger.debug(
                    "[NAV_EXTRACTOR] Resolved '%s' via get_by_role(button)",
                    descriptor.label,
                )
                return handle
        except Exception:
            pass

    # 1. Selector + label verification
    try:
        handle = await scope.locator(
            descriptor.selector
        ).first.element_handle(timeout=500)
        if handle:
            actual = ""
            for attr in ("aria-label", "title"):
                try:
                    v = await handle.get_attribute(attr)
                    if v and v.strip():
                        actual = v.strip()
                        break
                except Exception:
                    pass
            if not actual:
                try:
                    actual = await handle.evaluate("""
                        el => {
                            const c = el.cloneNode(true);
                            c.querySelectorAll('svg').forEach(s => s.remove());
                            return (c.innerText || '').replace(/\\s+/g, ' ').trim();
                        }
                    """)
                    actual = (actual or "").strip()[:60]
                except Exception:
                    pass

            if (not descriptor.label
                    or actual.strip() == descriptor.label.strip()):
                return handle

            logger.debug(
                "[NAV_EXTRACTOR] Selector '%s' resolved to wrong element "
                "(expected '%s', got '%s') — trying fallback",
                descriptor.selector, descriptor.label, actual,
            )
    except Exception:
        pass

    # 2. get_by_text(exact=True) — finds the most specific leaf node,
    #    never an ancestor the way CSS :has-text() does.
    if descriptor.label:
        try:
            handle = await scope.get_by_text(
                descriptor.label, exact=True
            ).first.element_handle(timeout=500)
            if handle:
                logger.debug(
                    "[NAV_EXTRACTOR] Resolved '%s' via get_by_text",
                    descriptor.label,
                )
                return handle
        except Exception:
            pass

    # 3. Tag-scoped :has-text() for button/a/role elements whose inner_text
    #    may include SVG icon text alongside the label.
    if descriptor.label:
        for tag in ("button", "a", "[role='menuitem']", "[role='tab']"):
            try:
                handle = await scope.locator(
                    f'{tag}:has-text("{descriptor.label}")'
                ).first.element_handle(timeout=500)
                if handle:
                    logger.debug(
                        "[NAV_EXTRACTOR] Resolved '%s' via tag-scoped fallback (%s)",
                        descriptor.label, tag,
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

    for el in elements:
        if el.canonical_route:
            existing = seen_canonical.get(el.canonical_route)
            if existing is None or el.depth < existing.depth:
                seen_canonical[el.canonical_route] = el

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


# ── LLM-path element discovery ────────────────────────────────────────────────

# def _is_obvious_action(element) -> bool:
#     """
#     Returns True if element is obviously an action (never nav/expandable).
#     Rule-based, no LLM needed. Saves tokens by filtering before LLM call.
#     """
#     label_lower = element.label.lower()
    
#     # Action keywords
#     action_keywords = {
#         "delete", "remove", "clear", "edit", "save", "cancel",
#         "submit", "upload", "copy", "export", "download",
#         "collapse", "collapse all", "hide", "minimize",
#     }
    
#     if any(kw in label_lower for kw in action_keywords):
#         return True
    
#     # Input fields never navigate
#     if element.tag in ("input", "textarea", "select"):
#         return True
    
#     return False

async def _get_pending_llm(
    page:                  Page,
    base_domain:           str,
    overlay_root_selector: str,
    depth:                 int,
    already_explored:      set[str],
    already_pending:       set[str],
    collector=None,
    purpose:               str = "",
    visited_routes:        set[str] | None = None,  
    queued_routes:         set[str] | None = None, 
    already_explored_labels: set[str] | None = None, 
) -> tuple[list[PendingElement], str | None, bool]:
    """
    Primary discovery path.
    dom_cleaner extracts elements → llm_classifier classifies them.
    Already-explored and already-pending selectors are filtered out.

    Returns (pending_elements, close_trigger).
    Returns ([], None) on any failure — caller falls back to rules.
    """
    elements = await dom_cleaner.extract_elements(
        page, root_selector=overlay_root_selector
    )
    if not elements:
        return [], None, False
    
    # ✅ Filter obvious actions
    # actionable_elements = [
    #     el for el in elements 
    #     if not _is_obvious_action(el)
    # ]
    
    # if not actionable_elements:
    #     logger.debug(
    #         "[NAV_EXTRACTOR] All elements pre-filtered as obvious actions"
    #     )
    #     return [], None, False
    
    already_explored_labels = already_explored_labels or set()

    # ✅ Filter already-seen selectors from actionable_elements (not elements!)
    fresh_elements = [
        el for el in elements  # ✅ Use filtered list
        if el.selector not in already_explored
        and el.selector not in already_pending
        and el.label not in already_explored_labels
    ]
    
    if not fresh_elements:
        logger.debug(
            "[NAV_EXTRACTOR] All elements already seen — skipping LLM call"
        )
        return [], None, False

    logger.debug(
        "[NAV_EXTRACTOR] Sending %d elements to LLM (filtered %d already-seen)",
        len(fresh_elements),
        len(elements) - len(fresh_elements),
    )

    try:
        cr = await llm_classifier.classify(
            elements    = fresh_elements,
            base_domain = base_domain,
            page_url    = page.url,
            depth       = depth,
            collector   = collector,
            purpose     = purpose,
            visited_routes  = visited_routes,
            queued_routes   = queued_routes,
            explored_labels = already_explored_labels,
        )
    except Exception as exc:
        logger.warning(
            "[NAV_EXTRACTOR] LLM classify failed: %s — returning ([], None, False)",
            exc,
        )
        return [], None, False

    return cr.pending, cr.close_trigger, True


# ── Fallback rule-based element discovery ─────────────────────────────────────
#
# Everything below this line until _get_pending() is the legacy rule-based
# pipeline. It is ONLY invoked when _get_pending_llm() returns empty —
# meaning both dom_cleaner and llm_classifier failed (API error, JS eval
# failure, network issue, etc.).
#
# Do not remove. Do not call directly. Use _get_pending() as the single entry point.

_CANDIDATE_SELECTORS = [
    "[role='navigation'] a", "[role='navigation'] button",
    "[role='menuitem']", "[role='tab']",
    "nav a", "nav button",
    "[class*='sidebar'] a", "[class*='sidebar'] button",
    "[class*='menu'] a",    "[class*='menu'] button",
    "[class*='nav'] a",     "[class*='nav'] button",
    "header a", "header button",
    "[class*='sidebar'] div[class]", "[class*='sidebar'] span[class]",
    "[class*='menu'] div[class]",    "[class*='menu'] span[class]",
    "nav div[class]", "nav span[class]", "[role='navigation'] div[class]",
    "a[href]", "button", "div[class]", "span[class]",
]

_ACTION_KEYWORDS = {
    "save", "delete", "remove", "export", "download", "submit",
    "cancel", "confirm", "upload", "copy", "share", "logout",
    "sign out", "log out", "close", "dismiss", "reset", "clear",
    "print", "send", "apply", "approve", "reject", "archive",
    "create", "new", "add",
}


async def _scroll_page(page: Page) -> None:
    try:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass
    try:
        containers = await page.query_selector_all(
            "nav, [role='navigation'], [class*='sidebar']"
        )
        for c in containers:
            try:
                await c.evaluate("""
                    el => {
                        const walk = n => {
                            const s = window.getComputedStyle(n);
                            if (s.overflow === 'scroll' || s.overflow === 'auto' ||
                                s.overflowY === 'scroll' || s.overflowY === 'auto')
                                n.scrollTop = n.scrollHeight;
                            for (const ch of n.children) walk(ch);
                        };
                        walk(el);
                    }
                """)
            except Exception:
                pass
    except Exception:
        pass
    await page.wait_for_timeout(SCROLL_WAIT_MS)


def _looks_auto_generated(id_str: str) -> bool:
    return bool(re.match(r'^[:r]|^\w+-\d+$|^[a-f0-9]{8,}$', id_str))


async def _get_label_fb(handle) -> str:
    for method in (
        lambda: handle.inner_text(),
        lambda: handle.get_attribute("aria-label"),
        lambda: handle.get_attribute("title"),
        lambda: handle.get_attribute("alt"),
    ):
        try:
            v = await method()
            if v and v.strip():
                return v.strip()
        except Exception:
            continue
    return ""


async def _generate_selector_fb(handle) -> str:
    try:
        testid = await handle.get_attribute("data-testid")
        if testid:
            return f'[data-testid="{testid}"]'
    except Exception:
        pass
    try:
        el_id = await handle.get_attribute("id")
        if el_id and not _looks_auto_generated(el_id):
            return f'#{el_id}'
    except Exception:
        pass
    try:
        tag = await handle.evaluate("el => el.tagName.toLowerCase()")
    except Exception:
        return "unknown"
    try:
        aria = await handle.get_attribute("aria-label")
        if aria:
            return f'{tag}[aria-label="{aria}"]'
    except Exception:
        pass
    try:
        href = await handle.get_attribute("href")
        if href and href not in ("#", "") and "javascript" not in href:
            return f'a[href="{href}"]'
    except Exception:
        pass
    try:
        text = (await handle.inner_text()).strip()[:40]
        parent_cls = await handle.evaluate("""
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
        text = (await handle.inner_text()).strip()[:40]
        if text:
            if tag in ("div", "span"):
                own_cls = await handle.evaluate(
                    # Only use a class fragment if it looks semantic (not a hash).
                    # css-0, css-1a2, css-abc123 etc. are Emotion/styled-components
                    # hashes that change on rebuild and produce wrong selectors.
                    "el => [...el.classList].find(c => "
                    "  c.length > 5 && "
                    "  !/^css-[a-z0-9]{1,8}$/.test(c)"
                    ") || null"
                )
                if own_cls:
                    return f'[class*="{own_cls}"]:has-text("{text}")'
            return f'{tag}:has-text("{text}")'
    except Exception:
        pass
    try:
        return await handle.evaluate("""
            el => {
                const idx = [...el.parentNode.children].indexOf(el) + 1;
                return `${el.parentNode.tagName.toLowerCase()} > `
                     + `${el.tagName.toLowerCase()}:nth-child(${idx})`;
            }
        """)
    except Exception:
        return "unknown"


async def _build_nav_path_hint_fb(handle) -> str:
    try:
        parts = await handle.evaluate("""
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
                        const lbl = node.getAttribute('aria-label')
                                  || node.getAttribute('data-label')
                                  || node.innerText?.trim().split('\\n')[0]?.slice(0, 30);
                        if (lbl) parts.unshift(lbl.trim());
                    }
                    node = node.parentElement;
                }
                return parts;
            }
        """)
        return " > ".join(parts) if parts else "Page Content"
    except Exception:
        return "Page Content"


def _fb_is_same_domain(href: str, base_domain: str) -> bool:
    try:
        from urllib.parse import urlparse
        parsed = urlparse(
            href if href.startswith("http") else f"https://{base_domain}{href}"
        )
        return base_domain in (parsed.netloc or "")
    except Exception:
        return False


async def _classify_element_fb(
    handle,
    base_domain: str,
    label: str,
) -> tuple[str, str | None, str | None, bool]:
    lower = label.lower()
    if lower in _ACTION_KEYWORDS or any(kw in lower for kw in _ACTION_KEYWORDS):
        return "action", None, None, False
    try:
        if await handle.evaluate("el => !!el.closest('td, th')"):
            return "action", None, None, False
    except Exception:
        pass
    try:
        tag  = await handle.evaluate("el => el.tagName.toLowerCase()")
        kind = (await handle.get_attribute("type") or "").lower()
        if tag in ("input", "textarea", "select") or kind in ("submit", "reset", "hidden"):
            return "action", None, None, False
    except Exception:
        pass
    try:
        href = (await handle.get_attribute("href") or "").strip()
        if href and href not in ("#", "") and not href.lower().startswith("javascript"):
            if not is_navigable(href):
                return "action", href, None, False
            if _fb_is_same_domain(href, base_domain):
                return "nav_link", href, normalize(href), False
            return "external_link", href, None, True
    except Exception:
        pass
    try:
        role = (await handle.get_attribute("role") or "").lower()
        if role == "tab":
            return "tab", None, None, False
    except Exception:
        pass
    return "expandable", None, None, False


async def _get_pending_rules(
    page:                  Page,
    base_domain:           str,
    overlay_root_selector: str,
    already_explored:      set[str],
    already_pending:       set[str],
    already_explored_labels: set[str] | None = None,
) -> list[PendingElement]:
    """
    Legacy rule-based fallback. Mirrors pre-LLM behaviour exactly.
    Only called when _get_pending_llm() returns [].
    """
    await _scroll_page(page)

    seen_node_ids: set[int] = set()
    result: list[PendingElement] = []
    root_prefix = f"{overlay_root_selector} " if overlay_root_selector else ""
    already_explored_labels = already_explored_labels or set()

    for css in _CANDIDATE_SELECTORS:
        scoped = f"{root_prefix}{css}"
        try:
            handles = await page.query_selector_all(scoped)
        except Exception:
            continue

        for handle in handles:
            if len(result) >= 200:
                return result
            try:
                node_id = await handle.evaluate(
                    "el => { if (!el.__neid) el.__neid = ++window.__neidCtr"
                    " || (window.__neidCtr = 1); return el.__neid; }"
                )
                if node_id in seen_node_ids:
                    continue
                seen_node_ids.add(node_id)

                label = await _get_label_fb(handle)
                if not label:
                    continue

                if label.lower() in {l.lower() for l in already_explored_labels}:
                    continue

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

                selector = await _generate_selector_fb(handle)
                if selector in already_explored or selector in already_pending:
                    continue

                element_type, href, canonical_route, is_external = (
                    await _classify_element_fb(handle, base_domain, label)
                )
                if element_type == "action":
                    continue

                nav_path_hint = await _build_nav_path_hint_fb(handle)

                result.append(PendingElement(
                    selector        = selector,
                    label           = label,
                    classification  = element_type,
                    href            = href,
                    canonical_route = canonical_route,
                    is_external     = is_external,
                    nav_path_hint   = nav_path_hint,
                    depth           = 0,
                ))
            except Exception:
                continue

    return result


# ── Unified pending-element fetcher ───────────────────────────────────────────

async def _get_pending(
    page:                  Page,
    base_domain:           str,
    overlay_root_selector: str,
    depth:                 int,
    already_explored:      set[str],
    already_pending:       set[str],
    collector=None,
    purpose:               str = "",
    visited_routes:        set[str] | None = None,  
    queued_routes:         set[str] | None = None, 
    already_explored_labels: set[str] | None = None, 
) -> tuple[list[PendingElement], str | None]:
    """
    Single call-site for element discovery used throughout extract().
    Tries the LLM path first; falls back to rules if it returns nothing.

    Returns (pending_elements, close_trigger, llm_ran).
    llm_ran=True means LLM ran successfully (even if nothing found).
    llm_ran=False means LLM didn't run (no elements, all filtered, or exception).
    """
    pending, close_trigger, llm_ran = await _get_pending_llm(
        page, base_domain, overlay_root_selector,
        depth, already_explored, already_pending,
        collector=collector, purpose=purpose,
        visited_routes=visited_routes,   
        queued_routes=queued_routes,     
        already_explored_labels = already_explored_labels,
    )
    if pending:
        return pending, close_trigger
    
    if llm_ran:
        # LLM ran successfully and found nothing — trust it, don't fall back
        logger.debug(
            "[NAV_EXTRACTOR] LLM found nothing actionable for %s — skipping rules fallback",
            page.url,
        )
        return [], close_trigger

    logger.warning(
        "[NAV_EXTRACTOR] LLM path returned empty for %s "
        "(scope: %s) — falling back to rule-based collection",
        page.url,
        repr(overlay_root_selector) if overlay_root_selector else "full page",
    )
    rules_pending = await _get_pending_rules(
        page, base_domain, overlay_root_selector,
        already_explored, already_pending,
        already_explored_labels = already_explored_labels,
    )
    return rules_pending, None

def _should_skip_sample(
    descriptor:      PendingElement,
    already_clicked: set[str],
    exhaustive_mode: bool,
) -> bool:
    """
    Returns True if this element should be skipped in sampling mode.
    
    Sampling heuristic (when exhaustive_mode=False):
    - If we've already clicked 2+ elements with this exact label → skip
    - Otherwise → click it
    
    In exhaustive mode, always returns False (never skip).
    """
    if exhaustive_mode:
        return False  # Never skip in exhaustive mode
    
    # Count how many elements with this label we've already clicked
    clicks_with_this_label = sum(
        1 for sel in already_clicked 
        if descriptor.label in sel  # Rough match — selector contains label
    )
    
    # Skip if we've already clicked 2+ with this label
    return clicks_with_this_label >= 2


# ── Public API ────────────────────────────────────────────────────────────────

async def extract(
    page:                   Page,
    base_domain:            str,
    url_normalizer:         Callable,
    engine_queue:           list,
    collector=None,
    visited_routes:         set[str] | None = None,  
    queued_routes:          set[str] | None = None,
    unexpected_nav_signal:  dict | None = None,
    exhaustive_mode:        bool = False,  
) -> ExtractionResult:
    """
    Extract all interactive nav elements from the current page.

    Uses a stack-based model to handle any layered UI — modals, drawers,
    accordions, nested overlays — without framework-specific knowledge.

    Parameters
    ----------
    page           : Fully loaded Playwright page.
    base_domain    : e.g. "xebit.ai" — used for scope checks.
    url_normalizer : normalize() from url_normalizer.py (injected for testability).
    engine_queue   : Crawl engine BFS queue — URLs are returned as NavElements
                     for crawl_engine to enqueue; not written to directly here.
    visited_routes : Routes already crawled (passed to LLM + checked after navigation)
    queued_routes  : Routes queued but not yet crawled (passed to LLM + checked after navigation)

    Returns
    -------
    ExtractionResult with:
      .nav_elements     — deduplicated NavElement list for BFS queue
      .content_triggers — elements that changed visible content (tabs, accordions)
                          crawl_engine re-extracts and merges content after each one
    Never raises.
    """
    base_url    = page.url
    result_list: list[NavElement] = []
    content_triggers: list[ContentTrigger] = []
    # Tracks canonical routes already added to result_list.
    seen_canonical_results: set[str] = set()
    visited_routes = visited_routes or set()
    queued_routes = queued_routes or set()

    logger.info("[NAV_EXTRACTOR] Starting extraction on %s", base_url)

    clicked_labels: set[str] = set()
    overlay_stack: list[OverlayLevel] = []

    try:
        # ── Seed base level ───────────────────────────────────────────────────
        base_pending, _ = await _get_pending(
            page, base_domain,
            overlay_root_selector = "",
            depth                 = 0,
            already_explored      = set(),
            already_pending       = set(),
            collector             = collector,
            purpose               = "base_page",
            visited_routes        = visited_routes,  
            queued_routes         = queued_routes,   
        )

        base_level = OverlayLevel(
            trigger_selector      = "",
            trigger_label         = "base",
            overlay_root_selector = "",
        )
        base_level.pending = deque(base_pending)
        overlay_stack = [base_level]

        logger.info(
            "[NAV_EXTRACTOR] Base level seeded — %d candidates", len(base_pending)
        )

        # ── Main processing loop ──────────────────────────────────────────────
        while overlay_stack:
            current = overlay_stack[-1]
            
            # Check for unexpected navigation (signaled by crawl_engine)
            if unexpected_nav_signal and unexpected_nav_signal.get("url"):
                nav_url = unexpected_nav_signal["url"]
                if nav_url != base_url:
                    logger.warning(
                        "[NAV_EXTRACTOR] ⚠️  Unexpected navigation detected: %s → %s",
                        base_url, nav_url
                    )
                    
                    # Restore state - go back to base page and replay overlays
                    logger.info(
                        "[NAV_EXTRACTOR] Restoring state after unexpected navigation"
                    )
                    restored = await _restore_state(page, base_url, overlay_stack)
                    
                    # Clear the signal
                    unexpected_nav_signal["url"] = None
                    
                    if not restored:
                        logger.error(
                            "[NAV_EXTRACTOR] State restore failed after unexpected navigation — aborting extraction"
                        )
                        break
                    
                    # Continue from where we left off
                    logger.debug(
                        "[NAV_EXTRACTOR] State restored successfully — continuing extraction"
                    )
                    continue

            # Level exhausted
            if not current.pending:
                if len(overlay_stack) == 1:
                    logger.debug("[NAV_EXTRACTOR] Base level exhausted — done")
                    break
                logger.debug(
                    "[NAV_EXTRACTOR] Overlay '%s' exhausted — closing",
                    current.trigger_label,
                )
                closed = await _close_overlay(
                    page,
                    current.overlay_root_selector,
                    current.close_trigger,
                )
                if not closed:
                    # Overlay is still open — base page elements are blocked
                    # behind the backdrop. Navigate back to base_url to reset
                    # page state cleanly before continuing with base level.
                    logger.debug(
                        "[NAV_EXTRACTOR] Overlay close failed — "
                        "reloading base page to clear state"
                    )
                    try:
                        await page.goto(base_url, wait_until="domcontentloaded")
                        await page.wait_for_load_state("networkidle", timeout=10_000)
                        await page.wait_for_timeout(1_000)
                    except Exception:
                        pass
                overlay_stack.pop()
                continue

            # Sampling mode: skip if we've already clicked 2+ with this label
            descriptor = current.pending[0]  # Peek without popping
            if _should_skip_sample(descriptor, clicked_labels, exhaustive_mode):
                current.pending.popleft()  # Pop it
                current.explored.add(descriptor.selector)
                logger.debug(
                    "[NAV_EXTRACTOR] Sampling mode: skipping '%s' (2+ similar already clicked)",
                    descriptor.label
                )
                continue

            # Pop and process normally
            descriptor = current.pending.popleft()
            current.explored.add(descriptor.selector)
            current.explored_labels.add(descriptor.label)

            # Check for unexpected navigation before doing any work on this descriptor
            if unexpected_nav_signal and unexpected_nav_signal.get("url"):
                nav_url = unexpected_nav_signal["url"]
                if nav_url != base_url:
                    logger.warning(
                        "[NAV_EXTRACTOR] ⚠️  Unexpected navigation detected mid-loop: %s → %s — restoring",
                        base_url, nav_url,
                    )
                    unexpected_nav_signal["url"] = None
                    restored = await _restore_state(page, base_url, overlay_stack)
                    if not restored:
                        logger.error(
                            "[NAV_EXTRACTOR] State restore failed mid-loop — aborting extraction"
                        )
                        break
                    # Put the descriptor back — we haven't processed it yet
                    current.pending.appendleft(descriptor)
                    current.explored.discard(descriptor.selector)
                    current.explored_labels.discard(descriptor.label)
                    continue

            # ── nav_link / external_link: harvest href, no click needed ───────
            # If href is known: add to results immediately — crawl_engine queues it.
            # If href is null: the element is a client-side route with no href
            # attribute (e.g. a React sidebar item). Treat as expandable — click
            # it, observe the navigation, record the URL, restore state.
            if descriptor.classification in ("nav_link", "external_link"):
                if descriptor.href is not None or descriptor.is_external:
                    # NEW: Build overlay trigger chain
                    overlay_chain: list[ClickStep] = []
                    for level in overlay_stack[1:]:  # Skip base level
                        overlay_chain.append(ClickStep(
                            label         = level.trigger_label,
                            selector      = level.trigger_selector,
                            nav_path_hint = "overlay",
                            source_url    = base_url,
                        ))
                    
                    nav_el = NavElement(
                        label            = descriptor.label,
                        element_type     = descriptor.classification,
                        href             = descriptor.href,
                        canonical_route  = descriptor.canonical_route,
                        is_external      = descriptor.is_external,
                        selector         = descriptor.selector,
                        nav_path_hint    = descriptor.nav_path_hint,
                        depth            = descriptor.depth,
                        overlay_triggers = overlay_chain,  # NEW
                    )
                    result_list.append(nav_el)
                    if descriptor.canonical_route:
                        seen_canonical_results.add(descriptor.canonical_route)
                    continue
                # No href — fall through to click path to discover the route
                logger.debug(
                    "[NAV_EXTRACTOR] nav_link '%s' has no href — "
                    "clicking to discover route",
                    descriptor.label,
                )

            # ── expandable: resolve → interactability check → click → classify ─
            handle = await _resolve_descriptor(
                descriptor, page, current.overlay_root_selector
            )
            if not handle:
                continue

            if not await _is_interactable(handle, page):
                logger.debug(
                    "[NAV_EXTRACTOR] Not interactable (covered/disabled): '%s'",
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

            # Record that we clicked this label (for sampling)
            clicked_labels.add(descriptor.label)

            click_result = await _classify_click_result(page, pre_snap)

            logger.debug(
                "[NAV_EXTRACTOR] '%s' → %s",
                descriptor.label, click_result.value,
            )

            # ── NAVIGATED ─────────────────────────────────────────────────────
            if click_result == ClickResult.NAVIGATED:
                new_url = page.url
                if unexpected_nav_signal:
                    unexpected_nav_signal["url"] = None
                try:
                    canonical = normalize(new_url)
                except ValueError:
                    canonical = new_url

                # NEW: Skip if globally known (visited or queued)
                if canonical and (canonical in visited_routes or canonical in queued_routes):
                    logger.debug(
                        "[NAV_EXTRACTOR] Skipping globally known route: %s "
                        "(visited=%s, queued=%s)",
                        canonical,
                        canonical in visited_routes,
                        canonical in queued_routes,
                    )
                    restored = await _restore_state(page, base_url, overlay_stack)
                    if not restored:
                        logger.error(
                            "[NAV_EXTRACTOR] State restore failed — stopping extraction"
                        )
                        break
                    continue

                # Skip if we've already recorded this canonical route.
                # This prevents repeated table row clicks (e.g. multiple rows
                # all navigating to /demohistory/{id}) from flooding result_list
                # with duplicates — one representative click is enough.
                if canonical and canonical in seen_canonical_results:
                    logger.debug(
                        "[NAV_EXTRACTOR] Skipping duplicate canonical route: %s",
                        canonical,
                    )
                    restored = await _restore_state(page, base_url, overlay_stack)
                    if not restored:
                        logger.error(
                            "[NAV_EXTRACTOR] State restore failed — stopping extraction"
                        )
                        break
                    continue

                if canonical:
                    seen_canonical_results.add(canonical)

                # NEW: Build overlay trigger chain
                overlay_chain: list[ClickStep] = []
                for level in overlay_stack[1:]:  # Skip base level
                    overlay_chain.append(ClickStep(
                        label         = level.trigger_label,
                        selector      = level.trigger_selector,
                        nav_path_hint = "overlay",
                        source_url    = base_url,
                    ))

                result_list.append(NavElement(
                    label            = descriptor.label,
                    element_type     = "nav_link",
                    href             = new_url,
                    canonical_route  = canonical,
                    is_external      = False,
                    selector         = descriptor.selector,
                    nav_path_hint    = descriptor.nav_path_hint,
                    depth            = descriptor.depth,
                    overlay_triggers = overlay_chain,  # NEW
                ))

                logger.info(
                    "[NAV_EXTRACTOR] Navigation to %s — restoring state", new_url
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
                new_depth    = len(overlay_stack)

                new_pending, new_close_trigger = await _get_pending(
                    page, base_domain,
                    overlay_root_selector = overlay_root,
                    depth                 = new_depth,
                    already_explored      = set(),
                    already_pending       = set(),
                    collector             = collector,
                    purpose               = f"overlay:{descriptor.label}",
                    visited_routes        = visited_routes,  
                    queued_routes         = queued_routes,   
                )
                new_level = OverlayLevel(
                    trigger_selector      = descriptor.selector,
                    trigger_label         = descriptor.label,
                    overlay_root_selector = overlay_root,
                    close_trigger         = new_close_trigger,
                )
                new_level.pending = deque(new_pending)
                overlay_stack.append(new_level)

                logger.info(
                    "[NAV_EXTRACTOR] Overlay opened by '%s' "
                    "(root: '%s') — %d candidates, close_trigger: %s",
                    descriptor.label, overlay_root, len(new_pending),
                    new_close_trigger or "none",
                )

            # ── OVERLAY_CLOSED ────────────────────────────────────────────────
            elif click_result == ClickResult.OVERLAY_CLOSED:
                logger.debug(
                    "[NAV_EXTRACTOR] Overlay closed by click on '%s'",
                    descriptor.label,
                )
                if len(overlay_stack) > 1:
                    overlay_stack.pop()

            # ── DOM_EXPANDED ──────────────────────────────────────────────────
            elif click_result == ClickResult.DOM_EXPANDED:
                pending_selectors = {d.selector for d in current.pending}
                new_elements, _ = await _get_pending(
                    page, base_domain,
                    overlay_root_selector = current.overlay_root_selector,
                    depth                 = descriptor.depth,
                    already_explored      = current.explored,
                    already_pending       = pending_selectors,
                    already_explored_labels = current.explored_labels,
                    collector             = collector,
                    purpose               = f"dom_expanded:{descriptor.label}",
                    visited_routes        = visited_routes,  
                    queued_routes         = queued_routes,   
                )
                # Prepend — newly revealed items are processed immediately
                current.pending.extendleft(reversed(new_elements))

                logger.debug(
                    "[NAV_EXTRACTOR] DOM expanded by '%s' — %d new elements",
                    descriptor.label, len(new_elements),
                )

            # ── CONTENT_CHANGED ───────────────────────────────────────────────
            # Visible text changed without DOM count change or overlay —
            # this is a tab switch, accordion reveal, or filter change.
            # Record as a content_trigger so crawl_engine can re-extract
            # and merge the new content into the page record.
            elif click_result == ClickResult.CONTENT_CHANGED:
                content_triggers.append(ContentTrigger(
                    selector      = descriptor.selector,
                    label         = descriptor.label,
                    nav_path_hint = descriptor.nav_path_hint,
                ))
                logger.debug(
                    "[NAV_EXTRACTOR] Content changed by '%s' — queued for re-extraction",
                    descriptor.label,
                )

            # ── Purge repeated labels after inconsequential clicks ────────
            # Safe to purge after CONTENT_CHANGED or NOTHING — these clicks
            # revealed nothing new. DOM_EXPANDED and OVERLAY_OPENED are excluded
            # because new content may contain legitimately different elements
            # that share a label with the clicked one.
            if click_result in (ClickResult.CONTENT_CHANGED, ClickResult.NOTHING):
                before_count = len(current.pending)
                current.pending = deque(
                    el for el in current.pending
                    if el.label not in current.explored_labels
                )
                after_count = len(current.pending)
                purged = before_count - after_count
                if purged > 0:
                    logger.debug(
                        "[NAV_EXTRACTOR] Purged %d queued element(s) with label '%s' after %s",
                        purged,
                        descriptor.label,
                        click_result.value,
                    )

            # ── NOTHING ───────────────────────────────────────────────────────
            # No observable change — continue silently

    except Exception as exc:
        logger.error(
            "[NAV_EXTRACTOR] Unhandled error on %s: %s", base_url, exc
        )

    # NEW: Clean up - close all overlays before returning
    # This prevents modals from blocking subsequent navigation in crawl_engine
    while len(overlay_stack) > 1:
        level = overlay_stack[-1]
        logger.debug(
            "[NAV_EXTRACTOR] Cleanup: closing overlay '%s' before returning",
            level.trigger_label
        )
        await _close_overlay(page, level.overlay_root_selector, level.close_trigger)
        overlay_stack.pop()

    result = _deduplicate(result_list)

    mode_str = "exhaustive" if exhaustive_mode else "sampling"
    logger.info(
        "[NAV_EXTRACTOR] Extraction complete on %s (mode: %s) — "
        "%d elements (%d nav_link, %d expandable, %d external) | "
        "%d content_triggers | %d labels clicked",
        base_url, mode_str, len(result),
        sum(1 for e in result if e.element_type == "nav_link"),
        sum(1 for e in result if e.element_type == "expandable"),
        sum(1 for e in result if e.element_type == "external_link"),
        len(content_triggers),
        len(clicked_labels),
    )

    return ExtractionResult(
        nav_elements     = result,
        content_triggers = content_triggers,
    )