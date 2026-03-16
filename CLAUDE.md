# scraper

Automated site mapper and session manager. Logs into any authenticated web
application, crawls every reachable page, and produces a structured site map
stored in MongoDB — used by the Demo Agent to answer questions about any part
of a website it was not explicitly trained on.

---

## Project Structure

```
scraper/
├── main.py                  ← entry point
├── register_creds.py        ← register site credentials (run once per site)
├── login_logic.py           ← login, restore, session management
├── database.py              ← all MongoDB operations (single source of truth)
├── browser.py               ← Playwright factory: launch, context, page, token interception
├── logger.py                ← logging setup (call once at startup)
├── crawler/
│   ├── __init__.py
|   ├── models.py            ← QueueItem + ClickStep live here
│   ├── crawl_engine.py      ← BFS orchestrator (not yet implemented)
│   ├── nav_extractor.py     ← discovers all nav elements on a page (not yet implemented)
│   ├── url_normalizer.py    ← canonical route normalization (not yet implemented)
│   ├── content_extractor.py ← extracts page content into structured data (not yet implemented)
│   └── llm_analyzer.py      ← generates one-liner summary per page (not yet implemented)
├── specs/
│   ├── nav_extractor_spec.md
│   ├── url_normalizer_spec.md
│   ├── content_extractor_spec.md
│   ├── llm_analyzer_spec.md
│   └── crawl_engine_spec.md
├── pyproject.toml
├── .env
├── .env.example
└── CLAUDE.md
```

---

## Setup

```bash
# 1. Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Install dependencies
uv sync

# 3. Install Chromium
uv run playwright install chromium

# 4. Configure environment
cp .env.example .env
# Edit .env — set MONGO_URI and MONGO_DB if not using defaults

# 5. Start MongoDB (pick one)
brew services start mongodb-community   # macOS
sudo systemctl start mongod             # Linux
docker run -d -p 27017:27017 mongo:7    # Docker
```

---

## Workflow

### Session management only
```bash
# 1. Register your site credentials (edit SITES dict in register_creds.py first)
uv run python register_creds.py

# 2. Open site with session management
uv run python main.py xebit
```

### Full site crawl
```bash
uv run python main.py xebit --crawl
```

### What `main.py xebit` does
```
1. Look up "xebit" in MongoDB (scraper.login_info)
2. Check session age:
       ├─ No session or age > 20h  →  fresh login using stored credentials
       └─ Session fresh            →  restore from MongoDB
3. --crawl flag present            →  run full BFS crawl after session confirmed
4. Session restored to login page  →  auto re-login using stored password
```

---

## Module Responsibilities

### `database.py`
Single MongoDB client (module-level singleton). All other files import from here.
No other file touches MongoDB directly.

```python
# login_info collection
get_login_info(site_url)
get_login_info_by_name(name)
save_login_info(site_url, email, playwright_state, ...)
upsert_login_creds(name, site_url, email, password)   # called by register_creds
delete_login_info(site_url)
list_login_info()

# site_maps collection
get_site_map(site_name)
upsert_site_map(site_name, site_url, fields)
append_page_to_site_map(site_name, page_doc)          # incremental, crash-safe
mark_pages_missing(site_name, canonicals)
get_first_seen(previous_doc, canonical)
```

### `browser.py`
Playwright factory. Owns stealth setup and token interception.
Caller passes their own `token_store: dict` — browser.py populates it in place.
Caller attaches additional listeners (framenavigated, request tracking) themselves.

```python
launch_browser(playwright)               → Browser
make_context(browser, storage_state)     → BrowserContext
make_page(context, token_store)          → Page
# make_page always: applies stealth + attaches token interception
```

### `login_logic.py`
Owns the login flow. Imports from `database.py` and `browser.py`.

```python
# Public API (threaded — for interactive/notebook use)
fresh_login(email, password, site_url)
load_session(site_url)
delete_session(site_url)
list_sessions()

# Importable coroutines (used by main.py and crawl_engine)
_do_fresh_login(site_url, email, password)
_do_restore_session(site_url)
```

### `logger.py`
Call once at startup in `main.py` and `register_creds.py`.
Every module gets its own named logger via `logging.getLogger(__name__)`.

