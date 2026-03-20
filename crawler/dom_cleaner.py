"""
crawler/dom_cleaner.py
======================
Extracts every interactable element from the current page (or a scoped overlay
root) and returns structured metadata per element.

This is the data-collection half of nav extraction. It answers:
    "What interactive elements exist on this page right now?"

The output feeds llm_classifier.py which answers:
    "What is each element's purpose — nav, action, expandable, external?"

Pure DOM reader.
- Does NOT call the LLM.
- Does NOT click anything.
- Does NOT modify page state.
- Never raises — returns [] on any failure.
"""

import logging
from dataclasses import dataclass

from playwright.async_api import Page

logger = logging.getLogger(__name__)


# ── Constants ─────────────────────────────────────────────────────────────────

MAX_ELEMENTS      = 150   # hard cap — first N by viewport position (top-to-bottom)
LABEL_MAX_CHARS   = 60    # truncate labels before sending to LLM
ANCESTOR_CLS_MAX  = 80    # truncate ancestor className
SCROLL_WAIT_MS    = 400   # settle time after scrolling


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class AncestorData:
    """
    The nearest DOM ancestor that carries structural meaning —
    tells the LLM where this element lives in the page hierarchy.

    Only tag, role, class snippet, and aria-label are captured —
    never full HTML, to keep the LLM prompt small.
    """
    tag:        str
    role:       str | None
    cls:        str             # truncated to ANCESTOR_CLS_MAX chars
    aria_label: str | None


@dataclass
class ElementData:
    """
    All metadata the LLM needs to:
      1. Classify the element (nav_link | expandable | action | external_link)
      2. Generate a stable CSS selector for it

    No live Playwright handles stored — all primitive values.
    Safe across DOM mutations and page navigations.
    """
    label:          str             # Best human-readable name
    tag:            str             # HTML tag: "div", "button", "a", etc.
    role:           str | None      # ARIA role attribute if present
    aria_label:     str | None      # aria-label attribute if present
    href:           str | None      # href for anchor elements
    placeholder:    str | None      # placeholder for input elements
    in_table:       bool            # True if element is inside <td> or <th>
    is_input:       bool            # True if tag is input / select / textarea
    rect_top:       float           # getBoundingClientRect().top — sort key
    own_classes:    list[str]       # element's own CSS classes (for selector gen)
    sibling_labels: list[str]       # sibling labels for group context
    container_label: str | None     # heading/aria-label of the nearest meaningful
                                    # ancestor container, e.g. "Select a voice"
                                    # for a <tr> inside a voice picker dialog.
                                    # Gives LLM semantic purpose of the container.
    ancestors:      list[AncestorData]  # ALL structural ancestors, nearest first
    selector:       str


# ── Public API ────────────────────────────────────────────────────────────────

async def extract_elements(
    page: Page,
    root_selector: str = "",
) -> list[ElementData]:
    """
    Extract all interactable elements from the current page.

    Parameters
    ----------
    page           : Fully loaded Playwright page.
    root_selector  : CSS selector scoping extraction to a container.
                     Pass the overlay root selector when extracting inside
                     an open modal or drawer. Empty string = full page.

    Returns
    -------
    list[ElementData] sorted top-to-bottom by viewport position.
    Empty list on any failure — never raises.
    """
    await _scroll_page(page, root_selector)

    try:
        raw: list[dict] = await page.evaluate(
            _EXTRACTION_JS,
            {
                "rootSelector":   root_selector,
                "maxElements":    MAX_ELEMENTS,
                "labelMax":       LABEL_MAX_CHARS,
                "ancestorClsMax": ANCESTOR_CLS_MAX,
            },
        )
    except Exception as exc:
        logger.error("[DOM_CLEANER] JS evaluation failed: %s", exc)
        return []

    if not raw:
        logger.debug(
            "[DOM_CLEANER] No elements found (root='%s')",
            root_selector or "page",
        )
        return []

    result: list[ElementData] = []
    for item in raw:
        try:
            raw_ancestors = item.get("ancestors") or []
            ancestors = []
            for anc in raw_ancestors:
                try:
                    ancestors.append(AncestorData(
                        tag        = anc["tag"],
                        role       = anc.get("role") or None,
                        cls        = anc.get("cls") or "",
                        aria_label = anc.get("ariaLabel") or None,
                    ))
                except Exception:
                    continue

            result.append(ElementData(
                label           = item["label"],
                tag             = item["tag"],
                role            = item.get("role") or None,
                aria_label      = item.get("ariaLabel") or None,
                href            = item.get("href") or None,
                placeholder     = item.get("placeholder") or None,
                in_table        = bool(item.get("inTable")),
                is_input        = bool(item.get("isInput")),
                rect_top        = float(item.get("rectTop", 0)),
                own_classes     = list(item.get("ownClasses") or []),
                sibling_labels  = list(item.get("siblingLabels") or []),
                container_label = item.get("containerLabel") or None,
                ancestors       = ancestors,
                selector        = item["selector"],  
            ))
        except Exception as exc:
            logger.debug("[DOM_CLEANER] Skipping malformed element: %s", exc)
            continue

    logger.info(
        "[DOM_CLEANER] Extracted %d elements (root='%s')",
        len(result),
        root_selector or "page",
    )
    return result


# ── Scroll helper ─────────────────────────────────────────────────────────────

