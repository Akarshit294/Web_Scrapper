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
├── logger.py                  # Central logging setup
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
uv run python main.py xebit --crawl # Default mode (sampling — clicks max 2 of any repeated pattern)

# Exhaustive mode (clicks ALL repeated elements)
uv run python main.py xebit --crawl --exhaustive

# Enable heuristic URL normalization
uv run python main.py xebit --crawl --heuristic-urls

# Combine both flags
uv run python main.py xebit --crawl --exhaustive --heuristic-urls

# Debug mode
LOG_LEVEL=DEBUG uv run python main.py xebit --crawl
```

**Session staleness threshold**: 20 hours (`SESSION_MAX_AGE_HOURS` in `main.py`). Sessions older than this trigger a fresh login automatically.

---

## Module-by-Module Reference

### `main.py`

Entry point. Accepts `<site_name>` and optional `--crawl` flag.

- Loads credentials from MongoDB via `get_login_info_by_name(site_name)`
- Decides fresh login vs. session restore based on `_is_session_stale()`
- In `--crawl` mode: calls `_login_and_return()` or `_restore_and_return()` to get an already-open browser, then passes `browser/context/page` directly into `run_crawl()` — **no second login, no redundant navigation**
- In interactive mode: calls `_do_fresh_login()` or `_do_restore_session()` which internally call `_keep_open()` with 5-minute auto-save

**Key decision point**: `_is_session_stale()` checks both `playwright_state` presence and `updated_at` age. A missing state always forces fresh login.

---

### `register_creds.py`

One-time setup. Edit the `SITES` dict and run once per site. Uses `$setOnInsert` in MongoDB so re-running never overwrites existing session data (cookies, tokens, playwright state). Safe to re-run.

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

### `browser.py`

Central Playwright factory. **Everything that needs a browser imports from here.**

**Three factory functions:**

| Function | Purpose |
|---|---|
| `launch_browser(playwright)` | Launches Chromium with anti-detection flags, `headless=False` |
| `make_context(browser, storage_state)` | Creates context with 1920×1080 viewport, `en-IN` locale, `Asia/Kolkata` timezone |
| `make_page(context, token_store)` | Creates stealth page + attaches token interception |

**Token interception** (`_intercept_tokens`) runs on every response and scans three layers:
1. Response headers — `Authorization`, `x-auth-token`, `x-csrf-token`
2. JSON body keys — 20+ known token key names (`accessToken`, `jwt`, `session_id`, etc.)
3. JWT heuristic — any `eyJ...` string with 2 dots and length > 50, regardless of key name

Token interception populates the caller's `token_store` dict in place. The `token_store` is caller-owned — `crawl_engine.py` and `login_logic.py` each pass their own dict.

**Anti-detection**: `playwright-stealth` is applied to every page via `Stealth().apply_stealth_async(page)`. Launch args include `--disable-blink-features=AutomationControlled`.

**What callers attach after `make_page()`:**
- `login_logic.py` → edge storage injection (`add_init_script`)
- `crawl_engine.py` → `framenavigated` listener, request tracking listeners (`request`, `response`, `requestfailed`)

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
get_login_info(site_url)              # by URL
get_login_info_by_name(name)          # by registered name
save_login_info(...)                  # upsert full session snapshot
upsert_login_creds(name, ...)         # register/update credentials ($setOnInsert guards session)
delete_login_info(site_url)
list_login_info()

# site_maps
get_site_map(site_name)
upsert_site_map(site_name, site_url, fields)       # update top-level fields
append_page_to_site_map(site_name, page_doc)        # $push — incremental, crash-safe
mark_pages_missing(site_name, canonicals)           # array_filters positional update
get_first_seen(previous_doc, canonical)             # preserves first_seen_at across crawls
append_token_usage(site_name, canonical_route, usage)  # $push to pages.$.token_usage
```

**Critical design**: `append_page_to_site_map` uses `$push`, not `$set`. Pages are written one-by-one during the crawl — if the crawl crashes, partial data is preserved. `append_token_usage` is similarly append-only, accumulating cost history across all crawl runs.

**Config via env vars**: `MONGO_URI` (default: `mongodb://localhost:27017`), `DB_NAME` (default: `scraper`).

---

### `logger.py`

Call `setup_logging()` once in `main.py`. All other modules use:

```python
import logging
logger = logging.getLogger(__name__)
```

Format: `HH:MM:SS | LEVEL | module.name | message`

