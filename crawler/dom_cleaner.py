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

_EXTRACTION_JS = """
(args) => {
    const { rootSelector, maxElements, labelMax, ancestorClsMax } = args;

    // ── 1. Scope ─────────────────────────────────────────────────────────────

    const root = rootSelector
        ? (document.querySelector(rootSelector) || document.body)
        : document.body;


    // ── 2. Candidate collection — three layers ────────────────────────────────

    const seen       = new WeakSet();
    const candidates = [];

    const add = el => {
        if (!el || seen.has(el)) return;
        seen.add(el);
        candidates.push(el);
    };

    // Layer 1: native interactive elements — always included
    root.querySelectorAll('button, a[href], input, select, textarea')
        .forEach(add);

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
    // Leaf-node rule: skip any element that has non-SVG children.
    // This eliminates sidebar wrapper containers (long innerText = all children
    // concatenated) while keeping the actual leaf items inside them.
    // Also include leaf nodes whose PARENT has cursor:pointer — this catches
    // <p>Agents</p> inside a clickable <div> even if <p> itself has no pointer.
    //
    // IMPORTANT: skip any leaf that is a descendant of a <tr>.
    // When a <tr> is clickable, the row is the unit — collecting its <td>/<span>
    // children separately causes every cell to navigate independently, producing
    // duplicate navigations to the same route with different data IDs.
    root.querySelectorAll('div, span, p, li, h1, h2, h3, h4').forEach(el => {
        // Skip cells/leaves inside a table row — <tr> is already collected
        if (el.closest('tr')) return;

        // Leaf-node guard: skip containers with non-SVG child elements
        if (el.querySelector(':scope > *:not(svg)')) return;

        const s          = window.getComputedStyle(el);
        const parentEl   = el.parentElement;
        const parentCursor = parentEl
            ? window.getComputedStyle(parentEl).cursor
            : 'auto';

        if (
            typeof el.onclick === 'function'         ||
            el.getAttribute('onclick')   !== null    ||
            el.getAttribute('tabindex')  !== null    ||
            s.cursor      === 'pointer'              ||
            parentCursor  === 'pointer'   // leaf inside a clickable parent
        ) {
            add(el);
        }
    });

    // Layer 3b: clickable table rows (<tr> with cursor:pointer or onclick).
    // Leaf-node rule does NOT apply here — <tr> contains <td> children by
    // design and IS the clickable unit, not a layout container.
    root.querySelectorAll('tr').forEach(el => {
        const s = window.getComputedStyle(el);
        if (
            typeof el.onclick === 'function'      ||
            el.getAttribute('onclick') !== null   ||
            s.cursor === 'pointer'
        ) {
            add(el);
        }
    });


    // ── 3. Visibility filter ──────────────────────────────────────────────────
    // Exclude elements that are not actually rendered and visible.

    const visible = candidates.filter(el => {
        const r = el.getBoundingClientRect();
        const s = window.getComputedStyle(el);
        return (
            r.width  > 0               &&
            r.height > 0               &&
            s.display    !== 'none'    &&
            s.visibility !== 'hidden'  &&
            s.opacity    !== '0'       &&
            el.offsetParent !== null
        );
    });


    // ── 4. Sort by viewport position (top-to-bottom, left-to-right) ───────────
    // Ensures overlays/modals (which render at top of stack) come first.
    // When z-index stacking makes rect.top equal, left-to-right is tiebreaker.

    visible.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return (ra.top - rb.top) || (ra.left - rb.left);
    });


    // ── 5. Ancestor walk ──────────────────────────────────────────────────────
    // Collect ALL structural ancestors up to body — not just the first.
    // Returning the full list lets _ancestor_context apply ARIA-based priority:
    //   role=dialog beats <table> beats <nav>, regardless of which is nearer.
    // This correctly identifies a <tr> inside a <dialog> as modal context,
    // not table context — without any framework-specific logic.

    const STRUCTURAL_TAGS = new Set([
        'nav', 'header', 'aside', 'table', 'tbody', 'tr', 'td', 'th',
        'dialog', 'section', 'form', 'footer', 'main',
    ]);

    const MEANINGFUL_ROLES = new Set([
        'navigation', 'dialog', 'alertdialog', 'grid', 'row',
        'toolbar', 'menu', 'menubar', 'listbox', 'tree', 'treegrid',
        'banner', 'complementary', 'contentinfo', 'region',
    ]);

    // Class hints — only words that carry unambiguous semantic meaning.
    // Deliberately NOT including short/hash-like patterns (css-0 etc).
    // These are only used as last resort when ARIA and structural tags give nothing.
    const CLASS_HINTS = [
        'sidebar', 'drawer', 'toolbar', 'modal', 'dialog',
        'flyout', 'popover', 'dropdown', 'overlay',
    ];

    const findAncestors = el => {
        const results = [];
        let node = el.parentElement;
        while (node && node !== document.body) {
            const tag  = node.tagName.toLowerCase();
            const role = (node.getAttribute('role') || '').toLowerCase();
            const cls  = (node.className  || '').toLowerCase();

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
        return results;  // nearest first
    };


    // ── 6. Label extraction ───────────────────────────────────────────────────
    // Priority: aria-label → title → first direct text → full innerText → placeholder → value
    //
    // "First direct text" step: for buttons/divs that contain a heading <p> or
    // <span> alongside a description paragraph, we want just the heading, not
    // the full concatenated innerText. Example:
    //   <button><p>Website Demo Agent</p><p>Create an agent to...</p></button>
    // Full innerText = "Website Demo AgentCreate an agent to..." (noisy, truncated)
    // First direct child text = "Website Demo Agent" (clean, precise)

    const getLabel = el => {
        // 1. aria-label — always most reliable
        const ariaLabel = (el.getAttribute('aria-label') || '').trim();
        if (ariaLabel) return ariaLabel.slice(0, labelMax);

        // 2. title
        const title = (el.title || '').trim();
        if (title) return title.slice(0, labelMax);

        // 3. First direct child that carries a meaningful short label.
        //    Looks for the first <p>, <span>, or heading with text under 60 chars.
        //    This prevents "TitleDescription text that goes on and on..." being
        //    used as a label when the title alone is what we want.
        const firstLabelChild = [...el.children].find(child => {
            const tag = child.tagName.toLowerCase();
            if (!['p', 'span', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'].includes(tag))
                return false;
            const clone = child.cloneNode(true);
            clone.querySelectorAll('svg').forEach(s => s.remove());
            const t = (clone.innerText || '').replace(/\\s+/g, ' ').trim();
            // Only use as label if it's short enough to be a title, not a description
            return t.length > 0 && t.length <= 40;
        });
        if (firstLabelChild) {
            const clone = firstLabelChild.cloneNode(true);
            clone.querySelectorAll('svg').forEach(s => s.remove());
            const t = (clone.innerText || '').replace(/\\s+/g, ' ').trim();
            if (t) return t.slice(0, labelMax);
        }

        // 4. Full innerText — SVG children stripped
        const clone = el.cloneNode(true);
        clone.querySelectorAll('svg').forEach(svg => svg.remove());
        const text = (clone.innerText || '').replace(/\\s+/g, ' ').trim();
        if (text) return text.slice(0, labelMax);

        // 5. placeholder (inputs)
        const ph = (el.getAttribute('placeholder') || '').trim();
        if (ph) return ph.slice(0, labelMax);

        // 6. value (inputs with no placeholder)
        const val = (el.value || '').trim();
        if (val) return val.slice(0, labelMax);

        return null;
    };


    // ── 7. Own classes ────────────────────────────────────────────────────────
    // Returned so llm_classifier can generate class-scoped selectors like:
    //   [class*="css-979g66"]:has-text("Agents")
    // Up to 5 classes, non-empty only.

    const getOwnClasses = el =>
        [...(el.classList || [])].filter(c => c.length > 0).slice(0, 5);


    // ── 8. Sibling labels ─────────────────────────────────────────────────────
    // Labels of direct siblings in the same parent container (max 5).
    // Gives the LLM grouping context: seeing ["Train Agents", "Configuration",
    // "Demo History"] as siblings of "Agents" immediately signals a sidebar nav.
    // Omit long or multiline sibling text — those are data rows, not nav groups.

    const getSiblingLabels = (el) => {
        const parent = el.parentElement;
        if (!parent || parent === document.body) return [];
        const labels = [];
        for (const child of parent.children) {
            if (child === el) continue;
            const lbl = getLabel(child);
            if (lbl && !lbl.includes('\\n') && lbl.length <= 30) {
                labels.push(lbl);
            }
            if (labels.length >= 5) break;
        }
        return labels;
    };


    // ── 9. Container label ────────────────────────────────────────────────────
    // The human-readable heading of the nearest meaningful ancestor container.
    // Examples:
    //   A <tr> inside a "Select a voice" dialog → "Select a voice"
    //   A button inside a "Voice Settings" section → "Voice Settings"
    //
    // How we find it:
    //   1. aria-label on the container (most reliable)
    //   2. aria-labelledby → text of the referenced element
    //   3. First <h1-h6> or role=heading child of the container
    //   4. First short text child of the container (≤ 40 chars)
    //
    // This gives the LLM semantic purpose of the context — "Select a voice"
    // immediately signals that these rows are voice options, not nav links.

    const getContainerLabel = (el) => {
        let node = el.parentElement;
        while (node && node !== document.body) {
            const tag  = node.tagName.toLowerCase();
            const role = (node.getAttribute('role') || '').toLowerCase();
            const cls  = (node.className || '').toLowerCase();

            const isStructural = (
                STRUCTURAL_TAGS.has(tag)              ||
                (role && MEANINGFUL_ROLES.has(role))   ||
                CLASS_HINTS.some(h => cls.includes(h))
            );

            if (isStructural) {
                // 1. aria-label on the container itself
                const ariaLbl = (node.getAttribute('aria-label') || '').trim();
                if (ariaLbl && ariaLbl.length <= 50) return ariaLbl;

                // 2. aria-labelledby → text of the referenced element
                const labelledBy = node.getAttribute('aria-labelledby');
                if (labelledBy) {
                    const ref = document.getElementById(labelledBy);
                    if (ref) {
                        const refText = (ref.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (refText && refText.length <= 50) return refText;
                    }
                }

                // 3. First heading child
                const heading = node.querySelector('h1, h2, h3, h4, h5, h6, [role="heading"]');
                if (heading) {
                    const hText = (heading.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (hText && hText.length <= 50) return hText;
                }

                // 4. First short direct text child (likely a section title)
                for (const child of node.children) {
                    const childTag = child.tagName.toLowerCase();
                    if (!['p', 'span', 'div', 'label'].includes(childTag)) continue;
                    const childClone = child.cloneNode(true);
                    childClone.querySelectorAll('svg, button, input').forEach(e => e.remove());
                    const t = (childClone.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (t && t.length > 0 && t.length <= 40 && !t.includes('\\n'))
                        return t;
                }
            }
            node = node.parentElement;
        }
        return null;
    };


    // ── 8. Build and return result array ──────────────────────────────────────

    const result = [];

    for (const el of visible) {
        if (result.length >= maxElements) break;

        const label = getLabel(el);
        if (!label) continue;           // exclude elements with no label

        const tag = el.tagName.toLowerCase();
        const r   = el.getBoundingClientRect();

        // For <tr> elements, the full innerText concatenates all cells.
        // Use the first non-empty <td> or <th> text as the label instead —
        // that's the primary identifier (e.g. an agent name, a voice name).
        if (tag === 'tr') {
            const firstCell = el.querySelector('td, th');
            if (firstCell) {
                const cellClone = firstCell.cloneNode(true);
                cellClone.querySelectorAll('svg').forEach(s => s.remove());
                const cellText = (cellClone.innerText || '')
                    .replace(/\\s+/g, ' ').trim();
                if (cellText) {
                    result.push({
                        label:          cellText.slice(0, labelMax),
                        tag:            tag,
                        role:           el.getAttribute('role')        || null,
                        ariaLabel:      el.getAttribute('aria-label')  || null,
                        href:           el.getAttribute('href')        || null,
                        placeholder:    el.getAttribute('placeholder') || null,
                        inTable:        !!el.closest('td, th'),
                        isInput:        false,
                        rectTop:        r.top,
                        ownClasses:     getOwnClasses(el),
                        siblingLabels:  getSiblingLabels(el),
                        containerLabel: getContainerLabel(el),
                        ancestors:      findAncestors(el),
                    });
                    continue;
                }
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
        });
    }

    return result;
}
"""