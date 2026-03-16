# url_normalizer.py — Specification

---

## Responsibility

Pure utility module. Takes any raw URL or path string, returns a
**canonical route** — a clean, normalized path string suitable for
use as a unique page identifier in the visited set and MongoDB.

**Pure function. No I/O. No side effects. No external dependencies.**

---

## Public API

```python
def normalize(
    url: str,
    heuristic: bool = False
) -> str:
```

### Input
- Any of:
  - Full URL: `https://xebit.ai/billing/invoices?month=jan#top`
  - Protocol-relative: `//xebit.ai/billing/invoices`
  - Absolute path: `/billing/invoices?month=jan`
  - Relative path: `billing/invoices` (normalized to `/billing/invoices`)

### Output
- Always a clean absolute path string starting with `/`
- Examples:
  - `"/billing/invoices"`
  - `"/users/{id}/profile"`
  - `"/"`

### Raises
- `ValueError` if input is empty string or not a string
- `ValueError` if input is clearly not a URL/path (e.g. `javascript:void(0)`, `mailto:`, `tel:`)

---

## Normalization Rules (applied in order)

### Step 1 — Reject invalid inputs
```
if input is empty → raise ValueError("Empty URL")
if input starts with "javascript:", "mailto:", "tel:", "data:" → raise ValueError(f"Non-navigable URL: {url}")
```

### Step 2 — Strip protocol and host
```
"https://xebit.ai/billing/invoices"  →  "/billing/invoices"
"//xebit.ai/billing/invoices"        →  "/billing/invoices"
"/billing/invoices"                  →  "/billing/invoices"  (unchanged)
"billing/invoices"                   →  "/billing/invoices"  (prepend slash)
```

Use `urllib.parse.urlparse` — split out the `path` component only.

### Step 3 — Strip query string
```
"/billing/invoices?month=jan&page=2"  →  "/billing/invoices"
```

### Step 4 — Strip hash fragment
```
"/dashboard#section-3"  →  "/dashboard"
```

### Step 5 — Normalize index routes
```
"/foo/index"       →  "/foo"
"/foo/index.html"  →  "/foo"
"/foo/index.htm"   →  "/foo"
"/index"           →  "/"
"/index.html"      →  "/"
```

Match only the final path segment. Case-insensitive.

### Step 6 — Normalize trailing slash
```
"/billing/invoices/"  →  "/billing/invoices"
"/"                   →  "/"               (root preserved — only exception)
```

### Step 7 — Segment normalization (dynamic segment replacement)

Split the path on `/` and evaluate each segment individually.

#### Strict mode (default, `heuristic=False`)

Replace segment with `{id}` if it matches:

| Pattern | Example | Regex |
|---|---|---|
| Pure integer | `8471`, `0`, `123456` | `^\d+$` |
| UUID v4 (with hyphens) | `3f2a1b4c-d5e6-7890-abcd-ef1234567890` | `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$` |
| UUID (no hyphens) | `3f2a1b4cd5e678` (32 hex chars) | `^[0-9a-f]{32}$` |

Everything else is left exactly as-is.

```
/users/8471/profile          →  /users/{id}/profile
/orders/3f2a1b4c-d5e6-.../d  →  /orders/{id}/d
/billing/invoices            →  /billing/invoices   (unchanged)
/reports/q4-2024-summary     →  /reports/q4-2024-summary  (unchanged — strict)
```

#### Heuristic mode (`heuristic=True`)

In addition to the strict rules above, also replace with `{id}` if:

| Pattern | Example | Rationale |
|---|---|---|
| Digit-hybrid slug | `q4-2024`, `v2-beta-3`, `order-98712` | Contains digits mixed with hyphens |
| Year pattern | `2024`, `2023` (4-digit starting with 19xx or 20xx) | Likely a date segment, not a route |
| Very long segment | any segment > 40 chars | Likely a hash or token |
| Looks like a date | `2024-01-15`, `jan-2024` | ISO or human date in path |

```
/reports/q4-2024-summary     →  /reports/{id}       (heuristic)
/products/iphone-15-pro-max  →  /products/{id}       (heuristic — long slug)
/archive/2024/january        →  /archive/{id}/{id}   (heuristic — year + month slug)
```

> ⚠️ Heuristic mode risks route collisions. Distinct pages may map to
> the same canonical route. Use only when you accept that risk.

---

## Helper Functions (internal, not exported)

