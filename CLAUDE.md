# claude.md — Web Crawler Project

## Project Overview

This is an **async Python web crawler** that performs BFS (breadth-first search) crawling of authenticated single-page applications (SPAs). It uses **Playwright** for browser automation, **GPT-4.1-mini** for element classification and page summarization, and **MongoDB** for persistence. The primary output is a structured site map document per site stored in MongoDB, with one-liner descriptions per route.

The system is designed to handle React/Vue/Chakra SPAs — apps with no `<a href>` navigation, modal-heavy UIs, and client-side routing — without any framework-specific knowledge.

---

## Project Structure

```
project/
├── main.py                    # Entry point — CLI, session orchestration
├── browser.py                 # Playwright browser/context/page factory
├── database.py                # Motor async MongoDB client — all DB ops
├── login_logic.py             # Session manager — login, restore, save, keep-alive
├── logger.py                  # Central logging setup — console + file handlers
├── register_creds.py          # One-time credential registration into MongoDB
└── crawler/
    ├── __init__.py            # Empty
    ├── crawl_engine.py        # BFS orchestrator — owns all crawl state
    ├── content_extractor.py   # DOM content extraction → PageContent
    ├── dom_cleaner.py         # Interactive element extraction → ElementData list
    ├── llm_analyzer.py        # GPT call: PageContent → one-liner description
    ├── llm_classifier.py      # GPT call: ElementData list → PendingElement list
    ├── models.py              # Shared dataclasses (ClickStep, QueueItem)
    ├── nav_extractor.py       # Stack-based nav extraction — orchestrates dom_cleaner + llm_classifier
    ├── token_collector.py     # Per-page LLM cost accumulator
    └── url_normalizer.py      # URL → canonical route string
```

---

## Running the Project

```bash
# Register a site's credentials (edit SITES dict first)
uv run python register_creds.py

# Interactive mode — login or restore session, keep browser open
uv run python main.py xebit

# Crawl mode — login + crawl in one browser session
uv run python main.py xebit --crawl

# Crawl with exhaustive mode — click all repeated elements (slower, more thorough)
uv run python main.py xebit --crawl --exhaustive

# Crawl with heuristic URL deduplication — treat slug/UUID/date paths as templates
uv run python main.py xebit --crawl --heuristic-urls

# Debug mode — DEBUG to file always, also to console
LOG_LEVEL=DEBUG uv run python main.py xebit --crawl
```

**Session staleness threshold**: 20 hours (`SESSION_MAX_AGE_HOURS` in `main.py`). Sessions older than this trigger a fresh login automatically.

---

## Module-by-Module Reference

### `main.py`

Entry point. Accepts `<site_name>` and optional flags: `--crawl`, `--exhaustive`, `--heuristic-urls`.

**CLI flags:**

| Flag | Default | Description |
|---|---|---|
| `--crawl` | off | Login + crawl in one browser session |
| `--exhaustive` | off | Click all repeated elements. Default: sample first 2 of any pattern |
| `--heuristic-urls` | off | Treat slug/UUID/date URLs as the same template (`/blog/2024-03-17` → `/blog/{id}`) |

Both `exhaustive` and `heuristic_urls` are passed directly into `run_crawl()`. `main.py` logs the active mode before starting the crawl.

**Session flow:**
- Loads credentials via `get_login_info_by_name(site_name)`
- Checks staleness with `_is_session_stale()` — inspects both `playwright_state` presence and `updated_at` age
- In `--crawl` mode: calls `_login_and_return()` or `_restore_and_return()` to get an already-open browser, passes `browser/context/page` directly into `run_crawl()` — **no second login, no redundant navigation**
- In interactive mode: calls `_do_fresh_login()` or `_do_restore_session()` which call `_keep_open()` with 5-minute auto-save

---

### `register_creds.py`

One-time setup. Edit the `SITES` dict and run once per site. Uses `$setOnInsert` in MongoDB so re-running never overwrites existing session data. Safe to re-run.