```python
setup_logging(level="INFO")   # override with LOG_LEVEL env var
```

---

## Login Logic

### Fresh login flow
```
1. Open site → click Login/Sign in button if not already on login page
2. _smart_login_form:
       ├─ Find email field (5 selectors in priority order)
       ├─ Multi-step: if password not visible → click Next/Continue, wait
       ├─ Fill password → click Submit (Enter fallback)
       └─ OTP: if no password field → wait 40s for manual completion
3. Verify: if URL still contains login/signin → bail
4. Save full session snapshot to MongoDB
5. Keep browser open, auto-save every 5 minutes
```

### Restore session flow
```
1. Fetch profile from MongoDB by site_url
2. Restore playwright_state (cookies + localStorage) via storage_state=
3. Inject edge storage (sessionStorage + IndexedDB) via add_init_script
4. Navigate: base domain → last_url → reload
5. If still on login page → re-login using stored password
```

### Token interception (browser.py)
Fires on every network response. Three layers:

| Layer | What it catches |
|---|---|
| Response headers | `Authorization`, `x-auth-token`, `x-csrf-token` |
| JSON body keys | `accessToken`, `refresh_token`, `sessionToken`, `jwt` … 20+ names |
| JWT heuristic | Any string starting with `eyJ` with exactly 2 dots, any key name |

Recursive dict search handles GraphQL `data: {}` wrappers.

---

## Crawl Output

Stored in `scraper.site_maps`. One document per site.

### Site-level document
```json
{
  "site_name": "xebit",
  "site_url": "https://xebit.ai",
  "crawl_status": "complete",
  "last_crawled_at": "...",
  "crawl_duration_s": 142.3,
  "total_pages": 38,
  "pages": [ ... ]
}
```

### Per-page object (inside `pages` array)
```json
{
  "canonical_route": "/billing/invoices",
  "raw_url": "https://xebit.ai/billing/invoices",
  "title": "Invoices",
  "nav_path": ["Dashboard", "Billing", "Invoices"],
  "click_path": [
    { "label": "Billing", "selector": "[class*='sidebar'] a[href='/billing']", "source_url": "..." },
    { "label": "Invoices", "selector": "...", "source_url": "..." }
  ],
  "one_liner": "Lists all invoices with date/status filters and CSV export.",
  "full_content": { ... },
  "external_links": [{ "label": "View on Stripe", "url": "https://stripe.com/..." }],
  "status": "active",
  "first_seen_at": "...",
  "last_seen_at": "..."
}
```

`click_path` is the exact replay sequence the Demo Agent uses to navigate
to any page programmatically from scratch.

`one_liner` is used by the Demo Agent router as an always-in-context
site map — one line per route, small enough to always fit in context.

`full_content` is the raw `PageContent` extraction — available to the
qa_agent tool for deep questions about specific pages.

---

## Demo Agent Integration

The scraper feeds three data layers to the Demo Agent:

| Layer | Source | Used for |
|---|---|---|
| **Route map** | `one_liner` per page | Always in router context — handles "show me billing" |
| **Current page** | `full_content` for active page | Answers questions about what's visible now |
| **Deep lookup** | `full_content` for any page | qa_agent tool — answers questions about any route |

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `MONGO_DB` | `scraper` | Database name (auto-created) |
| `LOG_LEVEL` | `INFO` | `DEBUG` for verbose output |
| `LLM_ANALYZER_DELAY` | `0.2` | Seconds between Claude API calls during crawl |

---

## MongoDB Collections

| Collection | Key | Purpose |
|---|---|---|
| `login_info` | `name` / `site_url` | Credentials + browser session state |
| `site_maps` | `site_name` | Crawl results — all discovered pages |

---

## Dependencies

| Package | Purpose |
|---|---|
| `playwright` | Browser automation |
| `playwright-stealth` | Anti-bot fingerprint evasion |
| `motor` | Async MongoDB driver |
| `pymongo` | MongoDB BSON types |
| `python-dotenv` | Load `.env` file |
| `anthropic` | Claude API — one-liner generation in llm_analyzer |