Third-party loggers silenced to WARNING: `playwright`, `motor`, `pymongo`, `asyncio`, `anthropic`.

Override level without code changes: `LOG_LEVEL=DEBUG uv run python main.py xebit`

---

### `login_logic.py`

Session manager. Owns: login heuristic, edge storage harvest/inject, session snapshot, keep-alive loop.

**Edge storage** — two types harvested and restored:
- `sessionStorage` — auth tokens, app state that SPAs store here
- `IndexedDB` — Firebase/Amplify/auth databases only (filtered by name)

Injection uses `page.add_init_script()` so storage is available before any page JS runs.

**`_smart_login_form(page, email, password)`** — universal heuristic:
1. Finds email/username field (5 selector patterns tried in order)
2. Detects multi-step forms (password not visible → clicks Next/Continue or presses Enter)
3. Handles OTP flows (waits 40s for manual entry)
4. Submits and waits for `networkidle`

**Public-facing API** (for interactive use in Python REPL):
```python
fresh_login('email', 'password')
fresh_login('email', 'pass', 'https://anysite.com')
load_session()
load_session('https://anysite.com')
list_sessions()
delete_session()
```

**Internal API** (used by `main.py` and `crawl_engine.py`):
```python
_login_and_return(site_url, email, password)   # → (browser, context, page, token_store)
_restore_and_return(site_url)                  # → (browser, context, page, token_store)
```

Both return a live, authenticated browser session ready for immediate crawling. They do **not** call `_keep_open()`.

**Session restore logic** in `_restore_and_return`: navigates to `base_url` → `last_url` → reloads. If still on login page after restore, automatically re-logs in using stored password.

---

## Crawler Package (`crawler/`)

### `crawler/models.py`

Shared dataclasses. **No imports from other crawler modules** — keeps dependency graph clean.

```python
@dataclass
class ClickStep:
    label:         str   # Human label for logging
    selector:      str   # CSS selector for this click
    nav_path_hint: str   # "sidebar" | "modal" | "overlay" | etc.
    source_url:    str   # Page URL where this click must happen

@dataclass
class QueueItem:
    url:              str | None      # Raw target URL
    canonical:        str | None      # normalize(url) — unique BFS key
    nav_path:         list[str]       # Breadcrumb labels to this page
    click_path:       list[ClickStep] # Exact click sequence to reach this page
    source_url:       str
    element_label:    str
    element_selector: str
```

`click_path` is the key BFS data structure — it encodes the full replay sequence needed to reach a page, including any overlay opens required.

---

### `crawler/url_normalizer.py`

Pure utility. No I/O, no side effects.

**`normalize(url, heuristic=False) → str`**

Strips host, query string, fragment, trailing slash. Normalizes index routes (`/index.html` → `/`). Replaces dynamic segments with `{id}`:

| Strict (always) | Heuristic (opt-in) |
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

normalize("/dashboard/agents/42")
# → "/dashboard/agents/{id}"
```

**`is_navigable(url) → bool`** — False for `javascript:`, `mailto:`, `tel:`, `data:`, bare `#fragments`.

**`is_same_route(url_a, url_b) → bool`** — convenience wrapper.

Raises `ValueError` for empty input or non-navigable schemes.

---

### `crawler/token_collector.py`

Per-page LLM cost accumulator. Created fresh per page visit in `crawl_engine.py`, passed as `collector` arg to `llm_classifier.classify()` and `llm_analyzer.analyze()`.

```python
collector = TokenCollector()
# ... LLM calls record themselves via collector.record(...)
usage_record = collector.to_dict(crawl_date="2026-03-16T11:06:00Z")
# → appended to pages.$.token_usage in MongoDB via $push
```

**`CallRecord` fields**: `module`, `purpose`, `input_tokens`, `cached_tokens`, `output_tokens`, `cost_usd`, `timestamp`

**`TokenCollector.to_dict()`** output shape:
```json
{
  "crawl_date": "...",
  "total_input": 857,
  "total_cached": 0,
  "total_output": 434,
  "total_cost_usd": 0.00228,
  "call_count": 2,
  "calls": [{ "module": "llm_classifier", "purpose": "base_page", ... }, ...]
}
```

The `token_usage` array in MongoDB is **never overwritten** — only appended. Full cost history accumulates across all crawl runs.

---

### `crawler/dom_cleaner.py`

Pure DOM reader. Extracts every interactable element from the current page into a structured `list[ElementData]`. **Does not call the LLM, does not click anything.**

