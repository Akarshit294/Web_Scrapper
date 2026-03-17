"""
crawler/content_extractor.py
=============================
Given a fully loaded, DOM-stable page, extract everything that describes
what the page is about — structured into a clean PageContent dataclass
consumed by llm_analyzer.

Pure reader. Never clicks, never scrolls for navigation, never modifies
page state. Reads the DOM once and returns structured data.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from playwright.async_api import Page

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

GENERIC_TITLES = {
    # Explicit generic titles
    "dashboard", "app", "home", "index", "untitled",
    # Common Vite / CRA / Webpack dev defaults that never change per-page
    "demo_frontend", "react app", "vite app", "webpack app",
    "my app", "frontend", "web app", "next.js app",
}

ACTION_SKIP_KEYWORDS = {
    "save", "delete", "remove", "export", "download", "submit",
    "cancel", "confirm", "upload", "copy", "share", "logout",
    "sign out", "log out", "close", "dismiss", "reset", "clear",
    "print", "send", "apply", "approve", "reject", "archive",
}

BREADCRUMB_SEPARATORS = {"/", ">", "→", "»", "|", "\\"}

# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class MetricCard:
    label: str
    value: str
    delta: str | None = None


@dataclass
class PageContent:
    url:                   str
    title:                 str
    headings:              list[str]        = field(default_factory=list)
    table_headers:         list[str]        = field(default_factory=list)
    metric_cards:          list[MetricCard] = field(default_factory=list)
    chart_labels:          list[str]        = field(default_factory=list)
    form_fields:           list[str]        = field(default_factory=list)
    action_labels:         list[str]        = field(default_factory=list)
    breadcrumb:            list[str]        = field(default_factory=list)
    empty_state:           str | None       = None
    extracted_at:          str              = ""
    interactive_elements:  list[str]        = field(default_factory=list)
    # All interactable element labels on the page — nav items, buttons, tabs,
    # accordion headers, expandables. Populated from dom_cleaner output.
    # Ensures elements that produce NOTHING when clicked are still documented.


# ── Visibility helper ─────────────────────────────────────────────────────────

async def _is_visible(locator) -> bool:
    try:
        return await locator.is_visible() and await locator.evaluate(
            "el => el.offsetParent !== null && "
            "getComputedStyle(el).visibility !== 'hidden' && "
            "getComputedStyle(el).display !== 'none'"
        )
    except Exception:
        return False


# ── Field extractors ──────────────────────────────────────────────────────────

async def _extract_title(page: Page) -> str:
    try:
        title = (await page.title()).strip()
        if not title or title.lower() in GENERIC_TITLES:
            h1s = await page.query_selector_all("h1")
            for h1 in h1s:
                try:
                    text = (await h1.inner_text()).strip()
                    if text:
                        return text
                except Exception:
                    continue
        return title
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] title extraction failed: %s", exc)
        return ""


async def _extract_headings(page: Page) -> list[str]:
    try:
        handles = await page.query_selector_all("h1, h2, h3, h4")
        seen:   set[str] = set()
        result: list[str] = []

        for handle in handles:
            try:
                # Exclude headings inside nav containers
                in_nav = await handle.evaluate("""
                    el => !!el.closest(
                        'nav, [role="navigation"], [class*="sidebar"]'
                    )
                """)
                if in_nav:
                    continue

                # Visibility check
                visible = await handle.evaluate(
                    "el => el.offsetParent !== null && "
                    "getComputedStyle(el).visibility !== 'hidden' && "
                    "getComputedStyle(el).display !== 'none'"
                )
                if not visible:
                    continue

                text = (await handle.inner_text()).strip()
                if text and text not in seen:
                    seen.add(text)
                    result.append(text)
            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] headings: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] headings extraction failed: %s", exc)
        return []


async def _extract_table_headers(page: Page) -> list[str]:
    try:
        seen:   set[str] = set()
        result: list[str] = []

        # Explicit <th> and [role="columnheader"]
        handles = await page.query_selector_all(
            'th, [role="columnheader"]'
        )
        for handle in handles:
            try:
                in_nav = await handle.evaluate("""
                    el => !!el.closest('nav, [role="navigation"], [class*="sidebar"]')
                """)
                if in_nav:
                    continue
                text = (await handle.inner_text()).strip()
                if text and text not in seen:
                    seen.add(text)
                    result.append(text)
            except Exception:
                continue

        # First <tr> of any <table> — treat as header if all cells bold/header-styled
        tables = await page.query_selector_all("table")
        for table in tables:
            try:
                in_nav = await table.evaluate("""
                    el => !!el.closest('nav, [role="navigation"], [class*="sidebar"]')
                """)
                if in_nav:
                    continue

                first_row = await table.query_selector("tr:first-child")
                if not first_row:
                    continue

                cells = await first_row.query_selector_all("td")
                if not cells:
                    continue

                # Check if all cells look like headers (bold or font-weight >= 600)
                all_header_like = True
                for cell in cells:
                    try:
                        fw = await cell.evaluate(
                            "el => parseInt(getComputedStyle(el).fontWeight) || 400"
                        )
                        if fw < 600:
                            all_header_like = False
                            break
                    except Exception:
                        all_header_like = False
                        break

                if all_header_like:
                    for cell in cells:
                        try:
                            text = (await cell.inner_text()).strip()
                            if text and text not in seen:
                                seen.add(text)
                                result.append(text)
                        except Exception:
                            continue
            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] table_headers: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] table_headers extraction failed: %s", exc)
        return []


async def _extract_metric_cards(page: Page) -> list[MetricCard]:
    try:
        seen_labels: set[str] = set()
        result: list[MetricCard] = []

        def _try_add(label: str, value: str, delta: str | None) -> None:
            label = label.strip()
            value = value.strip()
            if label and value and label not in seen_labels:
                seen_labels.add(label)
                result.append(MetricCard(label=label, value=value, delta=delta or None))

        # ── Pattern 1: Explicit card containers ───────────────────────────
        containers = await page.query_selector_all(
            "[class*='card'], [class*='metric'], [class*='stat'], "
            "[class*='kpi'], [class*='summary'], [class*='widget']"
        )

        for container in containers:
            try:
                # Get all direct text-bearing children
                items = await container.evaluate("""
                    el => {
                        const texts = [];
                        const walk = node => {
                            if (node.nodeType === Node.TEXT_NODE) {
                                const t = node.textContent.trim();
                                if (t) texts.push({ text: t, fontSize: 0 });
                            } else if (node.nodeType === Node.ELEMENT_NODE) {
                                const tag = node.tagName.toLowerCase();
                                if (['script','style','nav','header'].includes(tag)) return;
                                const fs = parseFloat(
                                    window.getComputedStyle(node).fontSize
                                ) || 0;
                                const t = node.innerText?.trim() || '';
                                if (t && !t.includes('\\n')) {
                                    texts.push({ text: t, fontSize: fs });
                                } else {
                                    for (const child of node.childNodes) walk(child);
                                }
                            }
                        };
                        for (const child of el.childNodes) walk(child);
                        return texts;
                    }
                """)

                if not items or len(items) < 2:
                    continue

                # Largest font = value, smallest = label
                value_item = max(items, key=lambda x: x["fontSize"])
                label_item = min(items, key=lambda x: x["fontSize"])

                if value_item["text"] == label_item["text"]:
                    continue

                # Delta: text containing %, ↑, ↓, or leading +/-
                delta = None
                for item in items:
                    t = item["text"]
                    if t not in (value_item["text"], label_item["text"]):
                        if any(ch in t for ch in ("%", "↑", "↓")) or \
                           (t and t[0] in ("+", "-") and any(c.isdigit() for c in t)):
                            delta = t
                            break

                _try_add(label_item["text"], value_item["text"], delta)

            except Exception:
                continue

        # ── Pattern 2: Number + label proximity ───────────────────────────
        value_nodes = await page.evaluate("""
            () => {
                const CURRENCY = /^[$£€¥]/;
                const BIG_NUM  = /^\\d{1,3}(,\\d{3})*(\\.\\d+)?([KMB])?$/;
                const PERCENT  = /^\\d+(\\.\\d+)?%$/;
                const SHORT_NUM = /^\\d{3,}$/;

                const results = [];
                const walker = document.createTreeWalker(
                    document.body, NodeFilter.SHOW_TEXT
                );
                while (walker.nextNode()) {
                    const t = walker.currentNode.textContent.trim();
                    if (!t) continue;
                    if (CURRENCY.test(t) || BIG_NUM.test(t) ||
                        PERCENT.test(t) || SHORT_NUM.test(t)) {
                        const el = walker.currentNode.parentElement;
                        if (!el) continue;
                        if (el.closest('nav, [role="navigation"], [class*="sidebar"], script, style'))
                            continue;
                        // Nearest label: previous sibling text or parent label
                        let labelText = '';
                        const prev = el.previousElementSibling;
                        if (prev) labelText = prev.innerText?.trim() || '';
                        if (!labelText) {
                            const next = el.nextElementSibling;
                            if (next) labelText = next.innerText?.trim() || '';
                        }
                        if (!labelText && el.parentElement) {
                            const siblings = [...el.parentElement.childNodes];
                            for (const sib of siblings) {
                                if (sib === el) break;
                                if (sib.nodeType === Node.TEXT_NODE) {
                                    labelText = sib.textContent.trim();
                                }
                            }
                        }
                        if (labelText && labelText !== t) {
                            results.push({ label: labelText, value: t });
                        }
                    }
                }
                return results;
            }
        """)

        for item in (value_nodes or []):
            _try_add(item["label"], item["value"], None)

        # ── Pattern 3: Definition lists ───────────────────────────────────
        dls = await page.query_selector_all("dl")
        for dl in dls:
            try:
                pairs = await dl.evaluate("""
                    el => {
                        const result = [];
                        const dts = [...el.querySelectorAll('dt')];
                        for (const dt of dts) {
                            const dd = dt.nextElementSibling;
                            if (dd && dd.tagName.toLowerCase() === 'dd') {
                                result.push({
                                    label: dt.innerText.trim(),
                                    value: dd.innerText.trim()
                                });
                            }
                        }
                        return result;
                    }
                """)
                for pair in (pairs or []):
                    _try_add(pair["label"], pair["value"], None)
            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] metric_cards: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] metric_cards extraction failed: %s", exc)
        return []


async def _extract_chart_labels(page: Page) -> list[str]:
    try:
        seen:   set[str] = set()
        result: list[str] = []

        raw = await page.evaluate("""
            () => {
                const labels = [];

                // Chart/graph/plot containers + legend + axis
                const containers = document.querySelectorAll(
                    "[class*='chart'], [class*='graph'], [class*='plot'], "
                    + "[class*='legend'], [class*='axis']"
                );

                for (const c of containers) {
                    // Legend items (text directly in legend)
                    const legendItems = c.querySelectorAll(
                        "[class*='legend-item'], [class*='legendItem'], [class*='legend'] span"
                    );
                    for (const li of legendItems) {
                        const t = li.innerText?.trim();
                        if (t) labels.push(t);
                    }

                    // Axis titles (usually a label element, not tick values)
                    const axisLabels = c.querySelectorAll(
                        "[class*='axis-label'], [class*='axisLabel'], "
                        + "[class*='x-label'], [class*='y-label']"
                    );
                    for (const al of axisLabels) {
                        const t = al.innerText?.trim();
                        if (t) labels.push(t);
                    }

                    // Chart title: heading directly above container
                    const prev = c.previousElementSibling;
                    if (prev) {
                        const tag = prev.tagName.toLowerCase();
                        if (['h1','h2','h3','h4','h5','p'].includes(tag)) {
                            const t = prev.innerText?.trim();
                            if (t) labels.push(t);
                        }
                    }

                    // Visible tooltips
                    const tooltips = c.querySelectorAll(
                        "[class*='tooltip'][style*='visible'], "
                        + "[class*='tooltip']:not([style*='hidden'])"
                    );
                    for (const tt of tooltips) {
                        const t = tt.innerText?.trim();
                        if (t) labels.push(t);
                    }
                }

                // SVG text elements inside chart containers
                const svgs = document.querySelectorAll(
                    "[class*='chart'] svg, [class*='graph'] svg, [class*='plot'] svg"
                );
                for (const svg of svgs) {
                    const texts = svg.querySelectorAll('text');
                    for (const t of texts) {
                        const content = t.textContent?.trim();
                        if (!content) continue;
                        // Skip pure numbers and short tick marks (axis scale)
                        if (/^-?\\d+(\\.\\d+)?[KMB%]?$/.test(content)) continue;
                        if (/^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)$/i.test(content)) continue;
                        labels.push(content);
                    }
                }

                return labels;
            }
        """)

        for label in (raw or []):
            text = label.strip()
            if text and text not in seen:
                seen.add(text)
                result.append(text)

        logger.debug("[CONTENT_EXTRACTOR] chart_labels: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] chart_labels extraction failed: %s", exc)
        return []


async def _extract_form_fields(page: Page) -> list[str]:
    try:
        seen:   set[str] = set()
        result: list[str] = []

        inputs = await page.query_selector_all(
            "input:not([type='hidden']):not([type='submit'])"
            ":not([type='reset']):not([type='button']), "
            "select, textarea"
        )

        for inp in inputs:
            try:
                # Visibility
                visible = await inp.evaluate(
                    "el => el.offsetParent !== null && "
                    "getComputedStyle(el).visibility !== 'hidden' && "
                    "getComputedStyle(el).display !== 'none'"
                )
                if not visible:
                    continue

                label_text = ""

                # 1. Associated <label> via id/for
                inp_id = await inp.get_attribute("id")
                if inp_id:
                    lbl = await page.query_selector(f'label[for="{inp_id}"]')
                    if lbl:
                        label_text = (await lbl.inner_text()).strip()

                # 2. aria-label
                if not label_text:
                    label_text = (await inp.get_attribute("aria-label") or "").strip()

                # 3. placeholder
                if not label_text:
                    label_text = (await inp.get_attribute("placeholder") or "").strip()

                # 4. nearest preceding text node
                if not label_text:
                    label_text = await inp.evaluate("""
                        el => {
                            let node = el.previousSibling;
                            while (node) {
                                if (node.nodeType === Node.TEXT_NODE) {
                                    const t = node.textContent.trim();
                                    if (t) return t;
                                }
                                node = node.previousSibling;
                            }
                            const prev = el.previousElementSibling;
                            return prev ? (prev.innerText?.trim() || '') : '';
                        }
                    """)

                label_text = (label_text or "").strip()
                if label_text and label_text not in seen:
                    seen.add(label_text)
                    result.append(label_text)

            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] form_fields: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] form_fields extraction failed: %s", exc)
        return []


async def _extract_action_labels(page: Page) -> list[str]:
    try:
        seen:   set[str] = set()
        result: list[str] = []

        handles = await page.query_selector_all(
            'button, [role="button"], input[type="submit"]'
        )

        for handle in handles:
            try:
                visible = await handle.evaluate(
                    "el => el.offsetParent !== null && "
                    "getComputedStyle(el).visibility !== 'hidden' && "
                    "getComputedStyle(el).display !== 'none'"
                )
                if not visible:
                    continue

                # text or value attribute
                text = (await handle.inner_text()).strip()
                if not text:
                    text = (await handle.get_attribute("value") or "").strip()
                if not text:
                    text = (await handle.get_attribute("aria-label") or "").strip()

                if not text:
                    continue

                # NOTE: action_labels are KEPT (unlike nav_extractor)
                # because knowing what actions a page supports is valuable
                # for the LLM summary. The spec explicitly states this.
                if text not in seen:
                    seen.add(text)
                    result.append(text)

            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] action_labels: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] action_labels extraction failed: %s", exc)
        return []


async def _extract_breadcrumb(page: Page) -> list[str]:
    try:
        result: list[str] = []

        candidates = await page.query_selector_all(
            "[role='navigation'][aria-label*='breadcrumb' i], "
            "[class*='breadcrumb'], "
            "nav ol, nav ul"
        )

        for container in candidates:
            try:
                items = await container.query_selector_all("li, a, span")
                trail: list[str] = []
                for item in items:
                    text = (await item.inner_text()).strip()
                    # Strip common separator characters
                    cleaned = text.strip("/→»>|\\").strip()
                    if cleaned and cleaned not in BREADCRUMB_SEPARATORS:
                        trail.append(cleaned)

                # A breadcrumb should have at least 2 parts
                if len(trail) >= 2:
                    result = trail
                    break
            except Exception:
                continue

        logger.debug("[CONTENT_EXTRACTOR] breadcrumb: %d items found", len(result))
        return result
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] breadcrumb extraction failed: %s", exc)
        return []


async def _detect_empty_state(
    page: Page,
    headings: list[str],
    metric_cards: list[MetricCard],
    table_headers: list[str],
    chart_labels: list[str],
) -> str | None:
    try:
        # Explicit empty state elements
        empty_els = await page.query_selector_all(
            "[class*='empty'], [class*='no-data'], [class*='zero-state'], "
            "[class*='empty-state'], [class*='noData']"
        )
        for el in empty_els:
            try:
                visible = await el.evaluate(
                    "el => el.offsetParent !== null && "
                    "getComputedStyle(el).visibility !== 'hidden'"
                )
                if not visible:
                    continue
                text = (await el.inner_text()).strip()
                if text:
                    logger.info("[CONTENT_EXTRACTOR] Empty state detected: %s", text[:80])
                    return text
            except Exception:
                continue

        # Text pattern scan
        body_text = await page.evaluate(
            "() => document.body?.innerText?.toLowerCase() || ''"
        )
        EMPTY_PATTERNS = [
            "no results", "nothing here", "get started",
            "no data available", "0 items", "no items found",
            "nothing to show", "no records",
        ]
        for pattern in EMPTY_PATTERNS:
            if pattern in body_text:
                logger.info("[CONTENT_EXTRACTOR] Empty state detected via text pattern: %s", pattern)
                return pattern

        # Structural signal: headings exist but no data content
        if headings and not metric_cards and not table_headers and not chart_labels:
            logger.info("[CONTENT_EXTRACTOR] Empty state inferred from structure (headings only)")
            return "Page appears empty — no data content detected"

        return None
    except Exception as exc:
        logger.warning("[CONTENT_EXTRACTOR] empty_state detection failed: %s", exc)
        return None


# ── Public API ────────────────────────────────────────────────────────────────

async def extract(page: Page, interactive_elements: list[str] | None = None) -> PageContent:
    """
    Extract all descriptive content from the current page.

    Parameters
    ----------
    page                 : Fully loaded, DOM-stable Playwright Page.
    interactive_elements : All interactable element labels from dom_cleaner.
                           Stored as-is — ensures nav items, tabs, accordion
                           headers etc. are documented even if clicking them
                           produces no navigation or DOM change.

    Returns
    -------
    PageContent dataclass — always returned, even if partially empty.
    Never raises.
    """
    current_url = page.url
    logger.info("[CONTENT_EXTRACTOR] Starting extraction on %s", current_url)

    title         = await _extract_title(page)
    headings      = await _extract_headings(page)
    table_headers = await _extract_table_headers(page)
    metric_cards  = await _extract_metric_cards(page)
    chart_labels  = await _extract_chart_labels(page)
    form_fields   = await _extract_form_fields(page)
    action_labels = await _extract_action_labels(page)
    breadcrumb    = await _extract_breadcrumb(page)
    empty_state   = await _detect_empty_state(
        page, headings, metric_cards, table_headers, chart_labels
    )

    extracted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    content = PageContent(
        url                  = current_url,
        title                = title,
        headings             = headings,
        table_headers        = table_headers,
        metric_cards         = metric_cards,
        chart_labels         = chart_labels,
        form_fields          = form_fields,
        action_labels        = action_labels,
        breadcrumb           = breadcrumb,
        empty_state          = empty_state,
        extracted_at         = extracted_at,
        interactive_elements = list(dict.fromkeys(interactive_elements or [])),
    )

    logger.info(
        "[CONTENT_EXTRACTOR] Extraction complete — "
        "headings=%d, tables=%d, metrics=%d, charts=%d, "
        "forms=%d, actions=%d, breadcrumb=%d, interactive=%d, empty=%s",
        len(headings), len(table_headers), len(metric_cards), len(chart_labels),
        len(form_fields), len(action_labels), len(breadcrumb),
        len(content.interactive_elements),
        "yes" if empty_state else "no",
    )

    return content


async def extract_after_trigger(page: Page) -> PageContent:
    """
    Lightweight re-extraction after a tab/accordion click.

    Runs all DOM scrapers but skips title extraction (title doesn't change
    on tab switches) and skips the extracted_at timestamp (caller fills it
    when merging). Zero LLM calls — pure DOM reading.

    Used by crawl_engine to capture content revealed by content_triggers.
    """
    headings      = await _extract_headings(page)
    table_headers = await _extract_table_headers(page)
    metric_cards  = await _extract_metric_cards(page)
    chart_labels  = await _extract_chart_labels(page)
    form_fields   = await _extract_form_fields(page)
    action_labels = await _extract_action_labels(page)

    return PageContent(
        url           = page.url,
        title         = "",           # caller keeps original title
        headings      = headings,
        table_headers = table_headers,
        metric_cards  = metric_cards,
        chart_labels  = chart_labels,
        form_fields   = form_fields,
        action_labels = action_labels,
        breadcrumb    = [],           # breadcrumb doesn't change per tab
        empty_state   = None,
        extracted_at  = "",
    )


def merge(base: PageContent, new: PageContent) -> PageContent:
    """
    Merge new PageContent into base, adding any values not already present.

    Strategy: set-union on all list fields, deduplicating by value.
    For metric_cards: deduplicate by label.
    Title, url, breadcrumb, empty_state, extracted_at come from base.

    Zero LLM calls. Pure Python. Called once per content_trigger.
    """
    def _merge_list(a: list, b: list) -> list:
        seen = set()
        result = []
        for item in a + b:
            key = item if isinstance(item, str) else str(item)
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result

    def _merge_metrics(
        a: list[MetricCard], b: list[MetricCard]
    ) -> list[MetricCard]:
        seen_labels: set[str] = {m.label for m in a}
        result = list(a)
        for m in b:
            if m.label not in seen_labels:
                seen_labels.add(m.label)
                result.append(m)
        return result

    merged = PageContent(
        url                  = base.url,
        title                = base.title,
        headings             = _merge_list(base.headings,      new.headings),
        table_headers        = _merge_list(base.table_headers, new.table_headers),
        metric_cards         = _merge_metrics(base.metric_cards, new.metric_cards),
        chart_labels         = _merge_list(base.chart_labels,  new.chart_labels),
        form_fields          = _merge_list(base.form_fields,   new.form_fields),
        action_labels        = _merge_list(base.action_labels, new.action_labels),
        breadcrumb           = base.breadcrumb,
        empty_state          = base.empty_state,
        extracted_at         = base.extracted_at,
        interactive_elements = _merge_list(
            base.interactive_elements, new.interactive_elements
        ),
    )

    added = (
        len(merged.headings)      - len(base.headings)
        + len(merged.table_headers) - len(base.table_headers)
        + len(merged.metric_cards)  - len(base.metric_cards)
        + len(merged.form_fields)   - len(base.form_fields)
        + len(merged.action_labels) - len(base.action_labels)
    )
    if added:
        logger.debug(
            "[CONTENT_EXTRACTOR] Merge added %d new content items", added
        )

    return merged