```python
SITES = {
    "xebit": {
        "site_url":  "https://xebit.ai",
        "email":     "user@example.com",
        "password":  "password",
    },
}
```

---

### `logger.py`

**Dual-handler setup** — call `setup_logging()` once in `main.py`.

| Handler | Level | Destination |
|---|---|---|
| Console | `LOG_LEVEL` env var (default `INFO`) | stdout |
| File | Always `DEBUG` — nothing lost | `./logs/crawl_YYYY-MM-DD_HH-MM-SS.log` |

The `logs/` directory is created automatically next to `main.py`. Each crawl run gets its own timestamped log file.

All other modules use:
```python
import logging
logger = logging.getLogger(__name__)
```

Third-party loggers silenced to WARNING: `playwright`, `motor`, `pymongo`, `asyncio`, `anthropic`, `httpcore`, `httpx`, `openai._base_client`.

Override console level: `LOG_LEVEL=DEBUG uv run python main.py xebit --crawl`

---

### `browser.py`

Central Playwright factory. **Everything that needs a browser imports from here.**

**Three factory functions:**

| Function | Purpose |
|---|---|
| `launch_browser(playwright)` | Launches Chromium with anti-detection flags, `headless=False` |
| `make_context(browser, storage_state)` | Creates context with 1920×1080 viewport, `en-IN` locale, `Asia/Kolkata` timezone |
| `make_page(context, token_store)` | Creates stealth page + attaches token interception |

**Token interception** (`_intercept_tokens`) scans three layers:
1. Response headers — `Authorization`, `x-auth-token`, `x-csrf-token`
2. JSON body keys — 20+ known token key names (`accessToken`, `jwt`, `session_id`, etc.)
3. JWT heuristic — any `eyJ...` string with 2 dots and length > 50

Token interception populates the caller's `token_store` dict in place.

**Anti-detection**: `playwright-stealth` applied via `Stealth().apply_stealth_async(page)`. Launch args include `--disable-blink-features=AutomationControlled`.

**What callers attach after `make_page()`:**
- `login_logic.py` → edge storage injection (`add_init_script`)
- `crawl_engine.py` → `framenavigated` listener, request tracking listeners

---

### `database.py`

Motor async MongoDB client. **Nothing else touches MongoDB directly.**

**Collections:**

| Collection | Purpose |
|---|---|
| `scraper.login_info` | Browser sessions and credentials per site |
| `scraper.site_maps` | Crawl results per site |

**Key operations:**

```python
# login_info
get_login_info(site_url)
get_login_info_by_name(name)
save_login_info(...)                  # upsert full session snapshot
upsert_login_creds(name, ...)         # $setOnInsert guards session data
delete_login_info(site_url)
list_login_info()

# site_maps
get_site_map(site_name)
upsert_site_map(site_name, site_url, fields)
append_page_to_site_map(site_name, page_doc)        # $push — incremental, crash-safe
mark_pages_missing(site_name, canonicals)           # array_filters positional update
get_first_seen(previous_doc, canonical)
append_token_usage(site_name, canonical_route, usage)  # $push to pages.$.token_usage
```

**Critical design**: `append_page_to_site_map` uses `$push`. Pages are written one-by-one — a crash preserves partial data. `append_token_usage` is append-only, accumulating cost history across all crawl runs.

**Config**: `MONGO_URI` (default: `mongodb://localhost:27017`), `DB_NAME` (default: `scraper`).

---

### `login_logic.py`

Session manager. Owns: login heuristic, edge storage harvest/inject, session snapshot, keep-alive loop.

**Edge storage** harvested and restored:
- `sessionStorage` — auth tokens and app state
- `IndexedDB` — Firebase/Amplify/auth databases only (filtered by name)

Injection uses `page.add_init_script()` so storage is available before page JS runs.

**`_smart_login_form(page, email, password)`** — universal heuristic:
1. Finds email/username field (5 selector patterns)
2. Detects multi-step forms — clicks Next/Continue or presses Enter
3. Handles OTP flows (waits 40s for manual entry)
4. Submits and waits for `networkidle`

