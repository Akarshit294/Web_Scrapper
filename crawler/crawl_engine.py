"""
crawler/crawl_engine.py
========================
The BFS orchestrator. Owns the queue, visited set, browser state, and
MongoDB writes. Calls all other modules in the correct sequence per page.
Produces the complete site map document in MongoDB.

This is the only file that:
- Manages crawl state (in_progress → complete / failed)
- Writes to MongoDB
- Owns the Playwright page object for the duration of the crawl
- Decides what to visit next
"""

import asyncio
import time
import logging
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Page

from browser import launch_browser, make_context, make_page
from database import (
    get_login_info_by_name,
    get_site_map,
    upsert_site_map,
    append_page_to_site_map,
    mark_pages_missing,
    get_first_seen,
    append_token_usage,
)
from crawler import nav_extractor, content_extractor, llm_analyzer
from crawler import dom_cleaner
from crawler.token_collector import TokenCollector
from crawler.url_normalizer import normalize
from crawler.models import QueueItem, ClickStep

logger = logging.getLogger(__name__)


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class CrawlResult:
    site_name:        str        = ""
    site_url:         str        = ""
    total_pages:      int        = 0
    new_pages:        int        = 0
    updated_pages:    int        = 0
    missing_pages:    int        = 0
    duration_seconds: float      = 0.0
    status:           str        = "complete"
    error:            str | None = None


# ── Helper utilities ──────────────────────────────────────────────────────────

def _extract_domain(url: str) -> str:
    """Extract base domain from a URL e.g. 'xebit.ai' from 'https://app.xebit.ai/...'"""
    try:
        return urlparse(url).netloc or url
    except Exception:
        return url


def _is_in_scope(url: str, base_domain: str) -> bool:
    """True if URL hostname matches or ends with base_domain."""
    try:
        host = urlparse(url).netloc
        return host == base_domain or host.endswith(f".{base_domain}")
    except Exception:
        return False


def _is_login_page(url: str) -> bool:
    """True if URL contains login/signin/sign-in/auth."""
    lower = url.lower()
    return any(kw in lower for kw in ("login", "signin", "sign-in", "/auth"))


# ── Nav listener ──────────────────────────────────────────────────────────────

def _register_nav_listener(
    page: Page,
    base_domain: str,
    unexpected_nav_signal: dict | None = None,
) -> None:
    """
    Register framenavigated listener for the full crawl session.
    
    Parameters:
    -----------
    unexpected_nav_signal : Shared mutable dict to signal nav_extractor
                            when unexpected navigation occurs.
                            Format: {"url": str | None, "base_url": str}
    """
    def _on_navigation(frame):
        if frame != page.main_frame:
            return   # ignore iframe navigations
        new_url = frame.url
        if not _is_in_scope(new_url, base_domain):
            return   # ignore out-of-scope navigations
        
        logger.debug("[CRAWL_ENGINE] Navigation detected → %s", new_url)
        
        # Signal nav_extractor if this navigation is unexpected
        # (i.e., navigated away from the page being extracted)
        if unexpected_nav_signal:
            base_url = unexpected_nav_signal.get("base_url")
            if base_url and new_url != base_url:
                unexpected_nav_signal["url"] = new_url
                logger.debug(
                    "[CRAWL_ENGINE] Unexpected navigation signaled to nav_extractor: %s → %s",
                    base_url, new_url
                )

    page.on("framenavigated", _on_navigation)


# ── Two-stage wait ────────────────────────────────────────────────────────────

