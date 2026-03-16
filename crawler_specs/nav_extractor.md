# nav_extractor — Detailed Specification

## Overview

The nav extractor answers one question per page:
**"What are all the interactive navigation elements on this page, and what does each one do?"**

It uses a stack-based model to handle any layered UI — modals, drawers, accordions,
nested overlays — without framework-specific knowledge. Classification of elements is
delegated entirely to an LLM, which sees a cleaned semantic representation of the DOM.
Mechanical browser work (clicking, waiting, restoring state) remains rule-based.

Three modules collaborate:

```
dom_cleaner.py      Extracts interactable elements from the live DOM.
                    Pure browser work. No LLM. Returns structured element data.

llm_classifier.py   Takes element data from dom_cleaner, calls GPT-4.1-mini,
                    returns classified PendingElement list ready for the crawler.

nav_extractor.py    Orchestrates the stack-based crawl loop.
                    Consumes PendingElement lists from llm_classifier.
                    Handles all clicking, overlay management, and state restore.
```

---

## Module 1: dom_cleaner.py

### Responsibility

Extract every potentially interactable element from the current page (or a scoped
overlay root) and return structured metadata per element — enough for the LLM to
classify each one and generate a stable selector, but no more.

Does NOT call the LLM. Does NOT click anything. Does NOT modify page state.
Pure DOM reader.

### Public API

```python
async def extract_elements(
    page: Page,
    root_selector: str = "",    # "" = full page, else scope to this container
) -> list[ElementData]
```

Returns a list of `ElementData` dicts. Never raises — returns empty list on failure.

### ElementData structure

```python
@dataclass
class ElementData:
    label:        str            # Best human-readable name for the element
    tag:          str            # HTML tag: "div", "button", "a", etc.
    role:         str | None     # ARIA role attribute if present
    aria_label:   str | None     # aria-label attribute if present
    href:         str | None     # href for anchor elements
    placeholder:  str | None     # placeholder for inputs
    in_table:     bool           # True if inside a <td> or <th>
    is_input:     bool           # True if tag is input/select/textarea
    rect_top:     float          # getBoundingClientRect().top — for sort order
    ancestor: AncestorData | None

@dataclass
class AncestorData:
    tag:       str               # e.g. "nav", "td", "div"
    role:      str | None        # ARIA role of ancestor
    cls:       str               # className truncated to 80 chars
    aria_label: str | None       # aria-label of ancestor
```

### Candidate collection — three layers

Layer 1 — Native interactive elements (always included):
```
button, a[href], input, select, textarea
```

Layer 2 — ARIA-enhanced elements (always included):
```
[role="button"], [role="menuitem"], [role="tab"],
[role="option"], [role="treeitem"], [aria-label], [aria-haspopup]
```

Layer 3 — Framework-rendered clickable divs/spans (conditional):
```
div, span, p, li — included only when ANY of:
  - typeof el.onclick === 'function'
  - el.getAttribute('onclick') !== null
  - el.getAttribute('tabindex') !== null
  - window.getComputedStyle(el).cursor === 'pointer'
```

All three layers are deduplicated by DOM node identity (WeakSet) so an element
matched by multiple selectors is only included once.

### Visibility filter

After collection, filter to only elements where ALL of:
```
getBoundingClientRect().width  > 0
getBoundingClientRect().height > 0
getComputedStyle().display    !== 'none'
getComputedStyle().visibility !== 'hidden'
getComputedStyle().opacity    !== '0'
offsetParent !== null
```

### Label extraction (priority order)

```
1. aria-label attribute
2. title attribute
3. innerText (strip whitespace, collapse runs, truncate to 60 chars)
4. placeholder attribute
5. value attribute (for inputs)
```

If no label found after all five, exclude the element entirely.

### Ancestor walk

For each element, walk up the DOM tree looking for the first ancestor that carries
structural meaning. Stop at the first match. If no meaningful ancestor found before
`document.body`, `ancestor` is `null`.