async def _scroll_page(page: Page, root_selector: str) -> None:
    """
    Scroll the main window and any overflow containers within scope
    to ensure lazy-rendered items are in the DOM before collection.
    """
    try:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass

    try:
        scope_selector = root_selector or "body"
        await page.evaluate(
            """selector => {
                const scope = document.querySelector(selector) || document.body;
                const walk = node => {
                    const s = window.getComputedStyle(node);
                    if (s.overflow  === 'scroll' || s.overflow  === 'auto' ||
                        s.overflowY === 'scroll' || s.overflowY === 'auto') {
                        node.scrollTop = node.scrollHeight;
                    }
                    for (const child of node.children) walk(child);
                };
                walk(scope);
            }""",
            scope_selector,
        )
    except Exception:
        pass

    await page.wait_for_timeout(SCROLL_WAIT_MS)


# ── Core JS extraction ────────────────────────────────────────────────────────
#
# Runs entirely inside the browser. One evaluate() call = one round trip.
# Returns an array of plain objects — no DOM handles, no Playwright types.
#
# Structure:
#   1. Scope to root container (or full body)
#   2. Collect candidates in three layers (native → ARIA → clickable divs)
#   3. Deduplicate by WeakSet node identity
#   4. Filter for visibility
#   5. Sort top-to-bottom by viewport position
#   6. Walk ancestors to find first structurally meaningful one
#   7. Extract label, own classes, and all relevant attributes
#   8. Return up to MAX_ELEMENTS plain objects

# _EXTRACTION_JS = """
# (args) => {
#     const { rootSelector, maxElements, labelMax, ancestorClsMax } = args;

#     const generateSelector = (el) => {
#         const tag = el.tagName.toLowerCase();
        
#         // 1. aria-label (most stable)
#         const ariaLabel = el.getAttribute('aria-label');
#         if (ariaLabel && ariaLabel.trim()) {
#             const normalized = ariaLabel
#                 .replace(/^(Expand|Collapse|Show|Hide|Open|Close)$/i, 'Toggle')
#                 .replace(/^(Expand|Collapse) All$/i, 'Toggle All');

#             const escaped = normalized.replace(/"/g, '\\\\"');
#             // Check if unique
#             try {
#                 const matches = document.querySelectorAll(`[aria-label="${escaped}"]`);
#                 if (matches.length === 1) {
#                     return `[aria-label="${escaped}"]`;
#                 }
#                 // Not unique - might need scoping, but return it anyway
#                 // nav_extractor will scope it to overlay_root_selector if needed
#                 return `${tag}[aria-label="${escaped}"]`;
#             } catch (e) {
#                 // Selector invalid, fall through
#             }
#         }
        
#         // 2. data-testid
#         const testid = el.getAttribute('data-testid');
#         if (testid && testid.trim()) {
#             return `[data-testid="${testid}"]`;
#         }
        
#         // 3. href (for links)
#         if (tag === 'a') {
#             const href = el.getAttribute('href');
#             if (href && href !== '#' && href !== '' && !href.includes('javascript:')) {
#                 // Truncate long hrefs
#                 const shortHref = href.length > 60 ? href.slice(0, 60) : href;
#                 return `a[href="${shortHref}"]`;
#             }
#         }
        
#         // 4. role + text
#         const role = el.getAttribute('role');
#         if (role && role.trim()) {
#             const clone = el.cloneNode(true);
#             clone.querySelectorAll('svg').forEach(s => s.remove());
#             const text = (clone.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40);
#             if (text) {
#                 const escapedText = text.replace(/"/g, '\\\\"');
#                 return `[role="${role}"]:has-text("${escapedText}")`;
#             }
#         }
        
#         // 5. tag + text (if label exists)
#         const clone = el.cloneNode(true);
#         clone.querySelectorAll('svg').forEach(s => s.remove());
#         const text = (clone.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40);
#         if (text) {
#             const escapedText = text.replace(/"/g, '\\\\"');
#             return `${tag}:has-text("${escapedText}")`;
#         }
        
#         // 6. Fallback: nth-child
#         const parent = el.parentElement;
#         if (parent) {
#             const index = Array.from(parent.children).indexOf(el) + 1;
#             const parentTag = parent.tagName.toLowerCase();
#             return `${parentTag} > ${tag}:nth-child(${index})`;
#         }
        
#         // Last resort
#         return tag;
#     };

#     // ── 1. Scope ─────────────────────────────────────────────────────────────

#     const root = rootSelector
#         ? (document.querySelector(rootSelector)
#         : document.body;
#     if (!root) return [];

#     // ── 2. Candidate collection — three layers ────────────────────────────────

#     const seen       = new WeakSet();
#     const candidates = [];

#     const add = el => {
#         if (!el || seen.has(el)) return;
#         seen.add(el);
#         candidates.push(el);
#     };

#     // Layer 1: native interactive elements — always included
#     root.querySelectorAll('button, a[href], input, select, textarea')
#         .forEach(add);

#     // Layer 2: ARIA-enhanced elements — always included
#     root.querySelectorAll([
#         '[role="button"]',
#         '[role="menuitem"]',
#         '[role="tab"]',
#         '[role="option"]',
#         '[role="treeitem"]',
#         '[aria-label]',
#         '[aria-haspopup]',
#     ].join(', ')).forEach(add);

#     // Layer 3a: framework-rendered clickable divs/spans/p/li
#     // Leaf-node rule: skip any element that has non-SVG children.
#     // Skip elements inside <tr> — the row is the clickable unit (Layer 3b).
#     // Skip elements inside <button> or <a> — those are already collected
#     // by Layer 1 as native interactive elements. Collecting their inner
#     // <p>/<span> children separately causes duplicate labels and wrong
#     // selectors being stored in click_paths.
#     root.querySelectorAll('div, span, p, li, h1, h2, h3, h4').forEach(el => {
#         // Skip cells/leaves inside a table row
#         if (el.closest('tr')) return;

