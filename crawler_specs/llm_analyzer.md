# llm_analyzer.py — Specification

---

## Responsibility

Given a `PageContent` object from `content_extractor`, produce a **single
sentence** describing what the page is and what it contains.

This one-liner is stored permanently in MongoDB and used by the Demo Agent
router as a lightweight, always-available site map — one line per route,
small enough to always fit in context.

**Runs after:** content_extractor
**Called by:** crawl engine, once per unique canonical route
**Cost:** one cheap LLM call per page, at crawl time only — never at query time

---

## Public API

```python
async def analyze(content: PageContent) -> str:
```

### Input
- `content` — `PageContent` dataclass from `content_extractor.py`

### Output
- A single sentence string, max 20 words
- Always returns something — never raises, never returns empty string
- Fallback to heuristic if LLM call fails (see Fallback below)

### Example outputs
```
"Lists all invoices with date and status filters and a CSV export option."
"Form to create a new campaign with targeting, budget, and schedule settings."
"Overview dashboard showing total revenue, active users, and recent activity."
"Settings page for managing account details, password, and notification preferences."
```

---

## Model

gpt 4o mini 

---

## Prompt

```python
SYSTEM_PROMPT = """You are a concise technical writer documenting a web application.
Your job is to write exactly ONE sentence (maximum 20 words) that describes
what a page does and what key information or actions it contains.
Be specific and factual. Use present tense. No filler words."""

def _build_user_prompt(content: PageContent) -> str:
    parts = []

    if content.title:
        parts.append(f"Page title: {content.title}")

    if content.headings:
        parts.append(f"Headings: {', '.join(content.headings[:5])}")

    if content.metric_cards:
        labels = [m.label for m in content.metric_cards[:5]]
        parts.append(f"Metrics: {', '.join(labels)}")

    if content.table_headers:
        parts.append(f"Table columns: {', '.join(content.table_headers[:6])}")

    if content.chart_labels:
        parts.append(f"Charts: {', '.join(content.chart_labels[:4])}")

    if content.action_labels:
        parts.append(f"Actions: {', '.join(content.action_labels[:5])}")

    if content.form_fields:
        parts.append(f"Form fields: {', '.join(content.form_fields[:5])}")

    if content.breadcrumb:
        parts.append(f"Location: {' > '.join(content.breadcrumb)}")

    if content.empty_state:
        parts.append(f"Note: page shows empty state — '{content.empty_state}'")

    if not parts:
        return "This page appears to have no extractable content."

    return "\n".join(parts) + "\n\nWrite one sentence (max 20 words) describing this page."
```

---

## API Call

```python
async def analyze(content: PageContent) -> str:
    prompt = _build_user_prompt(content)

    try:
        response = await _call_claude(prompt)
        result = response.strip()

        # Sanity checks
        if not result:
            raise ValueError("Empty response from LLM")
        if len(result.split()) > 30:
            # Too long — truncate at last full stop within limit
            result = _truncate_to_sentence(result)

        logger.info(f"[LLM_ANALYZER] ✅ {content.url} → {result}")
        return result

    except Exception as e:
        logger.warning(f"[LLM_ANALYZER] ⚠️ LLM call failed for {content.url}: {e} — using fallback")
        return _heuristic_fallback(content)
```

---

## Heuristic Fallback

If the LLM call fails for any reason (network error, rate limit, timeout),
generate a one-liner from the raw data without any LLM call.

```python
def _heuristic_fallback(content: PageContent) -> str:
    """
    Build a best-effort one-liner from PageContent without LLM.
    Priority: title → headings → breadcrumb → generic fallback
    """
    parts = []

    # Start with title or first heading
    base = content.title or (content.headings[0] if content.headings else None)
    if base:
        parts.append(base)

    # Add what's on the page
    if content.metric_cards:
        parts.append(f"shows {len(content.metric_cards)} metrics")

    if content.table_headers:
        parts.append(f"includes a table with {', '.join(content.table_headers[:3])}")

    if content.action_labels:
        parts.append(f"actions: {', '.join(content.action_labels[:3])}")

    if content.form_fields:
        parts.append(f"form with {', '.join(content.form_fields[:3])}")

    if not parts:
        # Absolute last resort
        route = content.url.split("/")[-1].replace("-", " ").replace("_", " ")
        return f"Page at {route}." if route else "Application page."

    result = " — ".join(parts) + "."
    # Cap at reasonable length
    words = result.split()
    if len(words) > 25:
        result = " ".join(words[:25]) + "."

    return result
```

---

## Rate Limiting

The crawl engine may process many pages quickly. To avoid hitting API
rate limits, `llm_analyzer` should be called **sequentially**, not
concurrently. The crawl engine is responsible for this — it awaits
each `analyze()` call before moving to the next page.

If needed, a simple configurable delay can be added:
```python
INTER_CALL_DELAY_SECONDS = float(os.getenv("LLM_ANALYZER_DELAY", "0.2"))
```

---

## Error Handling

| Situation | Behaviour |
|---|---|
| LLM returns empty string | Log warning, use heuristic fallback |
| LLM returns >30 words | Truncate at last sentence boundary within limit |
| API rate limit (429) | Retry once after 5s, then heuristic fallback |
| API timeout | Heuristic fallback immediately |
| Any other exception | Log warning, heuristic fallback |
| `PageContent` has no data at all | Return heuristic fallback generic string |

**Never raises. Always returns a string.**

---

## Logging

All logs prefixed with `[LLM_ANALYZER]`

| Event | Level |
|---|---|
| LLM call starting for URL | DEBUG |
| One-liner generated successfully | INFO |
| LLM call failed, using fallback | WARNING |
| Rate limit hit, retrying | WARNING |
| Fallback one-liner generated | INFO |

---

## Dependencies

```python
from crawler.content_extractor import PageContent
from anthropic import AsyncAnthropic   # already in project deps
import os, asyncio, logging
```

---

## What This File Is NOT Responsible For

- Generating full page summaries (not needed — router reasons over raw PageContent)
- Classifying page type (the raw data already implies this)
- Any MongoDB operations (crawl engine handles storage)
- Deciding when to call analyze() (crawl engine decides)

---

## Usage (from crawl engine)

```python
from crawler.content_extractor import extract as extract_content
from crawler.llm_analyzer import analyze

# After two-stage wait:
content = await extract_content(page)
one_liner = await analyze(content)

# Both stored together in the page object:
page_doc = {
    "canonical_route": canonical,
    "nav_path": current_nav_path,
    "full_content": asdict(content),   # complete PageContent for qa_agent
    "one_liner": one_liner,            # for router's always-in-context site map
    ...
}
```

---

## Example

**Input `PageContent`:**
```
title: "Invoices"
headings: ["Invoices", "Outstanding Balance"]
metric_cards: [("Total Outstanding", "$12,400"), ("Overdue", "3")]
table_headers: ["Invoice #", "Date", "Amount", "Status"]
action_labels: ["New Invoice", "Export CSV", "Send Reminder"]
breadcrumb: ["Dashboard", "Billing", "Invoices"]
```

**LLM output:**
```
"Lists all invoices with outstanding balance metrics, status filters, and CSV export."
```

**Heuristic fallback output (if LLM fails):**
```
"Invoices — shows 2 metrics — includes a table with Invoice #, Date, Amount."
```