An ancestor is "meaningful" if it matches any of:

```
Semantic tags:    nav, header, aside, table, tr, td, th, dialog, section, form
ARIA roles:       navigation, dialog, alertdialog, grid, row, toolbar,
                  menu, menubar, listbox, tree, treegrid
Class hints:      sidebar, menu, nav, toolbar, modal, drawer, header,
                  footer, actions, panel (substring match, case-insensitive)
```

Only the ancestor's `tag`, `role`, `className` (truncated), and `aria-label` are
captured — not its full HTML. This keeps the payload small.

### Sort order

Sort all collected elements top-to-bottom, left-to-right by viewport position
(`rect.top` ascending, `rect.left` as tiebreaker). This ensures modals and headers
appear before page content in the LLM prompt.

### Element cap

Hard cap of 150 elements per call. If exceeded, log a warning and return the first
150 (which, due to sort order, will be the topmost elements — most likely to be nav).

### SVG handling

SVG elements are never included as candidates. When building label text, SVG children
of an element are ignored. The presence of an SVG is noted only as `[icon]` in the
label if no other text is found.

### No live handles stored

`ElementData` contains only serialisable primitive values. No Playwright element
handles. This means the data is safe across DOM mutations and navigations.

---

## Module 2: llm_classifier.py

### Responsibility

Take the `list[ElementData]` from `dom_cleaner`, call GPT-4.1-mini with a compact
prompt, and return a `list[PendingElement]` with classification, selector, and all
metadata needed for `nav_extractor` to process each element.

Does NOT touch the browser. Does NOT click anything.
Single responsibility: DOM data in → classified elements out.

### Public API

```python
async def classify(
    elements:    list[ElementData],
    base_domain: str,
    page_url:    str,
) -> list[PendingElement]
```

Never raises. On any failure (API error, malformed JSON, timeout), returns empty
list and logs the error. Caller falls back to rule-based `_collect_pending`.

### PendingElement structure

```python
@dataclass
class PendingElement:
    selector:        str          # CSS selector or Playwright locator string
    label:           str          # Human label for logging and re-resolution
    classification:  str          # "nav_link" | "expandable" | "action" | "external_link"
    href:            str | None   # Known destination URL if nav_link
    canonical_route: str | None   # normalize(href) if href is same-domain
    is_external:     bool
    nav_path_hint:   str          # e.g. "sidebar" or "Page Content"
    depth:           int          # 0 = top level, 1 = inside expanded item, etc.
```

### Prompt design

The prompt is built as a compact, index-keyed list. Each element takes one line:

```
[0] div(sidebar):"Agents"
[1] div(sidebar):"Train Agents"
[2] div(sidebar):"Configuration"
[3] button(header):"Start Demo" href=null
[4] button(table_row):"Edit agent" aria-label="Edit agent"
[5] button(page):"Create Agent"
[6] button(sidebar_expand):"Expand" aria-label="Expand"
```

Format per element:
```
[{idx}] {tag}({ancestor_context}):"{label}" {href_if_any} {aria_if_different}
```

Where `ancestor_context` is derived from ancestor data:
```
ancestor.tag is td/th              → "table_row"
ancestor.role is navigation        → "nav"
ancestor.cls contains sidebar      → "sidebar"
ancestor.cls contains menu         → "menu"
ancestor.tag is dialog             → "modal"
ancestor.cls contains toolbar      → "toolbar"
ancestor.tag is header             → "header"
ancestor.role is form / tag=form   → "form"
no meaningful ancestor             → "page"
```

Full prompt sent to LLM:

```
System:
You are a web crawler assistant. Given a list of interactable elements from a web
page, classify each one and generate a stable CSS selector.

Respond ONLY with a JSON array. No prose, no markdown, no explanation.
Each item must have:
  "idx":            integer (matches input index)
  "classification": "nav_link" | "expandable" | "action" | "external_link"
  "selector":       CSS selector string that uniquely identifies this element
  "nav_path_hint":  short string describing context, e.g. "sidebar", "modal", "page"
  "reasoning":      one sentence (for debugging only, not stored)

Rules:
- nav_link:      navigates to a different route when clicked. Includes sidebar items,
                 tabs, breadcrumb links, and any <a href> to a same-domain URL.
- expandable:    opens new content inline or in an overlay without navigating.
                 Includes accordion toggles, dropdown triggers, modal openers.
- action:        performs a data operation. Never navigates. Includes save, delete,
                 submit, edit, copy. Table row buttons are always action.
- external_link: <a href> pointing to a different domain.

Selector generation rules (in priority order):
1. aria-label attribute:   button[aria-label="Edit agent"]
2. data-testid attribute:  [data-testid="create-btn"]
3. stable id:              #submit-button  (skip if looks auto-generated)
4. href (anchors):         a[href="/dashboard/agents"]
5. role + text:            [role="tab"]:has-text("Overview")
6. own class + text:       [class*="css-979g66"]:has-text("Agents")
7. tag + text:             button:has-text("Save")
NEVER use nth-child or positional selectors.

User:
Page URL: /dashboard/agents
Page domain: xebit.ai

Elements:
[0] div(sidebar):"Agents"
[1] div(sidebar):"Train Agents"
[2] button(page):"Create Agent"
[3] button(table_row):"Edit agent" aria-label="Edit agent"
[4] button(table_row):"Delete agent" aria-label="Delete agent"
[5] button(sidebar):"" aria-label="Expand"
```

### Expected response

```json
[
  {
    "idx": 0,
    "classification": "nav_link",
    "selector": "[class*='css-979g66']:has-text('Agents')",
    "nav_path_hint": "sidebar",
    "reasoning": "Sidebar item with icon and label, inside nav stack."
  },
  {
    "idx": 1,
    "classification": "nav_link",
    "selector": "[class*='css-979g66']:has-text('Train Agents')",
    "nav_path_hint": "sidebar",
    "reasoning": "Sibling sidebar item."
  },
  {
    "idx": 2,
    "classification": "action",
    "selector": "button:has-text('Create Agent')",
    "nav_path_hint": "page",
    "reasoning": "Primary page action, opens creation flow."
  },
  {
    "idx": 3,
    "classification": "action",
    "selector": "button[aria-label='Edit agent']",
    "nav_path_hint": "table_row",
    "reasoning": "Table row action button."
  },
  {
    "idx": 4,
    "classification": "action",
    "selector": "button[aria-label='Delete agent']",
    "nav_path_hint": "table_row",
    "reasoning": "Table row action button."
  },
  {
    "idx": 5,
    "classification": "expandable",
    "selector": "button[aria-label='Expand']",
    "nav_path_hint": "sidebar",
    "reasoning": "Expand trigger with no href, likely accordion."
  }
]
```

### Post-processing

After receiving the LLM response:

1. Parse JSON — if malformed, return empty list (caller falls back).
2. For each item:
   - Look up the corresponding `ElementData` by `idx`.
   - If `classification` is `nav_link` and `ElementData.href` is present:
     - Call `normalize(href)` → `canonical_route`
     - Set `is_external = not _is_same_domain(href, base_domain)`
   - If `classification` is `action` → skip (do not add to result).
   - Build `PendingElement` from LLM output + ElementData.
3. Return `list[PendingElement]` — actions already excluded.

### Model and call parameters

```python
model       = "gpt-4.1-mini"
max_tokens  = 1500            # enough for 50 elements with reasoning
temperature = 0.0             # classification must be deterministic
```

### Retry and fallback

Single retry on 429 (rate limit), 5 second delay — same pattern as `llm_analyzer`.
On any other error or second failure: log warning, return `[]`.
Caller in `nav_extractor.py` falls back to the legacy `_collect_pending` path.