#         // Skip text nodes inside native interactive elements (button, a)
#         // These are already captured as the parent element in Layer 1.
#         if (el.closest('button, a')) return;

#         // Leaf-node guard: skip containers with non-SVG child elements
#         if (el.querySelector(':scope > *:not(svg)')) return;

#         const s          = window.getComputedStyle(el);
#         const parentEl   = el.parentElement;
#         const parentCursor = parentEl
#             ? window.getComputedStyle(parentEl).cursor
#             : 'auto';

#         if (
#             typeof el.onclick === 'function'         ||
#             el.getAttribute('onclick')   !== null    ||
#             el.getAttribute('tabindex')  !== null    ||
#             s.cursor      === 'pointer'              ||
#             parentCursor  === 'pointer'   // leaf inside a clickable parent
#         ) {
#             add(el);
#         }
#     });

#     // Layer 3b: clickable table rows (<tr> with cursor:pointer or onclick).
#     // Leaf-node rule does NOT apply here — <tr> contains <td> children by
#     // design and IS the clickable unit, not a layout container.
#     root.querySelectorAll('tr').forEach(el => {
#         const s = window.getComputedStyle(el);
#         if (
#             typeof el.onclick === 'function'      ||
#             el.getAttribute('onclick') !== null   ||
#             s.cursor === 'pointer'
#         ) {
#             add(el);
#         }
#     });


#     // ── 3. Visibility filter ──────────────────────────────────────────────────
#     // Exclude elements that are not actually rendered and visible.

#     const visible = candidates.filter(el => {
#         const r = el.getBoundingClientRect();
#         const s = window.getComputedStyle(el);
#         return (
#             r.width  > 0               &&
#             r.height > 0               &&
#             s.display    !== 'none'    &&
#             s.visibility !== 'hidden'  &&
#             s.opacity    !== '0'       &&
#             el.offsetParent !== null
#         );
#     });


#     // ── 4. Sort by viewport position (top-to-bottom, left-to-right) ───────────
#     // Ensures overlays/modals (which render at top of stack) come first.
#     // When z-index stacking makes rect.top equal, left-to-right is tiebreaker.

#     visible.sort((a, b) => {
#         const ra = a.getBoundingClientRect();
#         const rb = b.getBoundingClientRect();
#         return (ra.top - rb.top) || (ra.left - rb.left);
#     });


#     // ── 5. Ancestor walk ──────────────────────────────────────────────────────
#     // Collect ALL structural ancestors up to body — not just the first.
#     // Returning the full list lets _ancestor_context apply ARIA-based priority:
#     //   role=dialog beats <table> beats <nav>, regardless of which is nearer.
#     // This correctly identifies a <tr> inside a <dialog> as modal context,
#     // not table context — without any framework-specific logic.

#     const STRUCTURAL_TAGS = new Set([
#         'nav', 'header', 'aside', 'table', 'tbody', 'tr', 'td', 'th',
#         'dialog', 'section', 'form', 'footer', 'main',
#     ]);

#     const MEANINGFUL_ROLES = new Set([
#         'navigation', 'dialog', 'alertdialog', 'grid', 'row',
#         'toolbar', 'menu', 'menubar', 'listbox', 'tree', 'treegrid',
#         'banner', 'complementary', 'contentinfo', 'region',
#     ]);

#     // Class hints — only words that carry unambiguous semantic meaning.
#     // Deliberately NOT including short/hash-like patterns (css-0 etc).
#     // These are only used as last resort when ARIA and structural tags give nothing.
#     const CLASS_HINTS = [
#         'sidebar', 'drawer', 'toolbar', 'modal', 'dialog',
#         'flyout', 'popover', 'dropdown', 'overlay',
#     ];

#     const findAncestors = el => {
#         const results = [];
#         let node = el.parentElement;
#         while (node && node !== document.body) {
#             const tag  = node.tagName.toLowerCase();
#             const role = (node.getAttribute('role') || '').toLowerCase();
#             const cls  = (node.className  || '').toLowerCase();

#             if (
#                 STRUCTURAL_TAGS.has(tag)             ||
#                 (role && MEANINGFUL_ROLES.has(role))  ||
#                 CLASS_HINTS.some(h => cls.includes(h))
#             ) {
#                 results.push({
#                     tag:       tag,
#                     role:      node.getAttribute('role') || null,
#                     cls:       (node.className || '').slice(0, ancestorClsMax),
#                     ariaLabel: node.getAttribute('aria-label') || null,
#                 });
#             }
#             node = node.parentElement;
#         }
#         return results;  // nearest first
#     };


#     // ── 6. Label extraction ───────────────────────────────────────────────────
#     // Priority: aria-label → title → first direct text → full innerText → placeholder → value
#     //
#     // "First direct text" step: for buttons/divs that contain a heading <p> or
#     // <span> alongside a description paragraph, we want just the heading, not
#     // the full concatenated innerText. Example:
#     //   <button><p>Website Demo Agent</p><p>Create an agent to...</p></button>
#     // Full innerText = "Website Demo AgentCreate an agent to..." (noisy, truncated)
#     // First direct child text = "Website Demo Agent" (clean, precise)

