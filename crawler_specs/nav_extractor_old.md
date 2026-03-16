# nav_extractor.py — Specification (Revised)

---

## Responsibility

Given a fully loaded page, return a **complete, classified list of every
interactive element** worth knowing about — with all collapsibles expanded
and all lazy-loaded nav items revealed.

It does **not** crawl. It does **not** decide what to visit next.
It only answers the question: *"What is on this page right now?"*

The crawl engine consumes this list and decides what to do with it.

---

## What It Returns

A list of `NavElement` objects. One object per discovered element.

```python
@dataclass
class NavElement:
    label: str                   # human-readable text or aria-label
    element_type: str            # see classification below
    href: str | None             # destination if known, None if JS-driven
    canonical_route: str | None  # normalized href (None for externals/actions)
    is_external: bool            # True if href points outside the base domain
    selector: str                # stable CSS selector — used by engine for click replay
    nav_path_hint: str           # breadcrumb context e.g. "Sidebar > Billing"
    depth: int                   # 0 = top level, 1 = revealed after expansion, etc.
```

> **Note:** `locator` removed from the dataclass. Locators are live Playwright
> objects tied to current page state — they do not survive navigation or go_back().
> The crawl engine uses `selector` to re-find elements when replaying click_path.

### Element Types

| Type | Description |
|---|---|
| `nav_link` | Has an href, in-scope, leads to a different route |
| `expandable` | No href (or href="#"), clicking reveals sub-items |
| `tab` | `[role="tab"]` — switches view within current page |
| `external_link` | href points outside the base domain |
| `action` | Clearly a functional button, not navigation — **excluded from output** |

---

## Inputs

```python
async def extract(
    page: Page,
    base_domain: str,           # e.g. "xebit.ai" — used for scope checks
    url_normalizer: Callable,   # from url_normalizer.py
    engine_queue: list,         # crawl engine's BFS queue — to add accidental nav URLs
) -> list[NavElement]:
```

---

## Internal State (per extraction session)

```python
working_list: list[NavElement] = []
processed_expandables: set[str] = set()
# Tracks selectors of expandables already attempted (success or skip).
# Never retried within the same extraction session.
# Key reason: after an accidental go_back(), children of previously
# expanded elements are already in working_list — re-opening is redundant.
```

---

## Internal Algorithm — The Settle Loop

```
working_list = []
processed_expandables = set()

loop (max 5 iterations):

    1. SCROLL
       - Scroll main window to bottom
       - Find elements with overflow:scroll or overflow:auto
         inside <nav>, [role="navigation"], [class*="sidebar"]
         → scroll each to bottom
       - Wait 500ms for DOM to settle after scrolling

    2. EXTRACT
       - Query all candidate elements (see Candidate Selectors)
       - Deduplicate raw candidates by DOM identity
       - For each candidate:
           a. Generate stable selector  (see Selector Generation)
           b. If selector in processed_expandables → skip (already handled)
           c. Classify element  (see Classification Logic)
           d. If type == action → skip, do not add to working_list
           e. If type == expandable → run Expansion Logic
           f. Else → build NavElement, append to working_list

    3. COMPARE
       - Count working_list now vs count at start of this iteration
       - If new elements were added → repeat loop
       - If nothing new added → settled, break

deduplicate working_list  (see Deduplication Rules)
return working_list
```

Max iterations: **5** — safety cap to prevent infinite loops.
Log a warning if cap is hit.

---

## Candidate Selectors

Queried in priority order. Higher priority = more likely navigation.

```python
CANDIDATE_SELECTORS = [
    # Explicit nav roles
    "[role='navigation'] a",
    "[role='navigation'] button",
    "[role='menuitem']",
    "[role='tab']",

    # Semantic nav elements
    "nav a",
    "nav button",

    # Common sidebar patterns
    "[class*='sidebar'] a",
    "[class*='sidebar'] button",
    "[class*='menu'] a",
    "[class*='menu'] button",
    "[class*='nav'] a",
    "[class*='nav'] button",

    # Top bar / header
    "header a",
    "header button",

    # Generic fallback
    "a[href]",
    "button",
]
```

---

## Selector Generation

nav_extractor generates a **stable CSS selector string** for every element.
This selector is stored in `NavElement.selector` and used by the crawl engine
to replay click_path steps after any navigation.

**Priority — use first attribute that exists and is unique on the page:**