async def _wait_for_stability(
    page: Page,
    pending_requests: set[str],
    polling_urls: set[str],
) -> None:
    """
    Stage 1: networkidle — wait for network to go quiet.
    Stage 2: smart wait  — DOM stability + pending requests + min content.
    """

    # Stage 1 — networkidle
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        logger.warning(
            "[CRAWL_ENGINE] networkidle timeout on %s — polling or slow page, continuing",
            page.url,
        )

    # Stage 2 — smart wait
    # STABLE_ELEMENTS: used to detect DOM stability by watching count across polls.
    # Must include elements present on ALL page types — not just dashboards.
    # Buttons and inputs are present on every React page once mounted,
    # so their count stabilising is a reliable signal even when headings are absent.
    STABLE_ELEMENTS  = (
        "h1, h2, h3, h4, th, "
        "[class*='metric'], [class*='card'], [class*='stat'], "
        "input:not([type='hidden']):not([type='submit']):not([type='radio']):not([type='checkbox']), "
        "textarea, "
        "button:not([disabled])"
    )
    # Content signal — any of these indicate the page has rendered real data.
    # Deliberately broad: Chakra/MUI apps often use <p> or <td> instead of
    # headings, so checking only h1/h2 causes permanent timeout on those pages.
    REAL_CONTENT = (
        # Headings (not skeleton/placeholder)
        "h1:not([class*='skeleton']):not([class*='placeholder']), "
        "h2:not([class*='skeleton']):not([class*='placeholder']), "
        # Table rows with actual cell content
        "tbody tr td, "
        # Common text / paragraph content not inside nav
        "main p, [class*='content'] p, "
        # Data cells / metric cards
        "[class*='card'] p, [class*='metric'] p, [class*='stat'] p, "
        # Any visible text node container that is not a nav/skeleton
        "[class*='text']:not([class*='skeleton']):not([class*='placeholder'])"
    )
    POLL_MS          = 200
    HARD_TIMEOUT_S   = 8
    STABLE_THRESHOLD = 2
    max_iterations   = int((HARD_TIMEOUT_S * 1000) / POLL_MS)

    prev_count     = -1
    stable_streak  = 0
    dom_stable     = False
    has_content    = False
    meaningful_pending: set[str] = set()

    base = _extract_domain(page.url)

    for iteration in range(max_iterations):

        # a. DOM stability
        count = await page.locator(STABLE_ELEMENTS).count()
        if count == prev_count:
            stable_streak += 1
        else:
            stable_streak = 0
        prev_count = count
        dom_stable = stable_streak >= STABLE_THRESHOLD

        # b. Pending requests — filter noise
        meaningful_pending = {
            url for url in pending_requests
            if url not in polling_urls
            and base in url
            and not any(url.endswith(ext) for ext in
                        (".png", ".jpg", ".svg", ".css", ".woff", ".woff2"))
        }
        requests_clear = len(meaningful_pending) == 0
        if not requests_clear:
            logger.debug(
                "[CRAWL_ENGINE] Waiting for %d request(s): %s",
                len(meaningful_pending),
                list(meaningful_pending)[:3],
            )

        # c. Minimum real content — not just skeletons
        real_content_count = await page.locator(REAL_CONTENT).count()
        has_content = real_content_count > 0

        # d. All three conditions met → stable
        if dom_stable and requests_clear and has_content:
            logger.debug("[CRAWL_ENGINE] Page stable after %d iterations", iteration)
            return

        await asyncio.sleep(POLL_MS / 1000)

    logger.warning(
        "[CRAWL_ENGINE] DOM never fully stabilised on %s — "
        "dom_stable=%s, pending=%d, has_content=%s — extracting anyway",
        page.url, dom_stable, len(meaningful_pending), has_content,
    )


# ── Navigation ────────────────────────────────────────────────────────────────