**Single JS evaluation** — one round trip per page. The `_EXTRACTION_JS` blob runs entirely in the browser.

**Candidate collection — three layers:**
1. Native interactive: `button`, `a[href]`, `input`, `select`, `textarea`
2. ARIA-enhanced: `[role="button"]`, `[role="tab"]`, `[role="menuitem"]`, `[aria-label]`, `[aria-haspopup]`, etc.
3. Framework-rendered: clickable `div/span/p/li/h1-h4` (leaf-node rule — skips containers with non-SVG children), clickable `<tr>` rows

**Filtering**: visibility check (`width/height > 0`, not `display:none`, not `opacity:0`, `offsetParent !== null`). Sorted top-to-bottom by `getBoundingClientRect().top`.

**Hard cap**: `MAX_ELEMENTS = 150`, sorted by viewport position.

**`ElementData` key fields:**

| Field | Description |
|---|---|
| `label` | Best human-readable name (aria-label → title → first short child text → innerText) |
| `tag` | HTML tag |
| `href` | For anchor elements |
| `ancestors` | All structural ancestors, nearest-first — used by `llm_classifier` for context |
| `sibling_labels` | Up to 5 sibling labels — signals nav groups |
| `container_label` | Heading/aria-label of nearest meaningful ancestor container |
| `own_classes` | Up to 5 CSS classes for selector generation |
| `in_table` | True if inside `<td>/<th>` |
| `is_input` | True for input/select/textarea |

**Scroll behavior**: Before extraction, scrolls the main window and all overflow containers to trigger lazy rendering.

**Scoped extraction**: Pass `root_selector` to scope to an overlay/modal container. Used by `nav_extractor` when an overlay is open.

---

### `crawler/llm_classifier.py`

GPT-4.1-mini call: `list[ElementData]` → `ClassifyResult`.

**Model**: `gpt-4.1-mini` at `temperature=0.0` (deterministic classification).

**Output dataclass:**
```python
@dataclass
class PendingElement:
    selector:        str   # CSS selector generated by LLM
    label:           str
    classification:  str   # "nav_link" | "expandable" | "external_link"
    href:            str | None
    canonical_route: str | None
    is_external:     bool
    nav_path_hint:   str   # "sidebar" | "modal" | "page" | "table_row" | etc.
    depth:           int   # 0 = base page, 1+ = inside overlay

@dataclass
class ClassifyResult:
    pending:       list[PendingElement]  # actionable elements (action/dismiss excluded)
    close_trigger: str | None           # CSS selector for the dismiss button
```

**Classifications:**

| Class | Meaning |
|---|---|
| `nav_link` | Navigates to a different route. Also: buttons inside "Select X" / "Choose X" modals |
| `expandable` | Opens inline content or overlay without navigating (modals, accordions, drawers) |
| `action` | Data operation — delete, save, export, etc. Discarded. |
| `dismiss` | Closes the current overlay. At most one per overlay. Stored as `close_trigger`. |
| `external_link` | `<a href>` pointing outside the domain |

**Selector generation rules** (LLM is instructed to follow in order):
1. `aria-label` attribute → `button[aria-label="Close"]`
2. `data-testid` → `[data-testid="submit-btn"]`
3. `href` → `a[href="/dashboard/agents"]`
4. `role + text` → `[role="tab"]:has-text("OpenAI")`
5. `tag + text` → `button:has-text("Save")`

**Rejected selectors**: CSS-in-JS hash class selectors (`[class*="css-0"]`) are rejected post-LLM — these are Emotion/styled-components generated classes that break on rebuild.

**Deduplication context sent to LLM**: Already-visited and queued routes are included in the prompt so the LLM classifies elements pointing to known routes as `action` instead of `nav_link`.

**Table row sampling rule**: When multiple `<tr>` elements share the same label, only the first is classified as `nav_link`. All others become `action`.

**Context encoding** — `_ancestor_context(el)` derives context from all ancestors with priority order: `modal` > `nav` > `toolbar` > `menu` > `sidebar` > `header` > `table_row` > `form` > `footer` > `page`. A `<tr>` inside a `[role="dialog"]` gets `modal` context, not `table_row`.

**Pricing (gpt-4.1-mini)**:
- Input: $0.80/M tokens
- Cached input: $0.20/M tokens
- Output: $3.20/M tokens

**Error handling**: Returns `ClassifyResult([], None)` on any failure so `nav_extractor` can fall back to rule-based path.