#     const getLabel = el => {
#         // 1. aria-label — always most reliable
#         const ariaLabel = (el.getAttribute('aria-label') || '').trim();
#         if (ariaLabel) return ariaLabel.slice(0, labelMax);

#         // 2. title
#         const title = (el.title || '').trim();
#         if (title) return title.slice(0, labelMax);

#         // 3. First short text label anywhere in the element's subtree.
#         //    Uses querySelector to find the first <p>, <span>, or heading
#         //    whose text is ≤40 chars — that's the title, not a description.
#         //    Works regardless of wrapper depth:
#         //      button → div.chakra-stack → div.wrapper → p  (2 levels deep)
#         //      button → span (1 level deep)
#         //    Skips elements whose text is too long (descriptions, body copy).
#         const TEXT_TAGS = 'p, span, h1, h2, h3, h4, h5, h6';
#         const labelEl = el.querySelector(TEXT_TAGS);
#         if (labelEl) {
#             const clone = labelEl.cloneNode(true);
#             clone.querySelectorAll('svg').forEach(s => s.remove());
#             const t = (clone.innerText || '').replace(/\\s+/g, ' ').trim();
#             if (t.length > 0 && t.length <= 40) return t.slice(0, labelMax);
#         }

#         // 4. Full innerText — SVG children stripped
#         const clone = el.cloneNode(true);
#         clone.querySelectorAll('svg').forEach(svg => svg.remove());
#         const text = (clone.innerText || '').replace(/\\s+/g, ' ').trim();
#         if (text) return text.slice(0, labelMax);

#         // 5. placeholder (inputs)
#         const ph = (el.getAttribute('placeholder') || '').trim();
#         if (ph) return ph.slice(0, labelMax);

#         // 6. value (inputs with no placeholder)
#         const val = (el.value || '').trim();
#         if (val) return val.slice(0, labelMax);

#         return null;
#     };


#     // ── 7. Own classes ────────────────────────────────────────────────────────
#     // Returned so llm_classifier can generate class-scoped selectors like:
#     //   [class*="css-979g66"]:has-text("Agents")
#     // Up to 5 classes, non-empty only.

#     const getOwnClasses = el =>
#         [...(el.classList || [])].filter(c => c.length > 0).slice(0, 5);


#     // ── 8. Sibling labels ─────────────────────────────────────────────────────
#     // Labels of direct siblings in the same parent container (max 5).
#     // Gives the LLM grouping context: seeing ["Train Agents", "Configuration",
#     // "Demo History"] as siblings of "Agents" immediately signals a sidebar nav.
#     // Omit long or multiline sibling text — those are data rows, not nav groups.

#     const getSiblingLabels = (el) => {
#         const parent = el.parentElement;
#         if (!parent || parent === document.body) return [];
#         const labels = [];
#         for (const child of parent.children) {
#             if (child === el) continue;
#             const lbl = getLabel(child);
#             if (lbl && !lbl.includes('\\n') && lbl.length <= 30) {
#                 labels.push(lbl);
#             }
#             if (labels.length >= 5) break;
#         }
#         return labels;
#     };


#     // ── 9. Container label ────────────────────────────────────────────────────
#     // The human-readable heading of the nearest meaningful ancestor container.
#     // Examples:
#     //   A <tr> inside a "Select a voice" dialog → "Select a voice"
#     //   A button inside a "Voice Settings" section → "Voice Settings"
#     //
#     // How we find it:
#     //   1. aria-label on the container (most reliable)
#     //   2. aria-labelledby → text of the referenced element
#     //   3. First <h1-h6> or role=heading child of the container
#     //   4. First short text child of the container (≤ 40 chars)
#     //
#     // This gives the LLM semantic purpose of the context — "Select a voice"
#     // immediately signals that these rows are voice options, not nav links.

#     const getContainerLabel = (el) => {
#         let node = el.parentElement;
#         while (node && node !== document.body) {
#             const tag  = node.tagName.toLowerCase();
#             const role = (node.getAttribute('role') || '').toLowerCase();
#             const cls  = (node.className || '').toLowerCase();

#             const isStructural = (
#                 STRUCTURAL_TAGS.has(tag)              ||
#                 (role && MEANINGFUL_ROLES.has(role))   ||
#                 CLASS_HINTS.some(h => cls.includes(h))
#             );

#             if (isStructural) {
#                 // 1. aria-label on the container itself
#                 const ariaLbl = (node.getAttribute('aria-label') || '').trim();
#                 if (ariaLbl && ariaLbl.length <= 50) return ariaLbl;

#                 // 2. aria-labelledby → text of the referenced element
#                 const labelledBy = node.getAttribute('aria-labelledby');
#                 if (labelledBy) {
#                     const ref = document.getElementById(labelledBy);
#                     if (ref) {
#                         const refText = (ref.innerText || '').replace(/\\s+/g, ' ').trim();
#                         if (refText && refText.length <= 50) return refText;
#                     }
#                 }

#                 // 3. First heading child
#                 const heading = node.querySelector('h1, h2, h3, h4, h5, h6, [role="heading"]');
#                 if (heading) {
#                     const hText = (heading.innerText || '').replace(/\\s+/g, ' ').trim();
#                     if (hText && hText.length <= 50) return hText;
#                 }

