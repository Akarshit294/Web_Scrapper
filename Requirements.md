# Site Mapper & Content Extractor — Requirements & Approach

---

## What This System Does

An automated bot that logs into any authenticated web application, systematically
explores every reachable page, tracks exactly how to reach each one, and produces
a structured catalog of the entire site — stored in MongoDB, ready to query.

---

## Requirements

### R1 — Authenticated Access
- Uses the existing `login_logic.py` session system
- Crawl starts only after a verified, active session is confirmed
- If session is expired, triggers fresh login before crawling begins

### R2 — Navigation Discovery
The crawler must find and interact with every type of navigation element:
- Sidebar links and nested sidebar sections (expanded by clicking)
- Top navigation bars and dropdown menus
- Tab bars within pages
- Internal `<a href>` links in page content
- `<button>` and `[role="button"]` elements that trigger route changes
- Elements with `[role="tab"]`, `[role="menuitem"]`, `[role="navigation"]`

Collapsible / expandable nav sections must be actively clicked open to
reveal sub-items before the crawler moves on.

### R3 — Crawl Boundary
- The crawler **never navigates to external URLs**
- "In scope" = same base domain (e.g. `app.xebit.ai`)
- Subdomains are out of scope unless explicitly configured per site
- External links (different domain) are **recorded but not followed**:
  - Which element triggered it
  - The destination URL
  - Labeled as `type: "external_link"` in the output

### R4 — Page Identity & URL Normalization
A "new page" is defined as a URL change where the **canonical route** has not
been seen before. Canonical route is derived by normalizing the raw URL:

```
Raw URL                              →  Canonical Route
/users/8471/profile                  →  /users/{id}/profile
/orders/3f2a-b1c2-d3e4/details       →  /orders/{id}/details
/billing/invoices?month=jan&page=2   →  /billing/invoices
/dashboard#section-3                 →  /dashboard
/billing/invoices                    →  /billing/invoices   (unchanged)
```

Rules:
- Numeric path segments → `{id}`
- UUID path segments → `{id}`
- Query strings → stripped entirely
- Hash fragments → stripped entirely

The visited set is keyed on canonical route, not raw URL.
DOM-only changes (no URL change) are not treated as new pages.

### R5 — Crawl Strategy
- **Breadth-first**: fully explore all links at the current depth level
  before going deeper
- Gives clean, usable partial results if crawl is interrupted
- Queue + visited set managed in memory during a crawl run
- Max depth is configurable per site (default: no limit)

### R6 — Action vs Navigation Filtering
Not every clickable element is a navigation element. The crawler must
skip elements that are clearly actions, not routes:

Skip if text matches (case-insensitive):
`save`, `delete`, `remove`, `export`, `download`, `submit`, `cancel`,
`confirm`, `upload`, `copy`, `share`, `logout`, `sign out`

Skip if element type is:
`input`, `textarea`, `select`, `[type="submit"]`, `[type="reset"]`

### R7 — Content Analysis (LLM-powered)
Upon arriving at each new page, the crawler extracts and sends the
following to the LLM for analysis:

- Page `<title>`
- All heading tags: `h1` through `h4`
- Table headers and column names
- Chart/graph labels and legends
- Key metric labels (numbers with labels near them)
- Button and action labels
- Any visible form field labels

LLM is asked to return a structured summary:
```json
{
  "page_purpose": "one sentence describing what this page is for",
  "key_data": ["list of data points or metrics visible on this page"],
  "key_actions": ["list of things a user can do on this page"],
  "page_type": "dashboard | list | detail | form | settings | report | other"
}
```

### R8 — Re-crawl Support
- Each crawl run is timestamped
- On re-crawl, existing pages are **updated**, new pages are **added**,
  and pages no longer reachable are flagged as `status: "missing"`
- Re-crawl is triggered manually: `uv run python main.py xebit --crawl`

### R9 — MongoDB Output Structure
One document per site in a `site_maps` collection.

