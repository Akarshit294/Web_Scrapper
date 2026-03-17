"""
crawler/llm_analyzer.py
========================
Given a PageContent object from content_extractor, produce a single sentence
(max 20 words) describing what the page is and what it contains.

This one-liner is stored in MongoDB and used by the Demo Agent router as a
lightweight, always-available site map — one line per route.

Never raises. Always returns a string.
"""

import os
import asyncio
import logging

from openai import AsyncOpenAI

from crawler.content_extractor import PageContent

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

MODEL                    = "gpt-4.1-mini"
MAX_WORDS_HARD_LIMIT     = 30     # truncate if LLM exceeds this
RETRY_DELAY_SECONDS      = 5.0    # wait before single retry on 429
INTER_CALL_DELAY_SECONDS = float(os.getenv("LLM_ANALYZER_DELAY", "0.2"))

# Pricing per token (USD) — gpt-4.1-mini
_PRICE_INPUT         = 0.80 / 1_000_000
_PRICE_CACHED_INPUT  = 0.20 / 1_000_000
_PRICE_OUTPUT        = 3.20 / 1_000_000

# Session-level running totals (reset each process run)
_session_input_tokens        = 0
_session_cached_input_tokens = 0
_session_output_tokens       = 0
_session_total_cost          = 0.0
_session_call_count          = 0

SYSTEM_PROMPT = """You are a concise technical writer documenting a web application.
Your job is to write exactly ONE sentence (maximum 20 words) that describes
what a page does and what key information or actions it contains.
Be specific and factual. Use present tense. No filler words."""

# Module-level client (reused across calls — one per process)
_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI()   # reads OPENAI_API_KEY from env automatically
    return _client


# ── Prompt builder ────────────────────────────────────────────────────────────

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


# ── Helpers ───────────────────────────────────────────────────────────────────

def _truncate_to_sentence(text: str) -> str:
    """
    Truncate text to at most MAX_WORDS_HARD_LIMIT words,
    ending at the last full stop within that boundary if possible.
    """
    words = text.split()
    if len(words) <= MAX_WORDS_HARD_LIMIT:
        return text

    truncated = " ".join(words[:MAX_WORDS_HARD_LIMIT])

    # Try to end at last sentence boundary
    last_stop = truncated.rfind(".")
    if last_stop > 0:
        return truncated[:last_stop + 1]

    return truncated + "."


def _heuristic_fallback(content: PageContent) -> str:
    """
    Build a best-effort one-liner from PageContent without any LLM call.
    Priority: title → headings → breadcrumb → generic fallback.
    """
    parts = []

    base = content.title or (content.headings[0] if content.headings else None)
    if base:
        parts.append(base)

    if content.metric_cards:
        parts.append(f"shows {len(content.metric_cards)} metrics")

    if content.table_headers:
        parts.append(
            f"includes a table with {', '.join(content.table_headers[:3])}"
        )

    if content.action_labels:
        parts.append(f"actions: {', '.join(content.action_labels[:3])}")

    if content.form_fields:
        parts.append(f"form with {', '.join(content.form_fields[:3])}")

    if not parts:
        route = content.url.rstrip("/").split("/")[-1]
        route = route.replace("-", " ").replace("_", " ")
        result = f"Page at {route}." if route else "Application page."
        logger.info("[LLM_ANALYZER] Fallback one-liner (generic): %s", result)
        return result

    result = " — ".join(parts) + "."
    words = result.split()
    if len(words) > 25:
        result = " ".join(words[:25]) + "."

    logger.info("[LLM_ANALYZER] Fallback one-liner generated: %s", result)
    return result


def _log_usage(url: str, usage, collector=None) -> float:
    """
    Log per-call token usage and running session totals.
    Returns the cost for this call in USD.
    """
    global _session_input_tokens, _session_cached_input_tokens
    global _session_output_tokens, _session_total_cost, _session_call_count

    input_tokens  = getattr(usage, "prompt_tokens", 0) or 0
    output_tokens = getattr(usage, "completion_tokens", 0) or 0

    cached_tokens = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details:
        cached_tokens = getattr(details, "cached_tokens", 0) or 0

    non_cached_input = input_tokens - cached_tokens

    call_cost = (
        non_cached_input * _PRICE_INPUT
        + cached_tokens  * _PRICE_CACHED_INPUT
        + output_tokens  * _PRICE_OUTPUT
    )

    _session_input_tokens        += input_tokens
    _session_cached_input_tokens += cached_tokens
    _session_output_tokens       += output_tokens
    _session_total_cost          += call_cost
    _session_call_count          += 1

    logger.info(
        "[LLM_ANALYZER] 📊 [call #%d] %s | "
        "in=%d (cached=%d) out=%d | "
        "call=$%.6f | session_total=$%.4f (%d calls, %d in, %d out tokens)",
        _session_call_count, url,
        input_tokens, cached_tokens, output_tokens,
        call_cost,
        _session_total_cost, _session_call_count,
        _session_input_tokens, _session_output_tokens,
    )

    # Feed into per-page collector if provided
    if collector is not None:
        collector.record(
            module        = "llm_analyzer",
            purpose       = "page_summary",
            input_tokens  = input_tokens,
            cached_tokens = cached_tokens,
            output_tokens = output_tokens,
            cost_usd      = call_cost,
        )

    return call_cost


async def _call_llm(prompt: str, url: str = "", collector=None) -> tuple[str, float]:
    """
    Single LLM call with one retry on 429.
    Returns (response_text, call_cost_usd).
    Raises on any non-retriable error so the caller can fall back.
    """
    client = _get_client()

    for attempt in (1, 2):
        try:
            response = await client.chat.completions.create(
                model    = MODEL,
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": prompt},
                ],
                max_tokens    = 80,
                temperature   = 0.2,
            )
            text = response.choices[0].message.content or ""
            cost = _log_usage(url, response.usage, collector=collector)
            return text, cost

        except Exception as exc:
            is_rate_limit = (
                "rate" in str(exc).lower()
                or "429"  in str(exc)
                or type(exc).__name__ == "RateLimitError"
            )

            if is_rate_limit and attempt == 1:
                logger.warning(
                    "[LLM_ANALYZER] Rate limit hit for %s — retrying in %ss",
                    prompt[:60], RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue

            raise


# ── Public API ────────────────────────────────────────────────────────────────

async def analyze(content: PageContent, collector=None) -> str:
    """
    Produce a one-liner description of the given page.

    Parameters
    ----------
    content   : PageContent from content_extractor.extract()
    collector : Optional TokenCollector. Records this call's token usage
                for per-page cost tracking in MongoDB.

    Returns
    -------
    A single sentence string, max 20 words.
    Never raises. Falls back to heuristic if LLM call fails.
    """
    logger.debug("[LLM_ANALYZER] LLM call starting for %s", content.url)

    prompt = _build_user_prompt(content)

    try:
        raw, _cost = await _call_llm(prompt, url=content.url, collector=collector)
        result = raw.strip()

        if not result:
            raise ValueError("Empty response from LLM")

        if len(result.split()) > MAX_WORDS_HARD_LIMIT:
            result = _truncate_to_sentence(result)

        logger.info("[LLM_ANALYZER] ✅ %s → %s", content.url, result)

        if INTER_CALL_DELAY_SECONDS > 0:
            await asyncio.sleep(INTER_CALL_DELAY_SECONDS)

        return result

    except Exception as exc:
        logger.warning(
            "[LLM_ANALYZER] ⚠️ LLM call failed for %s: %s — using fallback",
            content.url, exc,
        )
        return _heuristic_fallback(content)