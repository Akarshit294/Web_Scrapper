# content_extractor.py — Specification

---

## Responsibility

Given a fully loaded, DOM-stable page, extract **everything that describes
what the page is about** — structured into a clean dict that `llm_analyzer`
uses to produce a human-readable summary.

It is purely a **reader** — it never clicks, never scrolls for navigation,
never modifies page state. It reads the DOM once and returns structured data.

**Runs after:** crawl engine confirms DOM stability (two-stage wait complete)
**Runs before:** llm_analyzer
**Called by:** crawl engine, once per unique canonical route

---

## Public API

```python
async def extract(page: Page) -> PageContent:
```

### Input
- `page` — Playwright Page object, fully loaded and DOM-stable

### Output
- `PageContent` dataclass (see below)

### Never raises
- All errors caught internally, logged, and return partial data
- Caller always gets a `PageContent` object, even if mostly empty

---

## Output Structure

```python
@dataclass
class PageContent:
    url: str                        # raw page.url at time of extraction
    title: str                      # <title> tag text
    headings: list[str]             # h1–h4 in DOM order, deduplicated
    table_headers: list[str]        # <th> and column header cells
    metric_cards: list[MetricCard]  # label + value pairs
    chart_labels: list[str]         # chart/graph labels and legends
    form_fields: list[str]          # visible input/select/textarea labels
    action_labels: list[str]        # button text (non-nav, non-skip)
    breadcrumb: list[str]           # breadcrumb trail if present
    empty_state: str | None         # empty state or error message if visible
    extracted_at: str               # ISO timestamp

@dataclass
class MetricCard:
    label: str      # e.g. "Total Revenue"
    value: str      # e.g. "$42,300"
    delta: str | None  # e.g. "+12% vs last month" if present
```

---

## Extraction Rules Per Field

### `title`
```
1. Read document.title
2. Fallback: first <h1> text if title is empty or generic ("Dashboard", "App", "Home")
3. Strip whitespace
```

### `headings`
```
1. Query all: h1, h2, h3, h4
2. Filter: visible only (offsetParent !== null)
3. Extract innerText, strip whitespace
4. Deduplicate (exact match)
5. Preserve DOM order
6. Exclude headings inside: <nav>, [role="navigation"], [class*="sidebar"]
   (those are nav labels, not content headings)
```

### `table_headers`
```
1. Query all: <th>, [role="columnheader"]
2. Also check first <tr> of any <table> — if all cells are bold or have
   header styling, treat as headers even if <td> not <th>
3. Extract text, strip whitespace
4. Deduplicate
5. Exclude tables inside nav containers
```

### `metric_cards`
Metric cards are label+value pairs — the most important content on dashboards.

**Pattern 1 — Explicit card structure:**
```
Query: [class*="card"], [class*="metric"], [class*="stat"],
       [class*="kpi"], [class*="summary"], [class*="widget"]
For each container:
    - Find the largest text node → likely the value
    - Find the smallest/secondary text node → likely the label
    - Find any delta text (contains % or ↑ ↓ + -) → delta
```

**Pattern 2 — Number + label proximity:**
```
Find all visible text nodes containing:
    - Currency: starts with $ £ € ¥ or ends with currency codes
    - Large numbers: >= 3 digits, optionally formatted (1,234 or 1.2K or 1.2M)
    - Percentages: number followed by %
For each matching value:
    - Look at the nearest preceding or following sibling/parent text → label
    - If label found → create MetricCard
```

**Pattern 3 — Definition lists:**
```
Query: <dl> → each <dt> is label, <dd> is value
```

Deduplication: if same label appears multiple times, keep first occurrence.

### `chart_labels`
```
Query candidates:
    [class*="chart"], [class*="graph"], [class*="plot"],
    [class*="legend"], [class*="axis"], svg text elements

Extract:
    - Legend item labels (color dot + text pairs)
    - Axis label text (x-axis, y-axis titles)
    - Chart title text (usually a heading directly above the chart container)
    - Tooltip label text if visible

Exclude:
    - Raw data values (numbers on axes — too granular)
    - Tick mark labels (1, 2, 3... or Jan, Feb...)
    — only keep semantic labels, not scale markers
```

### `form_fields`
```
Query: <label>, [for], aria-label on inputs, placeholder text

For each visible input/select/textarea:
    1. Check associated <label> via id/for relationship
    2. Fallback: aria-label attribute
    3. Fallback: placeholder attribute
    4. Fallback: nearest preceding text node

Extract label text, deduplicate.
Exclude: hidden inputs, type="submit", type="reset", type="hidden"
```