```
1. [data-testid="..."]
2. #id  (only if id does not look auto-generated)
3. tag[aria-label="..."]
4. a[href="..."]  (anchors only)
5. [class*="nearest-nav-container-class"] tag:has-text("label")
6. tag:has-text("label")  (broad fallback)
7. parent > tag:nth-child(N)  (last resort — least stable)
```

```python
async def _generate_selector(element_handle) -> str:

    # 1. data-testid
    testid = await element_handle.get_attribute("data-testid")
    if testid:
        return f'[data-testid="{testid}"]'

    # 2. id (skip auto-generated ones)
    el_id = await element_handle.get_attribute("id")
    if el_id and not _looks_auto_generated(el_id):
        return f'#{el_id}'

    tag = await element_handle.evaluate("el => el.tagName.toLowerCase()")

    # 3. aria-label + tag
    aria = await element_handle.get_attribute("aria-label")
    if aria:
        return f'{tag}[aria-label="{aria}"]'

    # 4. href (anchors)
    href = await element_handle.get_attribute("href")
    if href and href not in ("#", "") and "javascript" not in href:
        return f'a[href="{href}"]'

    # 5. nearest nav container class + tag + text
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

    # 6. text only
    if text:
        return f'{tag}:has-text("{text}")'

    # 7. nth-child (last resort)
    return await element_handle.evaluate("""
        el => {
            const idx = [...el.parentNode.children].indexOf(el) + 1;
            return `${el.parentNode.tagName.toLowerCase()} > `
                 + `${el.tagName.toLowerCase()}:nth-child(${idx})`;
        }
    """)


def _looks_auto_generated(id_str: str) -> bool:
    """Detect framework-generated IDs like ':r1:', 'comp-3', 'a8f3c2d1'."""
    import re
    return bool(re.match(r'^[:r]|^\w+-\d+$|^[a-f0-9]{8,}$', id_str))
```

---

## Classification Logic

Run in order. First match wins.

```
1. If element text (lowercase) matches ACTION_KEYWORDS → action (skip)

2. If tag is <input>, <textarea>, <select>,
   or type in {submit, reset, hidden} → action (skip)

3. If href exists AND href not in {"#", ""} AND not "javascript:...":
       → call is_navigable(href) from url_normalizer
       → if not navigable → action (skip)
       → if same domain  → nav_link,  canonical_route = normalize(href)
       → if diff domain  → external_link, is_external = True

4. If element has [role="tab"] → tab

5. If no href OR href in {"#", "javascript:void(0)", "javascript:"} :
       → expandable (confirmed or rejected during Expansion Logic)

6. If element is inside <nav>, [role="navigation"], [class*="sidebar"]
   and did not match rules 1–5 → nav_link
   (nav container is a strong implicit signal)

7. Anything else → action (skip)
```

### ACTION_KEYWORDS

```python
ACTION_KEYWORDS = {
    "save", "delete", "remove", "export", "download", "submit",
    "cancel", "confirm", "upload", "copy", "share", "logout",
    "sign out", "log out", "close", "dismiss", "reset", "clear",
    "print", "send", "apply", "approve", "reject", "archive"
}
```

---

## Expansion Logic

Called when element is classified as `expandable`.
Selector added to `processed_expandables` **immediately** — before anything
else — so this element is never retried even if go_back() is called.

```
1. processed_expandables.add(selector)   ← always, regardless of outcome

2. SAFETY CHECK (Option A guard):
   Re-read live href from element
   If href exists and not in {"#", "javascript:"} :
       → reclassify as nav_link
       → add NavElement to working_list
       → return

3. url_before = page.url

4. CLICK the element

5. WAIT up to 1000ms for:
   - New child elements in DOM  OR
   - URL change

6. CHECK URL:
   If page.url != url_before:
       → ACCIDENTAL NAVIGATION detected
       → normalize(page.url) → append QueueItem to engine_queue
       → await page.go_back()
       → await page.wait_for_load_state("networkidle")
       → reclassify element as nav_link
       → add NavElement to working_list
       → return

       NOTE: Do NOT re-open any previously expanded expandables.
       Their children are already captured in working_list.
       Their selectors are in processed_expandables — won't be retried.
       No data is lost.

7. CHECK DOM:
   If new children appeared:
       → expansion confirmed
       → children naturally discovered in next settle loop iteration
         (they are new candidates in the EXTRACT step)
       → depth of children = current element depth + 1

   If no new children appeared:
       → false expandable → do not add to working_list
```

