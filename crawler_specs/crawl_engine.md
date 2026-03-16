# crawl_engine.py — Specification

---

## Responsibility

The orchestrator. Owns the BFS queue, visited set, browser state, and
MongoDB writes. Calls all other modules in the correct sequence per page.
Produces the complete site map document in MongoDB.

**This is the only file that:**
- Manages crawl state (in_progress → complete / failed)
- Writes to MongoDB
- Owns the Playwright page object for the duration of the crawl
- Decides what to visit next

---

## Public API

```python
async def run_crawl(site_name: str) -> CrawlResult:
```

### Input
- `site_name` — matches the `name` field in `scraper.login_info`
  (registered via `register_creds.py`)

### Output
```python
@dataclass
class CrawlResult:
    site_name: str
    site_url: str
    total_pages: int
    new_pages: int        # pages not seen in previous crawl
    updated_pages: int    # pages seen before, re-crawled now
    missing_pages: int    # pages in previous crawl not found this time
    duration_seconds: float
    status: str           # "complete" | "failed"
    error: str | None     # set if status == "failed"
```

### Called by
```python
# main.py
from crawler.crawl_engine import run_crawl
result = await run_crawl(site_name)
```

---

## Data Structures

### QueueItem
```python
@dataclass
class QueueItem:
    url: str | None          # known href, None if JS-only element
    canonical: str | None    # pre-normalized if url is known, else None
    nav_path: list[str]      # breadcrumb labels e.g. ["Dashboard", "Billing"]
    click_path: list[ClickStep]  # exact replay sequence to reach this page
    source_url: str          # page where this element was discovered
    element_label: str       # human label of element that leads here
    element_selector: str    # stable CSS selector to re-find element
```

### ClickStep
```python
@dataclass
class ClickStep:
    label: str           # human label e.g. "Billing"
    selector: str        # CSS selector to find this element
    nav_path_hint: str   # context e.g. "Sidebar > Billing"
    source_url: str      # must be on this page before clicking
```

### PageDoc (stored in MongoDB per page)
```python
{
    "canonical_route":  str,        # "/billing/invoices"
    "raw_url":          str,        # "https://xebit.ai/billing/invoices"
    "title":            str,
    "nav_path":         list[str],  # ["Dashboard", "Billing", "Invoices"]
    "click_path":       list[dict], # serialized ClickStep list
    "one_liner":        str,        # from llm_analyzer
    "full_content":     dict,       # serialized PageContent from content_extractor
    "external_links":   list[dict], # [{"label": ..., "url": ...}]
    "status":           str,        # "active" | "missing"
    "first_seen_at":    datetime,
    "last_seen_at":     datetime,
}
```

---

## MongoDB Document Structure

Collection: `site_maps` (one doc per site)

```python
{
    "site_name":        str,
    "site_url":         str,
    "crawl_status":     str,   # "in_progress" | "complete" | "failed"
    "last_crawled_at":  datetime,
    "crawl_duration_s": float,
    "total_pages":      int,
    "pages":            list[PageDoc]
}
```

Upserted by `site_name` — re-crawl overwrites the same document.

---

## Two-Stage Wait

Called after every navigation before any extractor runs.
Lives in crawl engine, shared by both nav_extractor and content_extractor.