#                 // 4. First short direct text child (likely a section title)
#                 for (const child of node.children) {
#                     const childTag = child.tagName.toLowerCase();
#                     if (!['p', 'span', 'div', 'label'].includes(childTag)) continue;
#                     const childClone = child.cloneNode(true);
#                     childClone.querySelectorAll('svg, button, input').forEach(e => e.remove());
#                     const t = (childClone.innerText || '').replace(/\\s+/g, ' ').trim();
#                     if (t && t.length > 0 && t.length <= 40 && !t.includes('\\n'))
#                         return t;
#                 }
#             }
#             node = node.parentElement;
#         }
#         return null;
#     };


#     // ── 8. Build and return result array ──────────────────────────────────────

#     const result = [];

#     for (const el of visible) {
#         if (result.length >= maxElements) break;

#         const label = getLabel(el);
#         if (!label) continue;           // exclude elements with no label

#         const tag = el.tagName.toLowerCase();
#         const r   = el.getBoundingClientRect();

#         // For <tr> elements, the full innerText concatenates all cells.
#         // Use the first non-empty <td> or <th> text as the label instead —
#         // that's the primary identifier (e.g. an agent name, a voice name).
#         if (tag === 'tr') {
#             const firstCell = el.querySelector('td, th');
#             if (firstCell) {
#                 const cellClone = firstCell.cloneNode(true);
#                 cellClone.querySelectorAll('svg').forEach(s => s.remove());
#                 const cellText = (cellClone.innerText || '')
#                     .replace(/\\s+/g, ' ').trim();
#                 if (cellText) {
#                     result.push({
#                         label:          cellText.slice(0, labelMax),
#                         tag:            tag,
#                         role:           el.getAttribute('role')        || null,
#                         ariaLabel:      el.getAttribute('aria-label')  || null,
#                         href:           el.getAttribute('href')        || null,
#                         placeholder:    el.getAttribute('placeholder') || null,
#                         inTable:        !!el.closest('td, th'),
#                         isInput:        false,
#                         rectTop:        r.top,
#                         ownClasses:     getOwnClasses(el),
#                         siblingLabels:  getSiblingLabels(el),
#                         containerLabel: getContainerLabel(el),
#                         ancestors:      findAncestors(el),
#                         selector:       generateSelector(el),
#                     });
#                     continue;
#                 }
#             }
#         }

#         result.push({
#             label:          label,
#             tag:            tag,
#             role:           el.getAttribute('role')        || null,
#             ariaLabel:      el.getAttribute('aria-label')  || null,
#             href:           el.getAttribute('href')        || null,
#             placeholder:    el.getAttribute('placeholder') || null,
#             inTable:        !!el.closest('td, th'),
#             isInput:        ['input', 'select', 'textarea'].includes(tag),
#             rectTop:        r.top,
#             ownClasses:     getOwnClasses(el),
#             siblingLabels:  getSiblingLabels(el),
#             containerLabel: getContainerLabel(el),
#             ancestors:      findAncestors(el),
#             selector:       generateSelector(el),
#         });
#     }

#     return result;
# }
# """