---

### `crawler/llm_analyzer.py`

GPT-4.1-mini call: `PageContent` → one-liner string (max 20 words).

**Model**: `gpt-4.1-mini` at `temperature=0.2`.

**Input fields used for prompt** (in priority order): title, headings (up to 5), metrics (up to 5), table columns (up to 6), charts (up to 4), actions (up to 5), form fields (up to 5), breadcrumb, empty state note.

**Fallback** (`_heuristic_fallback`): If LLM call fails, builds a best-effort one-liner from title → headings → breadcrumb → URL segment. Never raises.

**`INTER_CALL_DELAY_SECONDS`**: Defaults to 0.2s between calls. Override via `LLM_ANALYZER_DELAY` env var. Prevents rate limiting on large crawls.

**Single retry on 429**: Waits `RETRY_DELAY_SECONDS = 5.0` before retrying.

---

### `crawler/content_extractor.py`

Pure DOM reader. Given a fully loaded, DOM-stable page, extracts structured content into `PageContent`. **Never clicks, never scrolls for navigation, never modifies page state.**

**`PageContent` dataclass fields:**

| Field | Extraction method |
|---|---|
| `title` | `page.title()`, falls back to first `<h1>` if generic |
| `headings` | `h1-h4`, excluding nav containers, visibility-checked |
| `table_headers` | `<th>`, `[role="columnheader"]`, first `<tr>` if all cells bold |
| `metric_cards` | 3 patterns: card containers (font-size heuristic), number+label proximity, `<dl>` definition lists |
| `chart_labels` | Legend items, axis labels, chart titles, SVG text (numbers/months filtered out) |
| `form_fields` | Input labels via `for` attribute, `aria-label`, placeholder, preceding text node |
| `action_labels` | `button`, `[role="button"]`, `input[type="submit"]` — visible only |
| `breadcrumb` | `[role="navigation"][aria-label*="breadcrumb"]`, `[class*="breadcrumb"]`, `nav ol/ul` |
| `empty_state` | Explicit `[class*="empty"]` elements, text patterns, structural inference |
| `interactive_elements` | Passed in from `dom_cleaner` — all interactable labels on the page |

**Generic titles** that trigger `<h1>` fallback: `"dashboard"`, `"app"`, `"react app"`, `"vite app"`, etc.

**`GENERIC_TITLES`** constant — update this set if a new SPA framework's default title appears.

**Three public functions:**
```python
extract(page, interactive_elements)          # full extraction — called once per page
extract_after_trigger(page)                  # lightweight re-extraction after tab/accordion click
merge(base, new)                             # set-union merge of two PageContent objects
```

`merge()` is zero-LLM, pure Python. Called by `crawl_engine` after each `content_trigger` click.

---

### `crawler/nav_extractor.py`

Stack-based nav extraction engine. The most complex module. **Manages all browser interaction during extraction.**

**Mental model**: page state is a stack of `OverlayLevel` objects:
```
[base page] → [overlay_1] → [overlay_2] → ...
```

Each level owns its pending work queue and explored set. After any accidental navigation, state is fully restored by replaying trigger selectors bottom-to-top.

**Public API:**
```python
result = await nav_extractor.extract(
    page, base_domain, url_normalizer, engine_queue,
    collector, visited_routes, queued_routes, unexpected_nav_signal
)
# Returns ExtractionResult(nav_elements, content_triggers)
```

**`NavElement` dataclass:**
```python
@dataclass
class NavElement:
    label, element_type, href, canonical_route, is_external,
    selector, nav_path_hint, depth,
    overlay_triggers: list[ClickStep]  # click path to open overlays before this element
```

**`ContentTrigger`** — elements classified as `CONTENT_CHANGED` (tab switches, accordion reveals). Returned to `crawl_engine` for post-click re-extraction.

**Click result classification** (`ClickResult` enum):

| Result | Trigger condition |
|---|---|
| `NAVIGATED` | `page.url` changed or `framenavigated` event fired |
| `OVERLAY_OPENED` | `overlay_count` increased |
| `OVERLAY_CLOSED` | `overlay_count` decreased |
| `DOM_EXPANDED` | `dom_count` grew by > 3 |
| `CONTENT_CHANGED` | `text_hash` changed, DOM count unchanged, no overlay change |
| `NOTHING` | No observable change |

**Overlay count** uses three independent signals: `role=dialog`, `aria-modal=true`, React/Vue portals (fixed position, z-index > 100, contains interactives).