```python
async def _wait_for_stability(page: Page):
    """
    Stage 1: networkidle — wait for network to go quiet
    Stage 2: smart wait  — DOM stability + pending requests + min content
    """

    # Stage 1 — networkidle
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except TimeoutError:
        logger.warning(f"[CRAWL_ENGINE] networkidle timeout on {page.url} — polling or slow page, continuing")

    # Stage 2 — smart wait
    STABLE_ELEMENTS   = "h1, h2, h3, h4, th, [class*='metric'], [class*='card'], [class*='stat']"
    REAL_CONTENT      = (
        "h1:not([class*='skeleton']):not([class*='placeholder']), "
        "h2:not([class*='skeleton']):not([class*='placeholder'])"
    )
    POLL_MS           = 200
    HARD_TIMEOUT_S    = 8
    STABLE_THRESHOLD  = 2
    max_iterations    = int((HARD_TIMEOUT_S * 1000) / POLL_MS)

    prev_count     = -1
    stable_streak  = 0

    for iteration in range(max_iterations):

        # a. DOM stability
        count = await page.locator(STABLE_ELEMENTS).count()
        if count == prev_count:
            stable_streak += 1
        else:
            stable_streak = 0
        prev_count = count
        dom_stable = stable_streak >= STABLE_THRESHOLD

        # b. Pending requests check — filter out noise
        base = _extract_domain(page.url)
        meaningful_pending = {
            url for url in pending_requests
            if url not in polling_urls                  # not polling
            and base in url                             # same domain only
            and not any(url.endswith(ext) for ext in   # not static assets
                [".png", ".jpg", ".svg", ".css", ".woff", ".woff2"])
        }
        requests_clear = len(meaningful_pending) == 0
        if not requests_clear:
            logger.debug(
                f"[CRAWL_ENGINE] Waiting for {len(meaningful_pending)} request(s): "
                f"{list(meaningful_pending)[:3]}"
            )

        # c. Minimum real content — not just skeletons
        real_content_count = await page.locator(REAL_CONTENT).count()
        has_content = real_content_count > 0

        # d. Stable if all three conditions met
        if dom_stable and requests_clear and has_content:
            logger.debug(f"[CRAWL_ENGINE] Page stable after {iteration} iterations")
            return

        await asyncio.sleep(POLL_MS / 1000)

    logger.warning(
        f"[CRAWL_ENGINE] DOM never fully stabilised on {page.url} — "
        f"dom_stable={dom_stable}, pending={len(meaningful_pending)}, "
        f"has_content={has_content} — extracting anyway"
    )
```

---

## framenavigated Event Listener

Registered once at crawl start. Runs for the entire session.

```python
def _register_nav_listener(page: Page, base_domain: str):
    def _on_navigation(frame):
        if frame != page.main_frame:
            return   # ignore iframe navigations
        new_url = frame.url
        if not _is_in_scope(new_url, base_domain):
            return   # ignore out-of-scope navigations
        # Update engine's current_url tracker
        engine_state.current_url = new_url
        logger.debug(f"[CRAWL_ENGINE] Navigation detected → {new_url}")

    page.on("framenavigated", _on_navigation)
```

`_is_in_scope` checks that the URL's hostname matches or is a subdomain
of `base_domain`. External navigations are caught here but not acted on —
the extractor's local URL check handles the go_back() logic.

---

## Navigation Strategy (Click-Based)

The engine navigates to new pages by **clicking elements**, not `page.goto()`.
This handles JS-driven routes that have no real href.

```python
async def _navigate_to(
    page: Page,
    item: QueueItem,
    base_domain: str
) -> bool:
    """
    Replay the click_path to reach the target page.
    Returns True if navigation succeeded, False otherwise.
    """
    for step in item.click_path:
        # 1. Ensure we're on the right source page for this step
        current_canonical = normalize(page.url)
        step_canonical = normalize(step.source_url)

        if current_canonical != step_canonical:
            logger.debug(f"[CRAWL_ENGINE] Need to be on {step.source_url} first")
            # Navigate to source page using its own click_path (recursive)
            # For root-level elements, source is always the starting URL
            # so a simple goto is safe here
            await page.goto(step.source_url, wait_until="domcontentloaded")
            await _wait_for_stability(page)

        # 2. Find the element by its stored selector
        url_before = page.url
        try:
            locator = page.locator(step.selector).first
            if not await locator.is_visible():
                logger.warning(f"[CRAWL_ENGINE] Element not visible: {step.label}")
                return False
            await locator.click()
        except Exception as e:
            logger.warning(f"[CRAWL_ENGINE] Click failed on {step.label}: {e}")
            return False

        # 3. Wait for result
        await _wait_for_stability(page)

        # 4. Verify navigation happened
        if page.url == url_before and step == item.click_path[-1]:
            # Last step didn't change URL — may be JS view change
            # Accept it — content_extractor will verify content changed
            logger.debug(f"[CRAWL_ENGINE] URL unchanged after click — accepting as view change")

    return True
```

---

## Core BFS Loop