### Token cost estimate

~200 input tokens per page (prompt + 30 element descriptions).
~400 output tokens per page (JSON response for 30 elements).
At gpt-4.1-mini pricing: ~$0.001 per page. Negligible.

---

## Module 3: nav_extractor.py

### Responsibility

Orchestrate the full extraction loop using the stack-based model.
Drive `dom_cleaner` and `llm_classifier` for element discovery.
Handle all browser interaction: clicking, waiting, overlay management, state restore.

### What is removed vs current implementation

```
REMOVED (replaced by dom_cleaner + llm_classifier):
  CANDIDATE_SELECTORS         — hardcoded selector list
  ACTION_KEYWORDS             — keyword-based action detection
  _collect_pending()          — entire candidate collection function
  _classify()                 — rule-based element classifier
  _generate_selector()        — rule-based selector generator
  _build_nav_path_hint()      — DOM ancestor walker (now in dom_cleaner)
  _depth_from_hint()          — depth calculator (now in llm_classifier output)
  _looks_auto_generated()     — ID auto-detection helper

KEPT UNCHANGED:
  ClickResult enum
  PageSnapshot dataclass
  OverlayLevel dataclass
  NavElement dataclass
  PendingElement dataclass    — gains fields from LLM output
  _is_interactable()          — elementFromPoint check
  _classify_click_result()    — framenavigated event-based classifier
  _snapshot_page()            — overlay count + DOM count fingerprint
  _find_overlay_root_selector() — topmost overlay container detector
  _scroll_page()              — reveal lazy-loaded nav items
  _close_overlay()            — Escape → close button → backdrop cascade
  _restore_state()            — replay trigger selectors after accidental nav
  _resolve_descriptor()       — re-query live handle from stored selector + label
  _deduplicate()              — dedup by canonical_route, selector, label+hint
  extract()                   — public API, signature unchanged
```

### Data flow inside extract()

```
extract() called by crawl_engine
  │
  ├─ dom_cleaner.extract_elements(page, root_selector="")
  │     Returns list[ElementData]
  │
  ├─ llm_classifier.classify(elements, base_domain, page_url)
  │     Returns list[PendingElement]   ← actions already excluded
  │
  ├─ Seed base OverlayLevel with PendingElement deque
  │
  └─ Main loop: while overlay_stack:
        current = overlay_stack[-1]
        
        if current.pending empty:
            if base level → done
            else → _close_overlay() → pop stack → continue
        
        descriptor = current.pending.popleft()
        current.explored.add(descriptor.selector)
        
        if nav_link or external_link:
            → append NavElement to result_list
            → continue   (no click needed — href already known)
        
        if expandable:
            → _resolve_descriptor()   re-query live handle
            → _is_interactable()      elementFromPoint check
            → pre_snap = _snapshot_page()
            → handle.click()
            → _classify_click_result() via framenavigated events
            
            NAVIGATED:
              → append NavElement (nav discovered via click)
              → _restore_state()
              
            OVERLAY_OPENED:
              → _find_overlay_root_selector()
              → dom_cleaner.extract_elements(page, root_selector)
              → llm_classifier.classify(new_elements, ...)
              → push new OverlayLevel with classified pending
              
            DOM_EXPANDED:
              → dom_cleaner.extract_elements(page, root_selector=current.root)
              → llm_classifier.classify(new_elements, ...)
              → filter out already_explored + already_pending
              → extendleft onto current.pending   (process immediately)
              
            OVERLAY_CLOSED:
              → pop overlay_stack
              
            NOTHING:
              → continue
        
  → _deduplicate(result_list)
  → return list[NavElement]
```

### Fallback path

If `llm_classifier.classify()` returns empty (API failure):