**`_close_overlay` cascade** (4 strategies in order):
1. LLM-identified `close_trigger` selector
2. Semantic close button patterns (`aria-label*="close"`, `has-text("×")`, etc.)
3. Escape key
4. Geometry-based backdrop click (calculates point outside modal bounds, clicks it)

**`_restore_state`** — after accidental navigation:
1. `page.go_back()` + 2s React re-hydration buffer (bfcache returns immediately, but React needs time to re-attach handlers)
2. Replay overlay triggers level by level, waiting for each overlay to fully mount

**`_resolve_descriptor`** — re-queries an element from a stale selector:
1. `get_by_role("button", name=label)` — most reliable after `go_back()`
2. Stored CSS selector + label verification
3. `get_by_text(exact=True)`
4. Tag-scoped `:has-text()` fallback

**LLM-first, rules-fallback**: `_get_pending()` tries `_get_pending_llm()` first. If it returns empty (API failure), falls back to `_get_pending_rules()` — the legacy rule-based path using `_CANDIDATE_SELECTORS`. The crawl **never hard-fails** due to LLM unavailability.

**Deduplication** (`_deduplicate`): same `canonical_route` → keep lowest depth; same `selector` → keep first; same `(label, nav_path_hint)` → keep first; external links by `href` → keep first.

**`unexpected_nav_signal`** — a shared mutable dict `{"url": None, "base_url": str}` written by `crawl_engine`'s `framenavigated` listener and read by `nav_extractor`'s main loop. Allows `nav_extractor` to detect navigation it didn't initiate and trigger state restore.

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
    browser=None,   # pass open browser from main.py to skip second login
    context=None,
    page=None,
)
# Returns CrawlResult dataclass
```

If `browser/context/page` are not passed, `run_crawl` opens its own browser from the saved `playwright_state` in MongoDB (standalone mode).

**BFS loop — per page sequence:**

1. **Navigate** (`_navigate_to`) — replay `click_path` or `page.goto()`
2. **nav_extractor** — classify all interactive elements, discover nav links and overlays
3. **dom_cleaner** — collect all interactable labels (for `interactive_elements` field)
4. **content_extractor** — extract `PageContent`
5. **content_triggers** — for each trigger: click it, re-extract, merge into content
6. **llm_analyzer** — one LLM call on fully merged content → `one_liner`
7. **Build page_doc** — assemble MongoDB document
8. **`append_page_to_site_map`** — incremental crash-safe write
9. **`append_token_usage`** — separate `$push` for cost tracking

**Queue management (`queued_canonicals` set)**: BFS is breadth-first — the first discovery of a route always has the shortest/cleanest `click_path`. A `queued_canonicals` set prevents re-queuing the same route discovered later from a deeper, modal-dependent path.

**Overlay triggers in `click_path`**: When a nav element is discovered inside an overlay, its `click_path` includes `ClickStep` entries for all the overlay opens required to reach it. `_navigate_to` replays these before clicking the final element.

**`_navigate_to`** — overlay-aware:
- After each click step, detects if an overlay opened (waits up to 2s for `[role="dialog"]`)
- If overlay opened: waits for `networkidle` + 1s React portal buffer before proceeding
- Falls back to `page.goto()` when `click_path` is empty

**Two-stage page stability wait** (`_wait_for_stability`):
1. `networkidle` (15s timeout) — wait for network to go quiet
2. Smart wait (8s max, 200ms polling) — DOM element count stable for 2 consecutive polls + no meaningful pending requests + real content present (not just skeletons)

**Meaningful pending requests filter**: excludes polling URLs (seen more than once), out-of-domain URLs, and static assets (`.png`, `.jpg`, `.svg`, `.css`, `.woff`).

**Real content detection**: `h1/h2` (non-skeleton), `tbody tr td`, `main p`, `[class*="card"] p`, `[class*="text"]` (non-skeleton). Deliberately broad for Chakra/MUI apps that use `<p>/<td>` instead of headings.

**Diff against previous crawl**: After BFS completes, pages not found in the current crawl are marked `status: "missing"` via `mark_pages_missing()`.

**`CrawlResult` dataclass:**
```python
@dataclass
class CrawlResult:
    site_name, site_url,
    total_pages, new_pages, updated_pages, missing_pages,
    duration_seconds,
    status: str    # "complete" | "failed"
    error: str | None