```python
async def run_crawl(site_name: str) -> CrawlResult:
    start_time = time.time()

    # ── 1. Load credentials and session ──────────────────────────────────────
    profile = await _get_login_info(site_name)
    if not profile:
        raise ValueError(f"No registered site: {site_name}. Run register_creds.py first.")

    site_url   = profile["site_url"]
    base_domain = _extract_domain(site_url)

    # ── 2. Load previous crawl data for diffing ───────────────────────────────
    previous_doc = await _get_site_map(site_name)
    previously_seen = set()
    if previous_doc:
        previously_seen = {p["canonical_route"] for p in previous_doc.get("pages", [])}

    # ── 3. Mark crawl as in_progress in MongoDB ───────────────────────────────
    await _upsert_site_map(site_name, site_url, {
        "crawl_status": "in_progress",
        "last_crawled_at": datetime.now(timezone.utc),
        "pages": []
    })

    # ── 4. Start browser session ──────────────────────────────────────────────
    async with async_playwright() as p:
        browser, context = await _make_context(p, storage_state=profile.get("playwright_state"))
        page = await _make_page(context)

        _register_nav_listener(page, base_domain)

        # Request tracking — shared across entire crawl session
        pending_requests: set[str]   = set()
        request_counts:  dict[str, int] = {}
        polling_urls:    set[str]    = set()

        def _on_request(request):
            url = request.url
            request_counts[url] = request_counts.get(url, 0) + 1
            if request_counts[url] > 1:
                polling_urls.add(url)         # seen twice → polling, stop waiting
                pending_requests.discard(url)
            else:
                pending_requests.add(url)

        page.on("request",       lambda r: _on_request(r))
        page.on("response",      lambda r: pending_requests.discard(r.url))
        page.on("requestfailed", lambda r: pending_requests.discard(r.url))

        # ── 5. Navigate to starting URL ───────────────────────────────────────
        await page.goto(site_url, wait_until="domcontentloaded")
        await _wait_for_stability(page)

        # Verify session is valid — not on login page
        if _is_login_page(page.url):
            logger.error("[CRAWL_ENGINE] Session expired. Run: uv run python main.py <site>")
            await browser.close()
            return CrawlResult(status="failed", error="Session expired")

        # ── 6. Initialise BFS structures ──────────────────────────────────────
        visited:  set[str]            = set()
        queue:    list[QueueItem]     = []
        pages_found: list[PageDoc]    = []
        external_links: list[dict]    = []

        # Seed queue with starting page
        start_canonical = normalize(site_url)
        queue.append(QueueItem(
            url=site_url,
            canonical=start_canonical,
            nav_path=[],
            click_path=[],
            source_url=site_url,
            element_label="root",
            element_selector=""
        ))

        # ── 7. BFS Loop ───────────────────────────────────────────────────────
        while queue:
            item = queue.pop(0)   # FIFO — breadth first

            # Skip if already visited
            canonical = item.canonical or normalize(item.url or page.url)
            if canonical in visited:
                continue

            # ── 7a. Navigate ──────────────────────────────────────────────────
            logger.info(f"[CRAWL_ENGINE] Visiting [{len(visited)+1}] {canonical}")
            nav_success = await _navigate_to(page, item, base_domain)
            if not nav_success:
                logger.warning(f"[CRAWL_ENGINE] Could not reach {canonical} — skipping")
                continue

            # Re-check canonical after navigation (JS routes may resolve differently)
            actual_canonical = normalize(page.url)
            if actual_canonical in visited:
                logger.debug(f"[CRAWL_ENGINE] {actual_canonical} already visited — skipping")
                continue

            visited.add(actual_canonical)

            # ── 7b. Two-stage wait already done inside _navigate_to ───────────

            # ── 7c. Run nav_extractor ─────────────────────────────────────────
            nav_elements = await nav_extractor.extract(
                page=page,
                base_domain=base_domain,
                url_normalizer=normalize,
                engine_queue=queue
            )

            # Add discovered nav links to queue
            for el in nav_elements:
                if el.element_type == "nav_link":
                    el_canonical = el.canonical_route
                    if el_canonical and el_canonical not in visited:
                        queue.append(QueueItem(
                            url=el.href,
                            canonical=el_canonical,
                            nav_path=item.nav_path + [el.label],
                            click_path=item.click_path + [ClickStep(
                                label=el.label,
                                selector=el.selector,
                                nav_path_hint=el.nav_path_hint,
                                source_url=page.url
                            )],
                            source_url=page.url,
                            element_label=el.label,
                            element_selector=el.selector
                        ))

                elif el.element_type == "external_link":
                    external_links.append({
                        "label": el.label,
                        "url": el.href,
                        "found_on": actual_canonical
                    })

            # ── 7d. Run content_extractor ─────────────────────────────────────
            content = await content_extractor.extract(page)

            # ── 7e. Run llm_analyzer ──────────────────────────────────────────
            one_liner = await llm_analyzer.analyze(content)

            # ── 7f. Build page doc ────────────────────────────────────────────
            now = datetime.now(timezone.utc)
            is_new = actual_canonical not in previously_seen

            page_doc = {
                "canonical_route":  actual_canonical,
                "raw_url":          page.url,
                "title":            content.title,
                "nav_path":         item.nav_path,
                "click_path":       [asdict(step) for step in item.click_path],
                "one_liner":        one_liner,
                "full_content":     asdict(content),
                "external_links":   [e for e in external_links if e["found_on"] == actual_canonical],
                "status":           "active",
                "first_seen_at":    now if is_new else _get_first_seen(previous_doc, actual_canonical),
                "last_seen_at":     now,
            }
            pages_found.append(page_doc)

            # ── 7g. Persist progress to MongoDB after each page ───────────────
            # Write incrementally — if crawl fails midway, partial data is saved
            await _append_page_to_site_map(site_name, page_doc)

            logger.info(
                f"[CRAWL_ENGINE] ✅ {actual_canonical} | "
                f"nav:{len(nav_elements)} | one_liner: {one_liner[:50]}..."
            )

        # ── 8. Diff against previous crawl ────────────────────────────────────
        found_canonicals = {p["canonical_route"] for p in pages_found}
        missing = previously_seen - found_canonicals
        if missing:
            await _mark_pages_missing(site_name, missing)
            logger.info(f"[CRAWL_ENGINE] {len(missing)} pages marked missing: {missing}")

        # ── 9. Finalise ───────────────────────────────────────────────────────
        duration = round(time.time() - start_time, 2)
        new_count     = sum(1 for p in pages_found if p["canonical_route"] not in previously_seen)
        updated_count = sum(1 for p in pages_found if p["canonical_route"] in previously_seen)

        await _upsert_site_map(site_name, site_url, {
            "crawl_status":     "complete",
            "last_crawled_at":  datetime.now(timezone.utc),
            "crawl_duration_s": duration,
            "total_pages":      len(pages_found),
        })

        await browser.close()

        result = CrawlResult(
            site_name=site_name,
            site_url=site_url,
            total_pages=len(pages_found),
            new_pages=new_count,
            updated_pages=updated_count,
            missing_pages=len(missing),
            duration_seconds=duration,
            status="complete",
            error=None
        )

        logger.info(
            f"[CRAWL_ENGINE] 🎉 Crawl complete — "
            f"{result.total_pages} pages | "
            f"{result.new_pages} new | "
            f"{result.updated_pages} updated | "
            f"{result.missing_pages} missing | "
            f"{duration}s"
        )
        return result
```