**Public-facing API:**
```python
fresh_login('email', 'password')
fresh_login('email', 'pass', 'https://anysite.com')
load_session()
load_session('https://anysite.com')
list_sessions()
delete_session()
```

**Internal API** (used by `main.py`):
```python
_login_and_return(site_url, email, password)   # → (browser, context, page, token_store)
_restore_and_return(site_url)                  # → (browser, context, page, token_store)
```

Both return a live, authenticated browser session ready for immediate crawling. They do **not** call `_keep_open()`.

**Session restore logic**: navigates to `base_url` → `last_url` → reloads. If still on login page, automatically re-logs in using stored password.

---

## Crawler Package (`crawler/`)

### `crawler/models.py`

Shared dataclasses. **No imports from other crawler modules.**

```python
@dataclass
class ClickStep:
    label:         str   # Human label for logging
    selector:      str   # CSS selector for this click
    nav_path_hint: str   # "sidebar" | "modal" | "overlay" | etc.
    source_url:    str   # Page URL where this click must happen

@dataclass
class QueueItem:
    url:              str | None
    canonical:        str | None
    nav_path:         list[str]
    click_path:       list[ClickStep]  # Full replay sequence to reach this page
    source_url:       str
    element_label:    str
    element_selector: str
```

---

### `crawler/url_normalizer.py`

Pure utility. No I/O, no side effects.

**`normalize(url, heuristic=True) → str`**

> **Important**: `heuristic=True` is now the **default**. All calls normalize aggressively unless `heuristic=False` is explicitly passed. The `--heuristic-urls` CLI flag controls whether `crawl_engine` creates a `partial(normalize, heuristic=True)` or `partial(normalize, heuristic=False)`.

Strips host, query string, fragment, trailing slash. Normalizes index routes. Replaces dynamic segments with `{id}`:

| Strict (always active) | Heuristic (default on) |
|---|---|
| Pure integers | Years (19xx/20xx) |
| UUID with dashes | ISO dates (2024-01-15) |
| UUID bare (32 hex) | Human dates (jan-2024) |
| MongoDB ObjectId (24 hex) | Month names |
| | Segments > 40 chars |
| | Digit-hybrid slugs |

```python
normalize("https://app.xebit.ai/dashboard/agents/abc123def456789012345678")
# → "/dashboard/agents/{id}"
```

**`is_navigable(url) → bool`** — False for `javascript:`, `mailto:`, `tel:`, `data:`, bare `#fragments`.

**`is_same_route(url_a, url_b) → bool`** — convenience wrapper.

Raises `ValueError` for empty input or non-navigable schemes.

---

### `crawler/token_collector.py`

Per-page LLM cost accumulator. Created fresh per page visit in `crawl_engine.py`.

```python
collector = TokenCollector()
# LLM modules call collector.record(...) internally
usage_record = collector.to_dict(crawl_date="2026-03-16T11:06:00Z")
# → appended to pages.$.token_usage in MongoDB via $push
```

**`to_dict()` output shape:**
```json
{
  "crawl_date": "...",
  "total_input": 857, "total_cached": 0, "total_output": 434,
  "total_cost_usd": 0.00228, "call_count": 2,
  "calls": [
    { "module": "llm_classifier", "purpose": "base_page", "cost_usd": 0.0021 },
    { "module": "llm_analyzer",   "purpose": "page_summary", "cost_usd": 0.00017 }
  ]
}
```

The `token_usage` array in MongoDB is **never overwritten** — only `$push`ed into.

---

### `crawler/dom_cleaner.py`

Pure DOM reader. Extracts every interactable element into `list[ElementData]`. **Does not call the LLM, does not click anything.**

**Major architectural shift**: Selectors are now **generated entirely in JS** inside `_EXTRACTION_JS` via `generateSelector()`. The `ElementData` dataclass now includes a `selector: str` field populated by JS — the LLM no longer generates selectors.