---

## Why Expanded Expandables Are NOT Re-opened After go_back()

When accidental navigation happens during expansion of element N:

```
expandable 1  → expanded ✅  → children in working_list ✅
expandable 2  → expanded ✅  → children in working_list ✅
expandable 3  → click → ACCIDENT → go_back()
```

After go_back():
- `working_list` is in memory — untouched, still has all children from 1 and 2
- `processed_expandables` has selectors for 1, 2, and 3 — none will be retried
- Settle loop continues: picks up any remaining unprocessed elements
- Net result: zero data loss, zero redundant clicks

Re-opening 1 and 2 would be wasted work and risk further accidents.

---

## nav_path_hint Construction

Each element gets a breadcrumb string showing its structural context on the page.

```
Examples:
  "Sidebar > Billing"            ← inside Billing section of sidebar
  "Top Nav > Settings"           ← inside Settings dropdown in header
  "Sidebar > Reports > Finance"  ← nested, revealed after expansion
  "Page Content"                 ← in main body, no nav ancestor found
```

```python
async def _build_nav_path_hint(element_handle) -> str:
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
```

---

## Deduplication Rules

Applied to `working_list` before returning:

1. **Same `canonical_route`** → keep element with lower `depth`
2. **Same `selector`** → keep first occurrence
3. **Same `label` + same `nav_path_hint`** → keep first occurrence
4. **External links** → deduplicate by raw `href`

---

## What Is NOT nav_extractor's Job

| Not its job | Whose job |
|---|---|
| Deciding what to visit next | crawl engine |
| Writing to MongoDB | crawl engine |
| Normalizing URLs | url_normalizer.py (called internally) |
| Analyzing page content | content_extractor.py |
| Tracking visited canonical routes | crawl engine |
| Re-opening expandables after go_back() | Not needed — see above |

---

## Error Handling

| Situation | Behaviour |
|---|---|
| Element stale mid-extraction | Catch, skip, log warning |
| Expansion click raises exception | Catch, add to processed_expandables, skip, log warning |
| Accidental navigation during expansion | Add URL to queue, go_back(), reclassify as nav_link |
| go_back() fails | Log error, abort extraction, return working_list as-is |
| Settle loop hits max 5 iterations | Break, log warning with URL + iteration count |
| Scroll fails on a container | Catch, continue — scroll is best-effort |
| Selector generation falls to nth-child | Log debug, use it |

---

## Logging

All logs prefixed with `[NAV_EXTRACTOR]`

| Event | Level |
|---|---|
| Starting extraction on URL | INFO |
| Settle loop iteration N — X new elements | INFO |
| Expanding: {label} ({selector}) | DEBUG |
| Expansion confirmed: {label} — {N} new children | DEBUG |
| False expandable skipped: {label} | DEBUG |
| Accidental navigation → {url} — going back | WARNING |
| Settle loop hit max iterations on {url} | WARNING |
| Stale element skipped: {label} | WARNING |
| Selector fell back to nth-child: {label} | DEBUG |
| Extraction complete — {N} elements in {N} iterations | INFO |

---

## Dependencies

```python
from playwright.async_api import Page
from dataclasses import dataclass
from crawler.url_normalizer import normalize, is_navigable
import asyncio, logging, re
```

No external API calls. No MongoDB operations.

---

## Usage (from crawl engine)

```python
from crawler.nav_extractor import extract, NavElement

elements = await extract(
    page=page,
    base_domain="xebit.ai",
    url_normalizer=normalize,
    engine_queue=queue,
)

for el in elements:
    if el.element_type == "nav_link":
        queue.append(QueueItem(
            url=el.href,
            canonical=el.canonical_route,
            nav_path=current_nav_path + [el.label],
            click_path=current_click_path + [ClickStep(
                label=el.label,
                selector=el.selector,
                nav_path_hint=el.nav_path_hint,
                source_url=page.url,
            )],
            source_url=page.url,
            element_label=el.label,
            element_selector=el.selector,
        ))
    elif el.element_type == "external_link":
        external_links.append({"label": el.label, "url": el.href})
    # tabs: recorded in working_list but engine does not add to queue
    # expandables: never in output — their children are
```