---

## MongoDB Operations (internal helpers)

```python
async def _get_site_map(site_name: str) -> dict | None:
    """Fetch existing site map doc."""

async def _upsert_site_map(site_name: str, site_url: str, fields: dict):
    """Update top-level fields on the site map doc."""

async def _append_page_to_site_map(site_name: str, page_doc: dict):
    """
    Append a single page doc to the pages array.
    Uses $push — incremental, safe if crawl crashes midway.
    """

async def _mark_pages_missing(site_name: str, canonicals: set[str]):
    """
    Set status: "missing" on all page docs whose canonical_route
    is in the given set.
    Uses arrayFilters for targeted update inside nested array.
    """

async def _get_first_seen(previous_doc: dict, canonical: str) -> datetime:
    """
    Look up first_seen_at from previous crawl for a canonical route.
    Returns now if not found (shouldn't happen but safe fallback).
    """
```

---

## Helper Utilities (internal)

```python
def _extract_domain(url: str) -> str:
    """Extract base domain from a URL e.g. 'xebit.ai' from 'https://app.xebit.ai/...'"""

def _is_in_scope(url: str, base_domain: str) -> bool:
    """True if URL hostname matches or ends with base_domain."""

def _is_login_page(url: str) -> bool:
    """True if URL contains login/signin/sign-in/auth."""
```