```json
{
  "site_name": "xebit",
  "site_url": "https://xebit.ai",
  "last_crawled_at": "2025-01-01T00:00:00Z",
  "crawl_status": "complete | in_progress | failed",
  "total_pages": 42,
  "pages": [
    {
      "canonical_route": "/billing/invoices",
      "raw_url": "https://xebit.ai/billing/invoices",
      "title": "Invoices",
      "nav_path": ["Dashboard", "Billing", "Invoices"],
      "page_purpose": "Displays all invoices with filtering by date and status",
      "key_data": ["invoice number", "amount", "due date", "status"],
      "key_actions": ["filter by date", "export CSV", "view invoice detail"],
      "page_type": "list",
      "external_links": [
        { "label": "View on Stripe", "url": "https://stripe.com/..." }
      ],
      "status": "active | missing",
      "first_seen_at": "2025-01-01T00:00:00Z",
      "last_seen_at": "2025-01-01T00:00:00Z"
    }
  ]
}
```

---

## Approach

### Phase 1 — Session & Entry
1. Call `load_session(site_name)` from `login_logic.py`
2. Verify we are not on a login page before starting
3. Record the starting URL as the root page and add it to the queue

### Phase 2 — Nav Expansion (before crawling begins)
Before the BFS queue runs, do a one-time pass on the current page to:
1. Find all collapsible sidebar sections and expand them
2. Find all dropdown menus and open them
3. Wait for newly revealed elements to render
4. This ensures the initial queue is as complete as possible from the start

### Phase 3 — BFS Crawl Loop
```
while queue is not empty:
    take next URL from queue
    navigate to it
    wait for networkidle (confirms SPA content has loaded)

    normalize URL → canonical route
    if canonical route in visited → skip
    mark canonical route as visited

    expand any collapsible nav on this page
    extract all interactive elements
    for each element:
        classify: navigation / action / external
        if navigation → add canonical route to queue (if not visited)
        if external   → record it, do not follow
        if action     → skip

    extract page content for LLM analysis
    call LLM → get structured summary
    save page object to MongoDB
```

### Phase 4 — LLM Content Analysis
- Page content is cleaned before sending (strip scripts, styles, noise)
- LLM is called once per unique page
- Response is parsed and stored directly in the page object
- If LLM call fails → store raw extracted headings as fallback

### Phase 5 — Crawl Completion
1. Mark `crawl_status: "complete"` and `last_crawled_at` in MongoDB
2. On re-crawl: diff against previous pages array
   - New canonical routes → insert as new page objects
   - Existing routes → update `last_seen_at` and re-run content analysis
   - Routes not seen in this crawl → mark `status: "missing"`

---

## File Plan

```
scraper/
├── main.py                ← adds --crawl flag to trigger crawler
├── register_creds.py      ← unchanged
├── login_logic.py         ← unchanged
├── crawler/
│   ├── __init__.py
│   ├── crawl_engine.py    ← BFS loop, queue management, orchestration
│   ├── nav_extractor.py   ← finds + classifies all nav elements on a page
│   ├── url_normalizer.py  ← canonical route logic
│   ├── content_extractor.py ← pulls clean text/headings from page DOM
│   └── llm_analyzer.py    ← LLM call + response parsing
├── pyproject.toml
├── .env
└── CLAUDE.md
```

---

## Key Technical Decisions Summarised

| Decision | Choice | Reason |
|---|---|---|
| Crawl strategy | Breadth-first | Clean partial results, easier to debug |
| Page identity | URL change + canonical route normalization | Avoids duplicate visits from filters/pagination |
| SPA detection | `networkidle` wait after every navigation | Works for both SPAs and traditional apps |
| Nav expansion | Active clicking of collapsible elements | Finds all hidden sub-routes |
| Content analysis | LLM-powered (Claude API) | Genuinely intelligent summaries vs brittle heuristics |
| External links | Record but never follow | Safe boundary + useful data |
| Storage | 1 doc per site, flat `pages` array | Simple to query, no nesting complexity |
| Re-crawl | Manual trigger via `--crawl` flag | On-demand, diffed against previous results |