### `action_labels`
```
Query: button, [role="button"], input[type="submit"]
Filter: visible only
Extract: innerText or value attribute
Deduplicate

Exclude if text matches ACTION_SKIP_KEYWORDS (same list as nav_extractor):
    save, delete, remove, export, download, submit, cancel, confirm,
    upload, copy, share, logout, sign out, close, dismiss, reset,
    clear, print, send, apply, approve, reject, archive

Note: action_labels here are KEPT (unlike nav_extractor which skips them)
because for content analysis, knowing what actions a page supports
is valuable information for the LLM summary.
The crawl engine still won't click these — content_extractor just records them.
```

### `breadcrumb`
```
Query candidates:
    [role="navigation"][aria-label*="breadcrumb" i],
    [class*="breadcrumb"],
    nav ol, nav ul (when items look like a path trail)

Extract each item's text in order.
Strip separators (/, >, →, »)
Example output: ["Dashboard", "Billing", "Invoices"]

If no breadcrumb found → empty list []
```

### `empty_state`
```
Detect if page has no meaningful content (skeleton loaded but data is absent).

Check for:
    - Elements with class*="empty", class*="no-data", class*="zero-state"
    - Text patterns: "no results", "nothing here", "get started",
      "no data available", "0 items"
    - Page with headings but zero metric cards AND zero table headers
      AND zero chart labels → likely empty/loading state

If detected → extract the empty state message text
If not detected → None
```

---

## What Is Explicitly NOT Extracted

| Excluded | Reason |
|---|---|
| Table data rows | Too much noise, not useful for page summarisation |
| Raw chart data points | Too granular |
| Nav labels and sidebar text | That's nav_extractor's domain |
| Script / style tag content | Irrelevant |
| Cookie banners, modals | Overlay UI, not page content |
| Pagination controls | Not meaningful for summarisation |
| `display:none` elements | Not visible to user |
| Footer content | Copyright, legal text — low signal |
| Ads or third-party widgets | Noise |

---

## Visibility Check

Before extracting any element, verify it is visible:

```python
async def _is_visible(locator) -> bool:
    try:
        return await locator.is_visible() and await locator.evaluate(
            "el => el.offsetParent !== null && "
            "getComputedStyle(el).visibility !== 'hidden' && "
            "getComputedStyle(el).display !== 'none'"
        )
    except Exception:
        return False
```

---

## Internal Helper Functions (not exported)

```python
async def _extract_title(page) -> str
async def _extract_headings(page) -> list[str]
async def _extract_table_headers(page) -> list[str]
async def _extract_metric_cards(page) -> list[MetricCard]
async def _extract_chart_labels(page) -> list[str]
async def _extract_form_fields(page) -> list[str]
async def _extract_action_labels(page) -> list[str]
async def _extract_breadcrumb(page) -> list[str]
async def _detect_empty_state(page) -> str | None
```

Each helper is independently callable and independently error-handled.
If one fails, others still run.

---

## Error Handling

```
Each helper wrapped in try/except.
On any error:
    - Log warning with field name + error message
    - Return empty value for that field ([] or "" or None)
    - Never propagate — caller always gets a complete PageContent object
```

---

## Logging

All logs prefixed with `[CONTENT_EXTRACTOR]`

| Event | Level |
|---|---|
| Starting extraction on URL | INFO |
| Each field extracted: `{field}: {N} items found` | DEBUG |
| Empty state detected | INFO |
| Any helper failed: `{field} extraction failed: {error}` | WARNING |
| Extraction complete — summary of what was found | INFO |

---

## Dependencies

```python
from playwright.async_api import Page
from dataclasses import dataclass, field
from datetime import datetime, timezone
```

**No external dependencies. No API calls. No database calls.**

---

## Usage (from crawl engine)

```python
from crawler.content_extractor import extract, PageContent

# After two-stage wait and nav_extractor have run:
content: PageContent = await extract(page)

# Pass directly to llm_analyzer:
from crawler.llm_analyzer import analyze
summary = await analyze(content)
```

---

## Example Output

```python
PageContent(
    url="https://xebit.ai/billing/invoices",
    title="Invoices",
    headings=["Invoices", "Recent Activity", "Outstanding Balance"],
    table_headers=["Invoice #", "Date", "Amount", "Status", "Actions"],
    metric_cards=[
        MetricCard(label="Total Outstanding", value="$12,400", delta=None),
        MetricCard(label="Paid This Month", value="$8,200", delta="+14%"),
        MetricCard(label="Overdue", value="3", delta=None),
    ],
    chart_labels=["Monthly Billing Trend", "Paid", "Unpaid", "Overdue"],
    form_fields=["Search invoices", "Date range", "Status filter"],
    action_labels=["New Invoice", "Export CSV", "Send Reminder"],
    breadcrumb=["Dashboard", "Billing", "Invoices"],
    empty_state=None,
    extracted_at="2025-01-01T12:00:00Z"
)
```