_EXTRACTION_JS = """
(args) => {
    const { rootSelector, maxElements, labelMax, ancestorClsMax } = args;

    // ── Escape helpers ────────────────────────────────────────────────────────
    // escapeAttr: for values inside attribute selectors [attr="value"]
    // CSS.escape is for identifiers NOT attribute string values
    const escapeAttr = v =>
        String(v)
            .replace(/\\\\/g, '\\\\\\\\')
            .replace(/"/g,    '\\\\"')
            .replace(/\\n/g,  '\\\\n')
            .replace(/\\r/g,  '\\\\r')
            .replace(/\\t/g,  '\\\\t');

    // escapeText: for values inside Playwright :has-text("value")
    const escapeText = v =>
        String(v)
            .replace(/\\\\/g, '\\\\\\\\')
            .replace(/"/g,    '\\\\"')
            .replace(/\\n/g,  ' ')
            .replace(/\\r/g,  ' ')
            .replace(/\\t/g,  ' ');

    // normalizeText: consistent text comparison
    const normalizeText = t => (t || '').replace(/\\s+/g, ' ').trim();


    // ── 1. Scope ──────────────────────────────────────────────────────────────
    // Defined first — generateSelector and scopedQueryAll depend on it

    const root = rootSelector
        ? document.querySelector(rootSelector)
        : document.body;
    if (!root) return [];


    // ── Scoped query helper ───────────────────────────────────────────────────
    // All uniqueness checks scoped to root — not document.
    // Modal-scoped calls must not see elements outside the modal.
    const scopedQueryAll = selector => {
        try { return root.querySelectorAll(selector); }
        catch(e) { return []; }
    };


    // ── Selector generator ────────────────────────────────────────────────────
    const generateSelector = (el) => {
        const tag = el.tagName.toLowerCase();

        // 1. aria-label — scoped uniqueness, proper attribute escaping
        const ariaLabel = el.getAttribute('aria-label');
        if (ariaLabel && ariaLabel.trim()) {
            const a = escapeAttr(ariaLabel);
            try {
                const matches = scopedQueryAll(`[aria-label="${a}"]`);
                if (matches.length === 1) {
                    return `[aria-label="${a}"]`;
                }
                // Not unique — scope to nearest ancestor with different aria-label
                // Walk up to root boundary only
                let ancestor = el.parentElement;
                while (ancestor && ancestor !== root) {
                    const anAria = ancestor.getAttribute('aria-label');
                    if (anAria && anAria !== ariaLabel) {
                        const aa = escapeAttr(anAria);
                        return `[aria-label="${aa}"] ${tag}[aria-label="${a}"]`;
                    }
                    ancestor = ancestor.parentElement;
                }
                return `${tag}[aria-label="${a}"]`;
            } catch(e) { /* fall through */ }
        }

        // 2. data-testid
        const testid = el.getAttribute('data-testid');
        if (testid && testid.trim()) {
            return `[data-testid="${escapeAttr(testid)}"]`;
        }

        // 3. href — keep query string, strip only fragment (#)
        // SPAs use query params for routing (/product?id=101 vs /product?id=102)
        // Stripping query string would make both identical → Playwright crash
        if (tag === 'a') {
            const href = el.getAttribute('href') || '';
            if (href && href !== '#' && !href.includes('javascript:')) {
                const canonical = href.split('#')[0];
                if (canonical) {
                    return `a[href^="${escapeAttr(canonical)}"]`;
                }
            }
        }

        // 4. role + text — strict equality validation
        // Using strict equality not startsWith/includes:
        // "edit" startsWith "edit" AND "edit and save" startsWith "edit" → wrong
        // strict equality correctly distinguishes them
        const role = el.getAttribute('role');
        if (role && role.trim()) {
            const clone = el.cloneNode(true);
            clone.querySelectorAll('svg').forEach(s => s.remove());
            const text = normalizeText(clone.textContent || '').slice(0, 40);
            if (text) {
                const roleMatches = [...scopedQueryAll(`[role="${escapeAttr(role)}"]`)];
                const exactMatches = roleMatches.filter(e =>
                    normalizeText(e.textContent || '') === text
                );
                if (exactMatches.length === 1) {
                    return `[role="${escapeAttr(role)}"]:has-text("${escapeText(text)}")`;
                }
            }
        }

        // 5. tag + text — validate uniqueness within scope
        const clone5 = el.cloneNode(true);
        clone5.querySelectorAll('svg').forEach(s => s.remove());
        const text5 = normalizeText(clone5.textContent || '').slice(0, 40);
        if (text5) {
            const tagMatches = [...scopedQueryAll(tag)];
            const exactMatches = tagMatches.filter(e =>
                normalizeText(e.textContent || '') === text5
            );
            if (exactMatches.length === 1) {
                return `${tag}:has-text("${escapeText(text5)}")`;
            }
            // ← Not unique by strict equality — scope to nearest stable ancestor
            // For div especially, bare div:has-text() is dangerous — Playwright
            // matches outermost ancestor div containing the text, not the specific one
            let ancestor = el.parentElement;
            while (ancestor && ancestor !== root) {
                const anAria = ancestor.getAttribute('aria-label');
                if (anAria) {
                    return `[aria-label="${escapeAttr(anAria)}"] ${tag}:has-text("${escapeText(text5)}")`;
                }
                const anTestid = ancestor.getAttribute('data-testid');
                if (anTestid) {
                    return `[data-testid="${escapeAttr(anTestid)}"] ${tag}:has-text("${escapeText(text5)}")`;
                }
                ancestor = ancestor.parentElement;
            }
            return `${tag}:has-text("${escapeText(text5)}")`;
        }

        // 6. Ancestor-scoped fallback — never positional selectors
        let node = el.parentElement;
        while (node && node !== root) {
            const nodeAria = node.getAttribute('aria-label');
            if (nodeAria) return `[aria-label="${escapeAttr(nodeAria)}"] ${tag}`;
            const nodeTestid = node.getAttribute('data-testid');
            if (nodeTestid) return `[data-testid="${escapeAttr(nodeTestid)}"] ${tag}`;
            node = node.parentElement;
        }

        return tag;
    };


    // ── 2. Candidate collection — three layers ────────────────────────────────

    const seen       = new WeakSet();
    const candidates = [];

    const add = el => {
        if (!el || seen.has(el)) return;
        seen.add(el);
        candidates.push(el);
    };

    // Layer 1: native interactive elements — always included
    root.querySelectorAll('button, a[href], input, select, textarea').forEach(add);

    // Layer 2: ARIA-enhanced elements — always included
    root.querySelectorAll([
        '[role="button"]',
        '[role="menuitem"]',
        '[role="tab"]',
        '[role="option"]',
        '[role="treeitem"]',
        '[aria-label]',
        '[aria-haspopup]',
    ].join(', ')).forEach(add);

    // Layer 3a: framework-rendered clickable divs/spans/p/li
    // Does NOT skip elements inside <tr> — interactive children in table
    // cells (buttons, toggles, links) must be collected.
    // <tr> rows are collected separately in Layer 3b as clickable units.
    // Cheap DOM property checks BEFORE getComputedStyle (performance).
    // Relaxed leaf-node rule: allow inline element children (span, strong etc.)
    root.querySelectorAll('div, span, p, li, h1, h2, h3, h4').forEach(el => {
        // Skip text nodes inside native interactive elements — already in Layer 1
        if (el.closest('button, a')) return;


        // Relaxed leaf-node rule — allow inline element children
        // Only skip if element has block-level non-svg children
        const children = [...el.children];
        const hasBlockChildren = children.some(c => {
            const t = c.tagName.toLowerCase();
            if (t === 'svg') return false;
            if (['span', 'strong', 'em', 'b', 'i', 'small', 'abbr'].includes(t)) return false;
            return true;
        });
        if (hasBlockChildren) return;

        // Now Cheap checks — before getComputedStyle
        const hasOnclick  = typeof el.onclick === 'function'
                         || el.getAttribute('onclick') !== null;
        const hasTabindex = el.getAttribute('tabindex') !== null;

        if (hasOnclick || hasTabindex) {
            add(el);
            return;
        }

        // Only call getComputedStyle after cheap checks pass
        const s = window.getComputedStyle(el);
        if (s['pointer-events'] === 'none') return;
        if (s.cursor === 'pointer') add(el);
    });

    // Layer 3b: clickable table rows
    // Collects ALL rows including thead — dom_cleaner does not make
    // semantic judgments. LLM applies table sampling rule via prompt.
    // Cheap checks before getComputedStyle.
    root.querySelectorAll('tr').forEach(el => {
        const hasOnclick = typeof el.onclick === 'function'
                        || el.getAttribute('onclick') !== null;
        if (hasOnclick) { add(el); return; }

        const s = window.getComputedStyle(el);
        if (s['pointer-events'] !== 'none' && s.cursor === 'pointer') add(el);
    });


    // ── 3. Visibility filter — structural only ────────────────────────────────
    // Only filter elements that are physically non-interactive.
    // No semantic filtering — label content, element purpose are LLM's job.

    const visible = candidates.filter(el => {
        // aria-hidden — explicitly hidden from interaction
        if (el.getAttribute('aria-hidden') === 'true') return false;
        // Check ancestors for aria-hidden up to root boundary
        let node = el.parentElement;
        while (node && node !== root) {
            if (node.getAttribute('aria-hidden') === 'true') return false;
            node = node.parentElement;
        }

        // Disabled — structurally non-interactive
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;

        const r = el.getBoundingClientRect();

        // Zero size — not rendered
        if (r.width === 0 || r.height === 0) return false;
        if (el.getClientRects().length === 0) return false;

        const s = window.getComputedStyle(el);

        if (s.display    === 'none')         return false;
        if (s.visibility === 'hidden')       return false;
        if (parseFloat(s.opacity) === 0)     return false;
        if (s['pointer-events'] === 'none')  return false;

        // offsetParent is null for fixed/sticky even when visible — skip for those
        if (s.position !== 'fixed' && s.position !== 'sticky') {
            if (el.offsetParent === null) return false;
        }

        return true;
    });


    // ── 4. Sort top-to-bottom, left-to-right ─────────────────────────────────

    visible.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return (ra.top - rb.top) || (ra.left - rb.left);
    });


    // ── 5. Structural constants ───────────────────────────────────────────────

    const STRUCTURAL_TAGS = new Set([
        'nav', 'header', 'aside', 'table', 'tbody', 'tr', 'td', 'th',
        'dialog', 'section', 'form', 'footer', 'main',
    ]);

    const MEANINGFUL_ROLES = new Set([
        'navigation', 'dialog', 'alertdialog', 'grid', 'row',
        'toolbar', 'menu', 'menubar', 'listbox', 'tree', 'treegrid',
        'banner', 'complementary', 'contentinfo', 'region',
    ]);

    const CLASS_HINTS = [
        'sidebar', 'drawer', 'toolbar', 'modal', 'dialog',
        'flyout', 'popover', 'dropdown', 'overlay',
    ];


    // ── 6. Ancestor walk — stops at root boundary ─────────────────────────────
    // Stops at root not document.body — modal-scoped calls must not
    // leak page-level ancestors into modal element context.

    const findAncestors = el => {
        const results = [];
        let node = el.parentElement;
        while (node && node !== root) {
            const tag  = node.tagName.toLowerCase();
            const role = (node.getAttribute('role') || '').toLowerCase();
            const cls  = (node.className || '').toLowerCase();

            if (
                STRUCTURAL_TAGS.has(tag)             ||
                (role && MEANINGFUL_ROLES.has(role))  ||
                CLASS_HINTS.some(h => cls.includes(h))
            ) {
                results.push({
                    tag:       tag,
                    role:      node.getAttribute('role') || null,
                    cls:       (node.className || '').slice(0, ancestorClsMax),
                    ariaLabel: node.getAttribute('aria-label') || null,
                });
            }
            node = node.parentElement;
        }
        return results;
    };


    // ── 7. Label extraction ───────────────────────────────────────────────────
    // Pure extraction — no filtering of label content.
    // Icon ligatures, short words, anything — forward to LLM as-is.

    const getLabel = el => {
        // 1. aria-label — most reliable
        const ariaLabel = (el.getAttribute('aria-label') || '').trim();
        if (ariaLabel) return ariaLabel.slice(0, labelMax);

        // 2. title
        const title = (el.title || '').trim();
        if (title) return title.slice(0, labelMax);

        // 3. First short child text in subtree
        // textContent on cloned node reliable in Chromium
        const TEXT_TAGS = 'p, span, h1, h2, h3, h4, h5, h6';
        const labelEl = el.querySelector(TEXT_TAGS);
        if (labelEl) {
            const clone = labelEl.cloneNode(true);
            clone.querySelectorAll('svg').forEach(s => s.remove());
            const t = normalizeText(clone.textContent || '');
            if (t.length > 0 && t.length <= 40) return t.slice(0, labelMax);
        }

        // 4. Full text content — SVG stripped
        const clone = el.cloneNode(true);
        clone.querySelectorAll('svg').forEach(svg => svg.remove());
        const text = normalizeText(clone.textContent || '');
        if (text) return text.slice(0, labelMax);

        // 5. placeholder
        const ph = (el.getAttribute('placeholder') || '').trim();
        if (ph) return ph.slice(0, labelMax);

        // 6. value — inputs only, avoid leaking dynamic user-typed content
        if (['input', 'select', 'textarea'].includes(el.tagName.toLowerCase())) {
            const val = (el.value || '').trim();
            if (val) return val.slice(0, labelMax);
        }

        return null;
    };


    // ── 8. Own classes ────────────────────────────────────────────────────────

    const getOwnClasses = el =>
        [...(el.classList || [])].filter(c => c.length > 0).slice(0, 5);


    // ── 9. Sibling labels — deduplicated, normalized ──────────────────────────

    const getSiblingLabels = (el) => {
        const parent = el.parentElement;
        if (!parent || parent === root) return [];
        const labels  = [];
        const seenLbls = new Set();
        for (const child of parent.children) {
            if (child === el) continue;
            const lbl = getLabel(child);
            if (!lbl) continue;
            if (lbl.includes('\\n') || lbl.length > 30) continue;
            const normalized = lbl.trim().toLowerCase();
            if (seenLbls.has(normalized)) continue;
            seenLbls.add(normalized);
            labels.push(lbl);
            if (labels.length >= 5) break;
        }
        return labels;
    };


    // ── 10. Container label — stops at root boundary ──────────────────────────

    const getContainerLabel = (el) => {
        let node = el.parentElement;
        while (node && node !== root) {
            const tag  = node.tagName.toLowerCase();
            const role = (node.getAttribute('role') || '').toLowerCase();
            const cls  = (node.className || '').toLowerCase();

            const isStructural = (
                STRUCTURAL_TAGS.has(tag)              ||
                (role && MEANINGFUL_ROLES.has(role))   ||
                CLASS_HINTS.some(h => cls.includes(h))
            );

            if (isStructural) {
                // 1. aria-label
                const ariaLbl = (node.getAttribute('aria-label') || '').trim();
                if (ariaLbl && ariaLbl.length <= 50) return ariaLbl;

                // 2. aria-labelledby — supports multiple space-separated IDs
                const labelledBy = node.getAttribute('aria-labelledby') || '';
                if (labelledBy) {
                    const ids = labelledBy.split(/\\s+/).filter(Boolean);
                    const refText = ids
                        .map(id => document.getElementById(id))
                        .filter(Boolean)
                        .map(ref => normalizeText(ref.textContent || ''))
                        .filter(t => t.length > 0)
                        .join(' ');
                    if (refText && refText.length <= 50) return refText;
                }

                // 3. First heading child
                const heading = node.querySelector(
                    'h1, h2, h3, h4, h5, h6, [role="heading"]'
                );
                if (heading) {
                    const hText = normalizeText(heading.textContent || '');
                    if (hText && hText.length <= 50) return hText;
                }

                // 4. First short meaningful text child (min length 3)
                for (const child of node.children) {
                    const childTag = child.tagName.toLowerCase();
                    if (!['p', 'span', 'div', 'label'].includes(childTag)) continue;
                    const childClone = child.cloneNode(true);
                    childClone.querySelectorAll('svg, button, input').forEach(e => e.remove());
                    const t = normalizeText(childClone.textContent || '');
                    if (t && t.length > 2 && t.length <= 40 && !t.includes('\\n')) {
                        return t;
                    }
                }
            }
            node = node.parentElement;
        }
        return null;
    };


    // ── 11. Build and return result array ─────────────────────────────────────

    const result = [];

    for (const el of visible) {
        if (result.length >= maxElements) break;

        const label = getLabel(el);
        if (!label) continue;  // No usable metadata — skip, not a semantic judgment

        const tag = el.tagName.toLowerCase();
        const r   = el.getBoundingClientRect();

        // For <tr> — scan cells for first non-empty text
        // No deduplication, no thead skip — LLM decides via table sampling rule
        if (tag === 'tr') {
            let rowLabel = null;
            const cells = el.querySelectorAll('td, th');
            for (const cell of cells) {
                const cellClone = cell.cloneNode(true);
                cellClone.querySelectorAll('svg').forEach(s => s.remove());
                const cellText = normalizeText(cellClone.textContent || '');
                if (cellText && cellText.length > 0) {
                    rowLabel = cellText.slice(0, labelMax);
                    break;
                }
            }
            if (rowLabel) {
                result.push({
                    label:          rowLabel,
                    tag:            tag,
                    role:           el.getAttribute('role')        || null,
                    ariaLabel:      el.getAttribute('aria-label')  || null,
                    href:           el.getAttribute('href')        || null,
                    placeholder:    el.getAttribute('placeholder') || null,
                    inTable:        !!el.closest('table'),
                    isInput:        false,
                    rectTop:        r.top,
                    ownClasses:     getOwnClasses(el),
                    siblingLabels:  getSiblingLabels(el),
                    containerLabel: getContainerLabel(el),
                    ancestors:      findAncestors(el),
                    selector:       generateSelector(el),
                });
                continue;
            }
        }

        result.push({
            label:          label,
            tag:            tag,
            role:           el.getAttribute('role')        || null,
            ariaLabel:      el.getAttribute('aria-label')  || null,
            href:           el.getAttribute('href')        || null,
            placeholder:    el.getAttribute('placeholder') || null,
            inTable:        !!el.closest('td, th'),
            isInput:        ['input', 'select', 'textarea'].includes(tag),
            rectTop:        r.top,
            ownClasses:     getOwnClasses(el),
            siblingLabels:  getSiblingLabels(el),
            containerLabel: getContainerLabel(el),
            ancestors:      findAncestors(el),
            selector:       generateSelector(el),
        });
    }

    return result;
}
"""