async def _navigate_to(
    page: Page,
    item: QueueItem,
    base_domain: str,
    pending_requests: set[str],
    polling_urls: set[str],
) -> bool:
    """
    Replay the click_path to reach the target page.
    Falls back to page.goto() when click_path is empty.
    Returns True if navigation succeeded, False otherwise.

    Overlay-aware: after each click step, detects whether an overlay opened
    (e.g. a modal that must be clicked through to reach the target page).
    Waits for overlay content to render before proceeding to next step.
    """

    # No click_path — direct goto
    if not item.click_path:
        if item.url:
            try:
                await page.goto(item.url, wait_until="domcontentloaded")
                await _wait_for_stability(page, pending_requests, polling_urls)
                return True
            except Exception as exc:
                logger.warning(
                    "[CRAWL_ENGINE] goto failed for %s: %s", item.url, exc
                )
                return False
        return False

    # Replay click_path step by step
    for step in item.click_path:

        # 1. Ensure we're on the right source page for this step
        try:
            current_canonical = normalize(page.url)
            step_canonical    = normalize(step.source_url)
        except ValueError:
            current_canonical = page.url
            step_canonical    = step.source_url

        if current_canonical != step_canonical:
            logger.debug(
                "[CRAWL_ENGINE] Need to be on %s first", step.source_url
            )
            try:
                await page.goto(step.source_url, wait_until="domcontentloaded")
                await _wait_for_stability(page, pending_requests, polling_urls)
            except Exception as exc:
                logger.warning(
                    "[CRAWL_ENGINE] Could not reach source %s: %s",
                    step.source_url, exc,
                )
                return False

        # 2. Snapshot before click — to detect overlay opening
        try:
            pre_snap = await page.evaluate("""
                () => {
                    let overlays = 0;
                    document.querySelectorAll(
                        '[role="dialog"],[role="alertdialog"],[aria-modal="true"]'
                    ).forEach(el => {
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') overlays++;
                    });
                    return { overlays };
                }
            """)
            overlay_count_before = pre_snap.get("overlays", 0)
        except Exception:
            overlay_count_before = 0

        # 3. Find element and click
        url_before = page.url
        try:
            locator = page.locator(step.selector).first
            
            # DEBUG: Check if element exists at all
            element_count = await page.locator(step.selector).count()
            logger.debug(
                "[CRAWL_ENGINE] DEBUG: selector='%s' label='%s' found %d element(s)",
                step.selector, step.label, element_count
            )
            
            # DEBUG: Check page state
            page_state = await page.evaluate("""
                () => {
                    let overlays = 0;
                    document.querySelectorAll('[role="dialog"], [aria-modal="true"]').forEach(el => {
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') overlays++;
                    });
                    return {
                        url: location.href,
                        overlays: overlays,
                        bodyText: document.body?.innerText?.substring(0, 200) || ''
                    };
                }
            """)
            logger.debug(
                "[CRAWL_ENGINE] DEBUG: page_url='%s' overlays=%d body_preview='%s...'",
                page_state.get('url'),
                page_state.get('overlays', 0),
                page_state.get('bodyText', '')[:50]
            )
            
            # DEBUG: If element exists, check why it's not visible
            if element_count > 0:
                visibility_info = await page.locator(step.selector).first.evaluate("""
                    el => {
                        const rect = el.getBoundingClientRect();
                        const style = window.getComputedStyle(el);
                        return {
                            display: style.display,
                            visibility: style.visibility,
                            opacity: style.opacity,
                            width: rect.width,
                            height: rect.height,
                            top: rect.top,
                            left: rect.left,
                            hasOffsetParent: el.offsetParent !== null,
                            innerHTML: el.innerHTML?.substring(0, 100) || ''
                        };
                    }
                """)
                logger.debug(
                    "[CRAWL_ENGINE] DEBUG: element_state=%s",
                    visibility_info
                )
            
            # Now check visibility
            if not await locator.is_visible(timeout=3_000):
                logger.error(
                    "[CRAWL_ENGINE] ❌ Element NOT VISIBLE after debug checks:\n"
                    "  selector: %s\n"
                    "  label: %s\n"
                    "  found: %d elements\n"
                    "  page_url: %s\n"
                    "  overlays: %d",
                    step.selector, step.label, element_count,
                    page_state.get('url'), page_state.get('overlays', 0)
                )
                return False
            
            logger.debug("[CRAWL_ENGINE] ✅ Element is visible, clicking now")
            await locator.click()
        except Exception as exc:
            logger.error(
                "[CRAWL_ENGINE] Click failed on %s: %s", step.label, exc
            )
            return False

        # 4. Wait — overlay-aware
        # If an overlay opened, wait for networkidle so its content loads
        
        # NEW: Give React portals time to mount before checking overlay count
        # This ensures the modal has appeared in the DOM before we snapshot
        try:
            await page.wait_for_selector(
                '[role="dialog"], [aria-modal="true"]',
                state="visible",
                timeout=2_000,  # Wait up to 2s for modal to appear
            )
            logger.debug(
                "[CRAWL_ENGINE] Dialog detected after clicking '%s'", step.label
            )
        except Exception:
            # No dialog appeared within 2s — might be a regular navigation
            pass

        # NOW check overlay count
        try:
            post_snap = await page.evaluate("""
                () => {
                    let overlays = 0;
                    document.querySelectorAll(
                        '[role="dialog"],[role="alertdialog"],[aria-modal="true"]'
                    ).forEach(el => {
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') overlays++;
                    });
                    return { overlays };
                }
            """)
            overlay_count_after = post_snap.get("overlays", 0)
        except Exception:
            overlay_count_after = overlay_count_before

        if overlay_count_after > overlay_count_before:
            # Overlay opened — wait for its content to fully load
            logger.debug(
                "[CRAWL_ENGINE] Overlay opened during click_path step '%s' — "
                "waiting for networkidle",
                step.label,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
                # NEW: Additional wait for React portals to fully mount
                await page.wait_for_timeout(1_000)
            except Exception:
                await page.wait_for_timeout(1_500)
        else:
            await _wait_for_stability(page, pending_requests, polling_urls)

        # 5. Verify — URL unchanged on last step may be a JS view change
        if page.url == url_before and step == item.click_path[-1]:
            logger.debug(
                "[CRAWL_ENGINE] URL unchanged after click — accepting as view change"
            )

    return True

# ── Public API ────────────────────────────────────────────────────────────────

async def run_crawl(
    site_name: str,
    browser=None,
    context=None,
    page: Page | None = None,
    exhaustive_mode: bool = False,
    heuristic_urls: bool = False,
) -> CrawlResult:
    """
    Run a full BFS crawl for the given registered site.

    Parameters
    ----------
    site_name : Matches the `name` field in scraper.login_info.

    Returns
    -------
    CrawlResult dataclass with counts and status.
    Never raises — exceptions are caught and returned as status="failed".
    """
    start_time      = time.time()
    crawl_start_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logger.info(
        "[CRAWL_ENGINE] Crawl starting for site: %s (exhaustive_mode=%s)",
        site_name, exhaustive_mode
    )

    # ── 1. Load credentials ───────────────────────────────────────────────────
    profile = await get_login_info_by_name(site_name)
    if not profile:
        msg = f"No registered site: {site_name}. Run register_creds.py first."
        logger.error("[CRAWL_ENGINE] %s", msg)
        return CrawlResult(status="failed", error=msg)

    site_url    = profile["site_url"]
    base_domain = _extract_domain(site_url)

    # ── 2. Load previous crawl for diffing ────────────────────────────────────
    previous_doc = await get_site_map(site_name)
    previously_seen: set[str] = set()
    if previous_doc:
        previously_seen = {
            p["canonical_route"]
            for p in previous_doc.get("pages", [])
        }

    # ── 2b. Configure URL normalizer based on heuristic flag ──────────────────
    from functools import partial
    url_normalizer = partial(normalize, heuristic=heuristic_urls)
    
    logger.info(
        "[CRAWL_ENGINE] URL normalization mode: %s",
        "heuristic (deduplicating patterns)" if heuristic_urls else "strict"
    )

    # ── 3. Mark crawl in_progress ─────────────────────────────────────────────
    await upsert_site_map(site_name, site_url, {
        "crawl_status":    "in_progress",
        "last_crawled_at": datetime.now(timezone.utc),
        "pages":           [],
    })

    # ── 4. Browser session ────────────────────────────────────────────────────
    # If browser/context/page passed in (from main.py after login/restore),
    # use them directly — no need to open a new browser or reload session from DB.
    # If not passed in, open a fresh browser from the saved playwright_state.
    owns_browser = browser is None   # track whether we should close it

    try:
        async with async_playwright() as p:
            token_store: dict = {}

            if owns_browser:
                # Standalone mode — open browser from saved DB session
                browser = await launch_browser(p)
                context = await make_context(
                    browser,
                    storage_state=profile.get("playwright_state"),
                )
                page = await make_page(context, token_store)

            # Create signal object for unexpected navigation
            # Will be updated per-page before each extract() call
            unexpected_nav_signal = {"url": None, "base_url": None}
            _register_nav_listener(page, base_domain, unexpected_nav_signal)

            # Request tracking
            pending_requests: set[str]      = set()
            request_counts:  dict[str, int] = {}
            polling_urls:    set[str]       = set()

            def _on_request(request):
                url = request.url
                request_counts[url] = request_counts.get(url, 0) + 1
                if request_counts[url] > 1:
                    polling_urls.add(url)
                    pending_requests.discard(url)
                else:
                    pending_requests.add(url)

            page.on("request",       lambda r: _on_request(r))
            page.on("response",      lambda r: pending_requests.discard(r.url))
            page.on("requestfailed", lambda r: pending_requests.discard(r.url))

            # ── 5. Navigate to starting URL ───────────────────────────────────
            # Only goto site_url if we opened the browser ourselves.
            # If browser was passed in, caller already navigated post-login —
            # use the current page URL as the crawl starting point.
            if owns_browser:
                await page.goto(site_url, wait_until="domcontentloaded")
                await _wait_for_stability(page, pending_requests, polling_urls)

                if _is_login_page(page.url):
                    msg = "Session expired. Run: uv run python main.py <site>"
                    logger.error("[CRAWL_ENGINE] %s", msg)
                    await browser.close()
                    return CrawlResult(
                        site_name=site_name,
                        site_url=site_url,
                        status="failed",
                        error=msg,
                    )

            logger.info("[CRAWL_ENGINE] Session verified on %s", page.url)

            # ── 6. Initialise BFS ─────────────────────────────────────────────
            visited:           set[str]       = set()
            # Tracks canonicals already in the queue — prevents re-queuing
            # the same route discovered from a different (worse) click_path.
            # BFS is breadth-first: the first discovery always has the
            # shortest/cleanest click_path. Subsequent discoveries from
            # deeper pages (e.g. sidebar re-found from createagents via modal)
            # would overwrite with a longer, modal-dependent path.
            queued_canonicals: set[str]       = set()
            queue:             list[QueueItem] = []
            pages_found:       list[dict]     = []
            external_links:    list[dict]     = []

            # Seed from current page — avoids redundant navigation when
            # browser is passed in already on authenticated landing page.
            start_url = page.url
            try:
                start_canonical = url_normalizer(start_url)
            except ValueError:
                start_canonical = "/"

            logger.info("[CRAWL_ENGINE] BFS seeded from %s", start_url)

            queue.append(QueueItem(
                url              = start_url,
                canonical        = start_canonical,
                nav_path         = [],
                click_path       = [],
                source_url       = start_url,
                element_label    = "root",
                element_selector = "",
            ))
            queued_canonicals.add(start_canonical)

            # ── 7. BFS loop ───────────────────────────────────────────────────
            while queue:
                item = queue.pop(0)   # FIFO — breadth first

                # Resolve canonical
                try:
                    canonical = item.canonical or url_normalizer(item.url or page.url)
                except ValueError:
                    canonical = item.url or page.url

                if canonical in visited:
                    continue

                # ── 7a. Navigate ──────────────────────────────────────────────
                logger.info(
                    "[CRAWL_ENGINE] Visiting [%d] %s",
                    len(visited) + 1, canonical,
                )

                nav_success = await _navigate_to(
                    page, item, base_domain, pending_requests, polling_urls
                )
                if not nav_success:
                    logger.warning(
                        "[CRAWL_ENGINE] Navigation failed for %s — skipping",
                        canonical,
                    )
                    continue

                # Re-check after navigation — JS routes may resolve differently
                try:
                    actual_canonical = url_normalizer(page.url)
                except ValueError:
                    actual_canonical = page.url

                if actual_canonical in visited:
                    logger.debug(
                        "[CRAWL_ENGINE] %s already visited — skipping",
                        actual_canonical,
                    )
                    continue

                visited.add(actual_canonical)

                # ── Per-page token collector ──────────────────────────────────
                # Created fresh for each page — accumulates all LLM call costs
                # (classifier base page, classifier overlays, analyzer summary).
                # Appended to token_usage array in MongoDB after page is written.
                collector = TokenCollector()

                # ── 7b. nav_extractor ─────────────────────────────────────────
                # Create shared signal for unexpected navigation detection
                # Updated by crawl_engine's listener, checked by nav_extractor
                unexpected_nav_signal["url"] = None
                unexpected_nav_signal["base_url"] = page.url

                
                extraction = None
                try:
                    extraction = await nav_extractor.extract(
                        page                   = page,
                        base_domain            = base_domain,
                        url_normalizer         = url_normalizer,
                        engine_queue           = queue,
                        collector              = collector,
                        visited_routes         = visited,          
                        queued_routes          = queued_canonicals,
                        unexpected_nav_signal  = unexpected_nav_signal,
                        exhaustive_mode        = exhaustive_mode, 
                    )
                except Exception as exc:
                    logger.error(
                        "[CRAWL_ENGINE] nav_extractor error on %s: %s",
                        actual_canonical, exc,
                    )

                nav_elements     = extraction.nav_elements     if extraction else []
                content_triggers = extraction.content_triggers if extraction else []

                for el in nav_elements:
                    if el.element_type == "nav_link":
                        el_canonical = el.canonical_route
                        if (el_canonical
                                and el_canonical not in visited
                                and el_canonical not in queued_canonicals):
                            
                            # NEW: Build full click_path including overlay triggers
                            full_click_path = item.click_path + el.overlay_triggers + [ClickStep(
                                label         = el.label,
                                selector      = el.selector,
                                nav_path_hint = el.nav_path_hint,
                                source_url    = page.url,
                            )]
                            
                            queue.append(QueueItem(
                                url              = el.href,
                                canonical        = el_canonical,
                                nav_path         = item.nav_path + [el.label],
                                click_path       = full_click_path,  # Use the full path
                                source_url       = page.url,
                                element_label    = el.label,
                                element_selector = el.selector,
                            ))
                            queued_canonicals.add(el_canonical)

                    elif el.element_type == "external_link":
                        external_links.append({
                            "label":    el.label,
                            "url":      el.href,
                            "found_on": actual_canonical,
                        })

                # ── 7c. dom_cleaner — collect all interactive element labels ──
                # These are stored in full_content.interactive_elements so that
                # every nav item, tab, accordion header, and button is documented
                # even if clicking it produced no navigation or DOM change.
                interactive_labels: list[str] = []
                try:
                    dom_elements = await dom_cleaner.extract_elements(page)
                    interactive_labels = list(dict.fromkeys(
                        el.label for el in dom_elements if el.label
                    ))
                except Exception as exc:
                    logger.warning(
                        "[CRAWL_ENGINE] dom_cleaner error on %s: %s",
                        actual_canonical, exc,
                    )

                # ── 7d. content_extractor — initial extraction ────────────────
                content = None
                try:
                    content = await content_extractor.extract(
                        page,
                        interactive_elements=interactive_labels,
                    )
                except Exception as exc:
                    logger.error(
                        "[CRAWL_ENGINE] content_extractor error on %s: %s",
                        actual_canonical, exc,
                    )

                # ── 7e. content_triggers — re-extract after each tab/accordion ─
                # Each trigger changed visible content (CONTENT_CHANGED result).
                # Click it, re-extract, merge into content. Zero extra LLM calls.
                if content and content_triggers:
                    for trigger in content_triggers:
                        try:
                            locator = page.locator(trigger.selector).first
                            if not await locator.is_visible(timeout=1_000):
                                continue

                            url_before = page.url

                            await locator.click()
                            try:
                                await page.wait_for_load_state(
                                    "networkidle", timeout=5_000
                                )
                            except Exception:
                                await page.wait_for_timeout(400)

                            # ← Guard: if click navigated away, go back and skip
                            if page.url != url_before:
                                logger.debug(
                                    "[CRAWL_ENGINE] Content trigger '%s' navigated to %s — going back",
                                    trigger.label, page.url,
                                )
                                try:
                                    await page.go_back()
                                    await page.wait_for_load_state("networkidle", timeout=10_000)
                                    await page.wait_for_timeout(1_000)
                                except Exception:
                                    pass
                                continue  # ← skip re-extraction for this trigger

                            new_content = await content_extractor.extract_after_trigger(page)
                            content = content_extractor.merge(content, new_content)

                            logger.debug(
                                "[CRAWL_ENGINE] Content re-extracted after trigger '%s'",
                                trigger.label,
                            )
                        except Exception as exc:
                            logger.debug(
                                "[CRAWL_ENGINE] Trigger re-extraction failed for '%s': %s",
                                trigger.label, exc,
                            )
                            continue

                # ── 7f. llm_analyzer — one call on fully merged content ────────
                one_liner = ""
                if content:
                    try:
                        one_liner = await llm_analyzer.analyze(
                            content,
                            collector=collector,
                        )
                    except Exception as exc:
                        logger.error(
                            "[CRAWL_ENGINE] llm_analyzer error on %s: %s",
                            actual_canonical, exc,
                        )

                # ── 7g. Build and persist page doc ────────────────────────────
                now    = datetime.now(timezone.utc)
                is_new = actual_canonical not in previously_seen

                page_doc = {
                    "canonical_route": actual_canonical,
                    "raw_url":         page.url,
                    "title":           content.title if content else "",
                    "nav_path":        item.nav_path,
                    "click_path":      [asdict(step) for step in item.click_path],
                    "one_liner":       one_liner,
                    "full_content":    asdict(content) if content else {},
                    "external_links":  [
                        e for e in external_links
                        if e["found_on"] == actual_canonical
                    ],
                    "status":          "active",
                    "first_seen_at":   now if is_new else await get_first_seen(
                        previous_doc, actual_canonical
                    ),
                    "last_seen_at":    now,
                    "token_usage":     [],  # initialised as empty array; $push fills it
                }
                pages_found.append(page_doc)

                # Incremental write — crash-safe
                try:
                    await append_page_to_site_map(site_name, page_doc)
                except Exception as exc:
                    logger.error(
                        "[CRAWL_ENGINE] MongoDB write failed for %s: %s",
                        actual_canonical, exc,
                    )

                # Append token usage — separate $push so it never overwrites
                # previous crawl records (append-only history per page).
                try:
                    usage_record = collector.to_dict(crawl_date=crawl_start_iso)
                    await append_token_usage(
                        site_name, actual_canonical, usage_record
                    )
                    logger.debug(
                        "[CRAWL_ENGINE] 💰 %s | calls=%d | cost=$%.6f",
                        actual_canonical,
                        usage_record["call_count"],
                        usage_record["total_cost_usd"],
                    )
                except Exception as exc:
                    logger.warning(
                        "[CRAWL_ENGINE] token_usage write failed for %s: %s",
                        actual_canonical, exc,
                    )

                logger.info(
                    "[CRAWL_ENGINE] ✅ %s | nav:%d | %s...",
                    actual_canonical,
                    len(nav_elements),
                    one_liner[:60],
                )

            # ── 8. Diff against previous crawl ────────────────────────────────
            found_canonicals = {p["canonical_route"] for p in pages_found}
            missing          = previously_seen - found_canonicals

            if missing:
                try:
                    await mark_pages_missing(site_name, missing)
                    logger.info(
                        "[CRAWL_ENGINE] %d pages marked missing: %s",
                        len(missing), missing,
                    )
                except Exception as exc:
                    logger.error(
                        "[CRAWL_ENGINE] Failed to mark missing pages: %s", exc
                    )

            # ── 9. Finalise ───────────────────────────────────────────────────
            duration      = round(time.time() - start_time, 2)
            new_count     = sum(
                1 for p in pages_found
                if p["canonical_route"] not in previously_seen
            )
            updated_count = sum(
                1 for p in pages_found
                if p["canonical_route"] in previously_seen
            )

            try:
                await upsert_site_map(site_name, site_url, {
                    "crawl_status":     "complete",
                    "last_crawled_at":  datetime.now(timezone.utc),
                    "crawl_duration_s": duration,
                    "total_pages":      len(pages_found),
                })
            except Exception as exc:
                logger.error(
                    "[CRAWL_ENGINE] Failed to finalise site_map doc: %s", exc
                )

            if owns_browser:
                await browser.close()

            result = CrawlResult(
                site_name        = site_name,
                site_url         = site_url,
                total_pages      = len(pages_found),
                new_pages        = new_count,
                updated_pages    = updated_count,
                missing_pages    = len(missing),
                duration_seconds = duration,
                status           = "complete",
                error            = None,
            )

            logger.info(
                "[CRAWL_ENGINE] 🎉 Crawl complete — "
                "%d pages | %d new | %d updated | %d missing | %ss",
                result.total_pages, result.new_pages,
                result.updated_pages, result.missing_pages,
                duration,
            )
            return result

    except Exception as exc:
        duration = round(time.time() - start_time, 2)
        logger.error("[CRAWL_ENGINE] Crawl failed: %s", exc)

        # Save partial data with failed status
        try:
            await upsert_site_map(site_name, site_url, {
                "crawl_status":     "failed",
                "last_crawled_at":  datetime.now(timezone.utc),
                "crawl_duration_s": duration,
            })
        except Exception:
            pass

        return CrawlResult(
            site_name        = site_name,
            site_url         = site_url,
            duration_seconds = duration,
            status           = "failed",
            error            = str(exc),
        )