**`generateSelector()` priority chain (in JS):**
1. `aria-label` — scoped uniqueness check within `root`, proper `escapeAttr()` escaping
2. `data-testid`
3. `href` — fragment-stripped, query-string preserved (SPAs use query params for routing)
4. `role + text` — strict equality validation (not startsWith)
5. `tag + text` — strict equality for full text; startsWith only for hint label
6. Ancestor-scoped: nearest ancestor with `aria-label` or `data-testid` + `tag:has-text(...)`
7. `tag:has-text(...)` as last resort — **never positional selectors**

**Escape helpers in JS:**
- `escapeAttr(v)` — escapes values inside `[attr="value"]` attribute selectors
- `escapeText(v)` — escapes values inside `:has-text("value")`
- `normalizeText(t)` — collapses whitespace for consistent text comparison

**Candidate collection — three layers:**
1. Native interactive: `button`, `a[href]`, `input`, `textarea` (`select` removed)
2. ARIA-enhanced: `[role="button"]`, `[role="tab"]`, `[role="menuitem"]`, `[aria-label]`, `[aria-haspopup]`, etc.
3. Framework-rendered `div/span/p/li/h1-h4` — **relaxed leaf-node rule**: allows inline children (`span`, `strong`, `em`, `b`, `i`, `small`, `abbr`); cheap checks (`onclick`, `tabindex`) before `getComputedStyle`. Clickable `<tr>` rows collected separately — includes all rows (thead + tbody), LLM applies sampling rule.

**Visibility filter — overhauled:**
- Checks `aria-hidden="true"` on element and **all ancestors up to root boundary**
- Checks `aria-disabled="true"` and `el.disabled`
- Checks `getClientRects().length === 0`
- Handles `fixed`/`sticky` elements correctly — skips `offsetParent` check for these

**All ancestor walks and container label lookups stop at `root` boundary** (not `document.body`). Modal-scoped calls don't leak page-level ancestors.

**Label extraction** uses `textContent` (not `innerText`) on cloned nodes — more reliable in Chromium.

**Sibling labels** are deduplicated (case-normalized) and capped at 5.

**Hard cap**: `MAX_ELEMENTS = 150`, sorted top-to-bottom by viewport position.

---

### `crawler/llm_classifier.py`

GPT-4.1-mini call: `list[ElementData]` → `ClassifyResult`.

**Model**: `gpt-4.1-mini` at `temperature=0.0` (deterministic).

**Output:**
```python
@dataclass
class PendingElement:
    selector:        str   # From dom_cleaner JS — not generated by LLM
    label:           str
    classification:  str   # "nav_link" | "expandable" | "external_link"
    href:            str | None
    canonical_route: str | None
    is_external:     bool
    nav_path_hint:   str   # "sidebar" | "modal" | "table_row" | "page" | etc.
    depth:           int

@dataclass
class ClassifyResult:
    pending:       list[PendingElement]  # action/dismiss excluded
    close_trigger: str | None           # CSS selector for overlay dismiss button
```

**Classifications:**

| Class | Meaning |
|---|---|
| `nav_link` | Navigates to a different route. Also: buttons in "Select X"/"Choose X" modals |
| `expandable` | Opens inline content or overlay without navigating |
| `action` | Data operation — discarded |
| `dismiss` | Closes current overlay — stored as `close_trigger` only |
| `external_link` | `<a href>` pointing outside the domain |

**Context encoding**: `_ancestor_context(el)` derives context from all ancestors with priority: `modal` > `nav` > `toolbar` > `menu` > `sidebar` > `header` > `table_row` > `form` > `footer` > `page`.

**Table row sampling rule**: When multiple `<tr>` elements share the same label, only the first is classified as `nav_link`. All others become `action`.

**Known routes context**: Already-visited and queued routes are included in the prompt — elements pointing to known routes are classified as `action`.