```

`run_crawl` **never raises** — all exceptions are caught and returned as `status="failed"`.

---

## Data Flow

```
main.py
  │
  ├─ _login_and_return / _restore_and_return  →  (browser, context, page)
  │
  └─ run_crawl(site_name, browser, context, page)
       │
       ├─ BFS queue: [QueueItem(url, canonical, click_path)]
       │
       └─ per page:
            ├─ _navigate_to(page, item)          # replay click_path
            ├─ nav_extractor.extract(page)
            │    ├─ dom_cleaner.extract_elements(page)     # JS → list[ElementData]
            │    └─ llm_classifier.classify(elements)      # GPT → list[PendingElement]
            │         └─ per pending element: click → classify result
            │              NAVIGATED      → NavElement(nav_link)
            │              OVERLAY_OPENED → push OverlayLevel, classify overlay elements
            │              DOM_EXPANDED   → re-classify new elements
            │              CONTENT_CHANGED → ContentTrigger
            │              NOTHING        → continue
            │
            ├─ dom_cleaner.extract_elements(page)          # all interactive labels
            ├─ content_extractor.extract(page)             # → PageContent
            ├─ [per content_trigger: click → extract_after_trigger → merge]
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
  "edge_storage": { "sessionStorage": {...}, "indexedDB": {...} },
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
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LLM_ANALYZER_DELAY` | `0.2` | Seconds between `llm_analyzer` calls (rate limit protection) |

All loaded via `python-dotenv` from `.env` file.

---

## Key Invariants and Design Rules

1. **One MongoDB client** — `database.py` owns a module-level `AsyncIOMotorClient` singleton. Nothing else touches MongoDB.

2. **One browser factory** — `browser.py` owns all Playwright construction. Nothing else calls `playwright.chromium.launch()`.

3. **`run_crawl` never raises** — exceptions are caught and returned as `CrawlResult(status="failed")`. Callers can always inspect the result.

4. **`click_path` is BFS-first** — the first time a canonical route is discovered determines its `click_path`. Later discoveries (from deeper or modal-dependent paths) are ignored via `queued_canonicals`. This ensures the cleanest possible navigation path.

5. **Token usage is append-only** — `token_usage` arrays in MongoDB are only ever `$push`ed into, never replaced. Full cost history accumulates across all crawl runs.

6. **LLM failures never stop the crawl** — `llm_classifier` returns `ClassifyResult([], None)` on failure, triggering the rule-based fallback. `llm_analyzer` falls back to `_heuristic_fallback()`. Neither raises.

7. **Page writes are incremental** — `append_page_to_site_map` is called after each page, not at the end. A mid-crawl crash preserves all pages processed so far.

8. **Selector stability** — generated CSS selectors prefer `aria-label` → `data-testid` → `href` → `role+text` → `tag+text`. Hash-class selectors (`[class*="css-0"]`) are explicitly rejected.

9. **`_navigate_to` is overlay-aware** — after each click step in a `click_path`, it detects if an overlay opened and waits for it to fully mount before proceeding. This handles modals that must be traversed en route to a target page.

10. **`dom_cleaner` scoping** — when an overlay is open, `dom_cleaner.extract_elements(page, root_selector=overlay_root)` scopes element extraction to inside the overlay. This prevents re-classifying base page elements that are blocked behind the backdrop.

---

## Adding a New Site

1. Edit `register_creds.py` → add entry to `SITES` dict
2. `uv run python register_creds.py`
3. `uv run python main.py <site_name>` — verify login works, close browser
4. `uv run python main.py <site_name> --crawl`

If the site uses a non-standard login flow (SSO, captcha, magic link), override `_smart_login_form` or handle manually in interactive mode first, then use `load_session()`.

---

## Debugging Tips

- `LOG_LEVEL=DEBUG` shows per-element classification reasoning, selector generation, and all click results
- `[NAV_EXTRACTOR]` log prefix — nav extraction events (click results, overlay open/close, state restore)
- `[CRAWL_ENGINE]` log prefix — BFS queue, navigation, stability waits
- `[LLM_CLASSIFIER]` log prefix — per-call token usage, classification breakdown
- `[DOM_CLEANER]` log prefix — element counts per extraction scope
- `[CONTENT_EXTRACTOR]` log prefix — per-field extraction counts
- Cost per page logged at `[CRAWL_ENGINE] 💰` lines: `calls=N | cost=$X.XXXXXX`
- Navigation failures logged at `[CRAWL_ENGINE] ❌ Element NOT VISIBLE` with full debug state dump