```python
if not pending:
    logger.warning("[NAV_EXTRACTOR] LLM classifier returned empty — falling back")
    pending = await _collect_pending(
        page, base_domain,
        overlay_root_selector = root_selector,
        already_explored      = set(),
        already_pending       = set(),
    )
```

`_collect_pending` is kept in the codebase exactly as-is, used only as fallback.
This ensures a failed LLM call degrades gracefully to the old behaviour rather than
producing zero results.

### OverlayLevel — updated fields

```python
@dataclass
class OverlayLevel:
    trigger_selector:      str
    trigger_label:         str
    overlay_root_selector: str
    explored:              set[str]    = field(default_factory=set)
    pending:               deque       = field(default_factory=deque)
```

No change to this dataclass. The LLM output slots directly into `pending` as
`PendingElement` objects — same type as before, just populated differently.

### Interactability check — unchanged

`_is_interactable()` runs before every click regardless of how the element was
classified. The LLM may generate a selector that points to a covered or disabled
element. The `elementFromPoint` check is the final safety gate.

### _resolve_descriptor — minor update

The label-based fallback chain is:

```
1. Re-query by stored selector → verify label matches (exact string)
2. page.get_by_text(label, exact=True)   — Playwright native, finds leaf node
3. Tag-scoped :has-text() for button/a/[role] elements
4. Log warning, return None → element skipped
```

No change from current implementation.

### Public API — unchanged

```python
async def extract(
    page: Page,
    base_domain: str,
    url_normalizer: Callable,
    engine_queue: list,
) -> list[NavElement]:
```

`crawl_engine.py` requires no changes.

---

## File layout after implementation

```
crawler/
  dom_cleaner.py          NEW
  llm_classifier.py       NEW
  nav_extractor.py        MODIFIED  (removes rule-based classification,
                                     adds calls to dom_cleaner + llm_classifier,
                                     keeps all browser mechanics)
  models.py               UNCHANGED
  url_normalizer.py       UNCHANGED
  content_extractor.py    UNCHANGED
  llm_analyzer.py         UNCHANGED
  crawl_engine.py         UNCHANGED
```

---

## Constants and configuration

```python
# dom_cleaner.py
MAX_ELEMENTS        = 150    # hard cap per extract_elements() call
LABEL_MAX_CHARS     = 60     # truncate labels
ANCESTOR_CLASS_MAX  = 80     # truncate ancestor className
SCROLL_WAIT_MS      = 400    # wait after scrolling before collecting

# llm_classifier.py
MODEL               = "gpt-4.1-mini"
MAX_TOKENS          = 1500
TEMPERATURE         = 0.0
RETRY_DELAY_SECONDS = 5.0    # wait on 429 before single retry

# nav_extractor.py
CLICK_SETTLE_MS     = 600    # wait window for framenavigated events
OVERLAY_SETTLE_MS   = 400    # wait after overlay open/close/restore
```

---

## Error handling principles

| Failure point                  | Behaviour                                      |
|-------------------------------|------------------------------------------------|
| `dom_cleaner` JS eval fails    | Return `[]`, log error                         |
| `llm_classifier` API error     | Return `[]`, nav_extractor falls back to rules |
| `llm_classifier` JSON malformed| Return `[]`, nav_extractor falls back to rules |
| `_resolve_descriptor` fails    | Skip element, log warning, continue loop       |
| `_is_interactable` returns False| Skip element silently, continue loop          |
| `handle.click()` raises        | Skip element, log warning, continue loop       |
| `_restore_state` fails         | Stop extraction, log error, return partial     |
| `_close_overlay` fails         | Log warning, pop stack anyway, continue        |

---

## What this spec does NOT cover

- `content_extractor.py` — unchanged, separate concern
- `llm_analyzer.py` — unchanged, separate concern  
- `crawl_engine.py` — unchanged, nav_extractor's public API is stable
- Authentication / session management — handled upstream in `login_logic.py`
- MongoDB writes — handled in `crawl_engine.py`