**Rejected selectors**: CSS-in-JS hash class selectors (`[class*="css-0"]`) are rejected post-LLM (shouldn't appear since selectors now come from JS, but guard retained).

**Pricing (gpt-4.1-mini)**: Input $0.80/M | Cached $0.20/M | Output $3.20/M

**Error handling**: Returns `ClassifyResult([], None)` on any failure.

---

### `crawler/llm_analyzer.py`

GPT-4.1-mini call: `PageContent` → one-liner string (max 20 words). `temperature=0.2`.

**Input fields** (in order): title, headings (5), metrics (5), table columns (6), charts (4), actions (5), form fields (5), breadcrumb, empty state note.

**Fallback** (`_heuristic_fallback`): title → headings → breadcrumb → URL segment. Never raises.

**`INTER_CALL_DELAY_SECONDS`**: Default 0.2s. Override via `LLM_ANALYZER_DELAY` env var.

**Single retry on 429**: Waits `RETRY_DELAY_SECONDS = 5.0s`.

---

### `crawler/content_extractor.py`

Pure DOM reader. Extracts structured content into `PageContent`. **Never clicks, never navigates.**

**`PageContent` fields:**

| Field | Extraction method |
|---|---|
| `title` | `page.title()`, falls back to first `<h1>` if generic |
| `headings` | `h1-h4`, excluding nav containers, visibility-checked |
| `table_headers` | `<th>`, `[role="columnheader"]`, first `<tr>` if all cells bold |
| `metric_cards` | 3 patterns: card containers, number+label proximity, `<dl>` lists |
| `chart_labels` | Legend items, axis labels, chart titles, SVG text |
| `form_fields` | Input labels via `for` attr, `aria-label`, placeholder, preceding sibling |
| `action_labels` | `button`, `[role="button"]`, `input[type="submit"]` — visible only |
| `breadcrumb` | `[role="navigation"][aria-label*="breadcrumb"]`, `[class*="breadcrumb"]` |
| `empty_state` | Explicit `[class*="empty"]` elements, text patterns, structural inference |
| `interactive_elements` | Passed in from `dom_cleaner` output |

**Three public functions:**
```python
extract(page, interactive_elements)      # full extraction — called once per page
extract_after_trigger(page)              # lightweight re-extraction after tab/accordion
merge(base, new)                         # set-union merge, zero LLM calls
```

---

### `crawler/nav_extractor.py`

Stack-based nav extraction engine. **Manages all browser interaction during extraction.**

**Mental model**: page state is a stack of `OverlayLevel` objects:
```
[base page] → [overlay_1] → [overlay_2] → ...
```

**`OverlayLevel` dataclass:**
```python
@dataclass
class OverlayLevel:
    trigger_selector:      str
    trigger_label:         str
    overlay_root_selector: str
    close_trigger:         str | None
    explored:              set[str]   # explored selectors
    explored_labels:       set[str]   # explored labels — used for label-based dedup
    pending:               deque
```

**Public API:**
```python
result = await nav_extractor.extract(
    page, base_domain, url_normalizer, engine_queue,
    collector, visited_routes, queued_routes,
    unexpected_nav_signal,
    exhaustive_mode=False,   # NEW
)
# Returns ExtractionResult(nav_elements, content_triggers)
```

**Click result classification** (`ClickResult` enum):

| Result | Trigger condition |
|---|---|
| `NAVIGATED` | `page.url` changed or `framenavigated` event fired |
| `OVERLAY_OPENED` | `overlay_count` increased |
| `OVERLAY_CLOSED` | `overlay_count` decreased |
| `DOM_EXPANDED` | `dom_count` grew by > 3 |
| `CONTENT_CHANGED` | `text_hash` changed, DOM count unchanged, no overlay change |
| `NOTHING` | No observable change |

**`_get_pending_llm` returns a 3-tuple**: `(pending, close_trigger, llm_ran)`
- `llm_ran=True` — LLM ran successfully (even if nothing found)
- `llm_ran=False` — LLM didn't run (no elements, all pre-filtered, or exception)

Pre-filters elements by **both selector and label** before sending to LLM.

**`_get_pending` trusts the LLM**: If `llm_ran=True` and `pending=[]` → skips rules fallback. Rules path only activates when `llm_ran=False` (API error, no elements, all filtered).

**Sampling mode** (`_should_skip_sample`):
- `exhaustive_mode=False` (default): skip element if 2+ elements with the same label already clicked
- `exhaustive_mode=True`: never skip — process all elements

**Label purging after CONTENT_CHANGED or NOTHING**: All pending elements sharing the same label as the just-clicked element are purged from `current.pending`. Prevents redundant clicks on repeated UI elements.

**Mid-loop unexpected nav handling**: If nav detected after descriptor is popped, it's put back via `appendleft` before state restore — no work is lost.

**After NAVIGATED**: `unexpected_nav_signal["url"]` cleared immediately.

**Cleanup on exit**: All open overlays are closed before returning `ExtractionResult`. Ensures `crawl_engine` always receives a clean page state.

**`_close_overlay` cascade** (4 strategies):
1. LLM-identified `close_trigger` selector
2. Semantic close button patterns (`aria-label*="close"`, `has-text("×")`, etc.)
3. Escape key
4. Geometry-based backdrop click (point outside modal bounds)

**`_find_overlay_root_selector`** — selector stability priority:
`aria-label` → `data-testid` → `role=dialog` → `aria-modal=true` → class fragment → escaped ID → positional `body > :nth-child(N)` (last resort)

**`_restore_state`**: `page.go_back()` + 2s React re-hydration buffer → replay overlay triggers level by level.

**`_resolve_descriptor`** fallback chain:
1. `get_by_role("button", name=label)` (most reliable after `go_back`)
2. Stored CSS selector + label verification
3. `get_by_text(exact=True)`
4. Tag-scoped `:has-text()` fallback

**Deduplication** (`_deduplicate`): same `canonical_route` → keep lowest depth; same `selector` → keep first; same `(label, nav_path_hint)` → keep first; external links by `href` → keep first.

**Final log** includes mode (`exhaustive`/`sampling`) and total `labels clicked` count.

---

### `crawler/crawl_engine.py`

**The BFS orchestrator. The only module that:**
- Manages crawl state (`in_progress → complete / failed`)
- Writes to MongoDB
- Owns the Playwright `page` object for the duration of the crawl
- Decides what to visit next

**Public API:**
```python
result = await run_crawl(
    site_name,
    browser=None,
    context=None,
    page=None,
    exhaustive_mode=False,   # passed to nav_extractor
    heuristic_urls=False,    # controls url_normalizer mode
)
```

**URL normalizer setup**: Creates `functools.partial(normalize, heuristic=heuristic_urls)` and uses it everywhere instead of calling `normalize` directly. Also passed into `nav_extractor.extract()` as `url_normalizer`.

**BFS loop — per page sequence:**

1. **Navigate** (`_navigate_to`) — replay `click_path` or `page.goto()`
2. **nav_extractor** — classify all interactive elements; pass `exhaustive_mode`
3. **dom_cleaner** — collect all interactable labels for `interactive_elements` field
4. **content_extractor** — extract `PageContent`
5. **content_triggers** — for each trigger: click it → **navigation guard** (go back if navigated away) → re-extract → merge
6. **llm_analyzer** — one LLM call on fully merged content → `one_liner`
7. **Build page_doc** — assemble MongoDB document
8. **`append_page_to_site_map`** — incremental crash-safe write
9. **`append_token_usage`** — separate `$push` for cost tracking

**Content trigger navigation guard**: After clicking a content trigger, if `page.url != url_before` → calls `page.go_back()` and skips re-extraction for that trigger.

**`_navigate_to`** — overlay-aware:
- After each click step, waits up to 2s for `[role="dialog"]`
- If overlay opened: `networkidle` + 1s React portal buffer
- Falls back to `page.goto()` when `click_path` is empty

**Two-stage page stability wait** (`_wait_for_stability`):
1. `networkidle` (15s timeout)
2. Smart wait (8s max, 200ms polling) — DOM count stable × 2 polls + no meaningful pending requests + real content present

**`CrawlResult`:**
```python
@dataclass
class CrawlResult:
    site_name, site_url,
    total_pages, new_pages, updated_pages, missing_pages,
    duration_seconds,
    status: str    # "complete" | "failed"
    error: str | None
```

`run_crawl` **never raises** — all exceptions caught and returned as `status="failed"`.

---

## Data Flow

```
main.py
  │
  ├─ _login_and_return / _restore_and_return  →  (browser, context, page)
  │
  └─ run_crawl(site_name, browser, context, page, exhaustive_mode, heuristic_urls)
       │
       ├─ url_normalizer = partial(normalize, heuristic=heuristic_urls)
       ├─ BFS queue: [QueueItem(url, canonical, click_path)]
       │
       └─ per page:
            ├─ _navigate_to(page, item)              # replay click_path
            ├─ nav_extractor.extract(page, exhaustive_mode=exhaustive_mode)
            │    ├─ dom_cleaner.extract_elements(page)     # JS → list[ElementData + selector]
            │    └─ llm_classifier.classify(elements)      # GPT → list[PendingElement]
            │         └─ per pending element: click → classify result
            │              NAVIGATED        → NavElement + restore state
            │              OVERLAY_OPENED   → push OverlayLevel, classify overlay
            │              DOM_EXPANDED     → re-classify new elements
            │              CONTENT_CHANGED  → ContentTrigger + purge same-label queue
            │              NOTHING          → purge same-label queue
            │         └─ on exit: close all open overlays
            │
            ├─ dom_cleaner.extract_elements(page)          # all interactive labels
            ├─ content_extractor.extract(page)             # → PageContent
            ├─ [per content_trigger: click → nav guard → extract_after_trigger → merge]
            ├─ llm_analyzer.analyze(content)               # GPT → one_liner
            └─ append_page_to_site_map(site_name, page_doc)
```

---

## MongoDB Document Schema

### `login_info` document
```json
{
  "name": "xebit",
  "site_url": "https://xebit.ai",
  "email": "user@example.com",
  "password": "...",
  "playwright_state": { "cookies": [...], "origins": [...] },
  "intercepted_tokens": { "body_accessToken": "..." },
  "edge_storage": { "sessionStorage": {}, "indexedDB": {} },
  "last_url": "https://app.xebit.ai/dashboard",
  "updated_at": "2026-03-16T11:00:00Z"
}
```

### `site_maps` document
```json
{
  "site_name": "xebit",
  "site_url": "https://xebit.ai",
  "crawl_status": "complete",
  "last_crawled_at": "2026-03-16T11:06:00Z",
  "crawl_duration_s": 142.3,
  "total_pages": 18,
  "pages": [
    {
      "canonical_route": "/dashboard/agents",
      "raw_url": "https://app.xebit.ai/dashboard/agents",
      "title": "Agents",
      "nav_path": ["Dashboard", "Agents"],
      "click_path": [{ "label": "Agents", "selector": "...", "source_url": "..." }],
      "one_liner": "Lists all AI agents with name, type, and status columns.",
      "full_content": {
        "url": "...", "title": "...", "headings": [...],
        "table_headers": [...], "metric_cards": [...],
        "action_labels": [...], "interactive_elements": [...]
      },
      "external_links": [],
      "status": "active",
      "first_seen_at": "2026-03-10T09:00:00Z",
      "last_seen_at": "2026-03-16T11:06:00Z",
      "token_usage": [
        {
          "crawl_date": "2026-03-16T11:06:00Z",
          "total_input": 857, "total_cached": 0, "total_output": 434,
          "total_cost_usd": 0.00228, "call_count": 2,
          "calls": [
            { "module": "llm_classifier", "purpose": "base_page", "cost_usd": 0.0021 },
            { "module": "llm_analyzer",   "purpose": "page_summary", "cost_usd": 0.00017 }
          ]
        }
      ]
    }
  ]
}
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `DB_NAME` | `scraper` | MongoDB database name |
| `OPENAI_API_KEY` | *(required)* | OpenAI API key for GPT calls |
| `LOG_LEVEL` | `INFO` | Console log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LLM_ANALYZER_DELAY` | `0.2` | Seconds between `llm_analyzer` calls (rate limit protection) |

All loaded via `python-dotenv` from `.env` file.

---

## Key Invariants and Design Rules

1. **One MongoDB client** — `database.py` owns the `AsyncIOMotorClient` singleton. Nothing else touches MongoDB.

2. **One browser factory** — `browser.py` owns all Playwright construction.

3. **`run_crawl` never raises** — all exceptions caught and returned as `CrawlResult(status="failed")`.

4. **`click_path` is BFS-first** — the first discovery of a canonical route determines its `click_path`. Later discoveries via deeper/modal-dependent paths are ignored via `queued_canonicals`.

5. **Token usage is append-only** — `token_usage` arrays are only `$push`ed into, never replaced.

6. **LLM failures never stop the crawl** — `llm_classifier` returns `ClassifyResult([], None)` on failure. `nav_extractor` falls back to `_get_pending_rules()` only when `llm_ran=False`. `llm_analyzer` falls back to `_heuristic_fallback()`.

7. **Page writes are incremental** — `append_page_to_site_map` is called after each page. A mid-crawl crash preserves all pages processed so far.

8. **Selectors are generated in JS, not by the LLM** — `dom_cleaner`'s `generateSelector()` generates all selectors. The LLM only classifies. This eliminates hash-class selector generation at the source.

9. **`_navigate_to` is overlay-aware** — after each `click_path` step, detects if an overlay opened and waits for it to mount before proceeding.

10. **`dom_cleaner` scoping** — when an overlay is open, `extract_elements(page, root_selector=overlay_root)` scopes to inside the overlay. All ancestor walks stop at the root boundary to prevent context leakage.

11. **Label purging prevents redundant clicks** — after `CONTENT_CHANGED` or `NOTHING`, all pending elements sharing the same label are purged from the queue. Combined with sampling mode (skip after 2+ clicks of same label), this keeps crawls efficient on repetitive UIs.

12. **LLM trust over rules** — when `llm_ran=True` and `pending=[]`, the rules fallback is skipped. Rules only activate when the LLM couldn't run at all.

13. **Overlay cleanup on exit** — `nav_extractor.extract()` closes all open overlays before returning, ensuring `crawl_engine` always gets a clean page state.

14. **Heuristic URLs default on** — `normalize()` now defaults to `heuristic=True`. Pass `heuristic=False` for strict matching.

---

## Adding a New Site

1. Edit `register_creds.py` → add entry to `SITES` dict
2. `uv run python register_creds.py`
3. `uv run python main.py <site_name>` — verify login works, close browser
4. `uv run python main.py <site_name> --crawl`

For SSO, captcha, or magic link flows: handle manually in interactive mode first, then `load_session()`.

---

## Debugging Tips

- All crawl runs write a full DEBUG log to `./logs/crawl_YYYY-MM-DD_HH-MM-SS.log`
- `LOG_LEVEL=DEBUG` also shows DEBUG on console
- `[NAV_EXTRACTOR]` — click results, overlay open/close, state restore, sampling skips, label purges
- `[CRAWL_ENGINE]` — BFS queue, navigation, stability waits, content trigger nav guard
- `[LLM_CLASSIFIER]` — per-call token usage, classification breakdown
- `[DOM_CLEANER]` — element counts per extraction scope
- `[CONTENT_EXTRACTOR]` — per-field extraction counts
- `[URL_NORMALIZER]` — per-segment `{id}` replacements (DEBUG level)
- Cost per page: `[CRAWL_ENGINE] 💰 <route> | calls=N | cost=$X.XXXXXX`
- Navigation failures: `[CRAWL_ENGINE] ❌ Element NOT VISIBLE` — includes selector, element count, overlay count, body preview, full visibility state dump
- Sampling skips: `[NAV_EXTRACTOR] Sampling mode: skipping '...'`
- Label purges: `[NAV_EXTRACTOR] Purged N queued element(s) with label '...' after <result>`