```python
def _strip_host(url: str) -> str:
    """Extract path from full URL or return path as-is."""

def _normalize_index(path: str) -> str:
    """Collapse /index, /index.html, /index.htm from final segment."""

def _normalize_segment_strict(segment: str) -> str:
    """Replace provably-dynamic segments with {id}. Strict mode."""

def _normalize_segment_heuristic(segment: str) -> str:
    """Extend strict with slug/date/long-segment patterns."""
```

---

## Additional Exported Utility

```python
def is_same_route(url_a: str, url_b: str, heuristic: bool = False) -> bool:
    """
    Returns True if two URLs normalize to the same canonical route.
    Convenience wrapper — just compares normalize(a) == normalize(b).
    """

def is_navigable(url: str) -> bool:
    """
    Returns True if the URL is something a browser can navigate to.
    Returns False for javascript:, mailto:, tel:, data:, #-only fragments.
    Useful for pre-filtering before calling normalize().
    """
```

---

## Behaviour Table

| Input | `heuristic=False` | `heuristic=True` |
|---|---|---|
| `https://xebit.ai/billing/invoices?month=jan` | `/billing/invoices` | `/billing/invoices` |
| `/users/8471/profile` | `/users/{id}/profile` | `/users/{id}/profile` |
| `/orders/3f2a1b4c-d5e6-7890-abcd-ef1234567890` | `/orders/{id}` | `/orders/{id}` |
| `/reports/q4-2024-summary` | `/reports/q4-2024-summary` | `/reports/{id}` |
| `/products/iphone-15-pro-max` | `/products/iphone-15-pro-max` | `/products/{id}` |
| `/dashboard#section-3` | `/dashboard` | `/dashboard` |
| `/billing/invoices/` | `/billing/invoices` | `/billing/invoices` |
| `/foo/index.html` | `/foo` | `/foo` |
| `/index.html` | `/` | `/` |
| `billing/invoices` | `/billing/invoices` | `/billing/invoices` |
| `/` | `/` | `/` |
| `javascript:void(0)` | `ValueError` | `ValueError` |
| `mailto:x@y.com` | `ValueError` | `ValueError` |
| `` (empty) | `ValueError` | `ValueError` |

---

## Error Handling

| Situation | Behaviour |
|---|---|
| Empty string | `raise ValueError("Empty URL")` |
| Non-navigable scheme | `raise ValueError(f"Non-navigable URL: {url}")` |
| Malformed URL that urlparse can't handle | Return input stripped of query/hash as best-effort, log warning |

---

## Logging

All logs prefixed with `[URL_NORMALIZER]`

| Event | Level |
|---|---|
| Heuristic mode active | DEBUG (logged once on first call) |
| Segment replaced with `{id}` | DEBUG |
| Malformed URL best-effort fallback | WARNING |

---

## Dependencies

```python
import re
from urllib.parse import urlparse
```

**Standard library only. Zero third-party dependencies.**

---

## Tests (expected coverage before coding other modules)

```python
# Strict mode
assert normalize("https://xebit.ai/users/123/profile") == "/users/{id}/profile"
assert normalize("/billing/invoices?page=2&filter=active") == "/billing/invoices"
assert normalize("/dashboard#overview") == "/dashboard"
assert normalize("/foo/index.html") == "/foo"
assert normalize("/index") == "/"
assert normalize("/billing/invoices/") == "/billing/invoices"
assert normalize("/") == "/"
assert normalize("billing/invoices") == "/billing/invoices"
assert normalize("/reports/q4-2024-summary") == "/reports/q4-2024-summary"

# Heuristic mode
assert normalize("/reports/q4-2024-summary", heuristic=True) == "/reports/{id}"
assert normalize("/products/iphone-15-pro-max", heuristic=True) == "/products/{id}"

# Utilities
assert is_same_route("/billing/?page=1", "/billing?page=2") == True
assert is_navigable("javascript:void(0)") == False
assert is_navigable("https://xebit.ai/billing") == True

# Errors
try:
    normalize("javascript:void(0)")
    assert False, "Should have raised"
except ValueError:
    pass
```

---

## Usage (from nav_extractor and crawl_engine)

```python
from crawler.url_normalizer import normalize, is_navigable, is_same_route

# In nav_extractor — before classifying an element's href
if not is_navigable(href):
    skip element

canonical = normalize(href)

# In crawl_engine — before adding to visited set
canonical = normalize(page.url)
if canonical in visited:
    continue
visited.add(canonical)
```