---

## Error Handling

| Situation | Behaviour |
|---|---|
| Session expired at crawl start | Log error, return `CrawlResult(status="failed")` |
| Navigation to a page fails | Log warning, skip page, continue queue |
| `nav_extractor` raises | Log error, skip nav extraction for this page, continue |
| `content_extractor` raises | Log error, store empty `full_content`, continue |
| `llm_analyzer` raises | Already handled internally — returns heuristic fallback |
| MongoDB write fails on a page | Log error, continue — next page will retry the connection |
| Browser disconnects mid-crawl | Catch `PlaywrightError`, mark crawl as `failed`, save partial data |
| Any unhandled exception | Catch at top level, mark crawl `failed`, save partial data, re-raise |
| networkidle times out (polling page) | Log WARNING, proceed to Stage 2 smart wait |
| Stage 2 times out (skeleton/stuck page) | Log WARNING with stability state, extract whatever is present |

**Partial data is always saved.** A failed crawl at page 60 of 100 still
has 60 pages in MongoDB. Re-running starts fresh but previous data is not
wiped until the new crawl completes successfully.

---

## Logging

All logs prefixed with `[CRAWL_ENGINE]`

| Event | Level |
|---|---|
| Crawl starting for site | INFO |
| Session verified | INFO |
| Visiting page N: {canonical} | INFO |
| Navigation failed for {canonical} | WARNING |
| Page saved: {canonical} \| {one_liner} | INFO |
| Accidental navigation caught by listener | WARNING |
| N pages marked missing | INFO |
| Crawl complete — summary stats | INFO |
| Any extractor error | ERROR |
| Crawl failed | ERROR |

---

## Dependencies

```python
from playwright.async_api import async_playwright, Page
from crawler.nav_extractor import extract as nav_extract, NavElement
from crawler.content_extractor import extract as content_extract
from crawler.url_normalizer import normalize, is_in_scope
from crawler.llm_analyzer import analyze
from login_logic import _get_db, _make_context, _make_page
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import asyncio, time, logging
```

---

## main.py Integration

```python
# main.py — updated run() function

async def run(site_name: str):
    profile = await db[COLLECTION].find_one({"name": site_name})
    if not profile:
        print(f"❌ No site: {site_name}. Run register_creds.py first.")
        sys.exit(1)

    # Step 1 — ensure valid session
    session_stale = _is_session_stale(profile)
    if session_stale:
        await _do_fresh_login(profile["site_url"], profile["email"], profile["password"])

    # Step 2 — run crawl
    from crawler.crawl_engine import run_crawl
    result = await run_crawl(site_name)

    print(f"\n✅ Crawl complete!")
    print(f"   Pages found  : {result.total_pages}")
    print(f"   New          : {result.new_pages}")
    print(f"   Updated      : {result.updated_pages}")
    print(f"   Missing      : {result.missing_pages}")
    print(f"   Duration     : {result.duration_seconds}s")
```

## A few things worth flagging before we start coding:
- Incremental MongoDB writes ($push per page) — the engine writes each page to MongoDB immediately after processing it, not at the end. This means a crawl that crashes at page 60 still has 60 pages saved. You never lose work.

- click_path is cumulative — each queue item inherits its parent's click_path and appends one new ClickStep. So by the time you reach /billing/invoices, its click_path is the full replay sequence from the root. The Demo Agent can execute this directly.

- _navigate_to uses click_path replay — it walks through each ClickStep, ensures the browser is on the right source page for each step, clicks, waits for stability. This handles arbitrarily deep JS-driven routes.

- The diff logic is clean — previously_seen is built from the last crawl before the new one starts. After the new crawl finishes, anything in previously_seen but not in found_canonicals gets marked status: "missing". No complex merge logic needed.