"""
crawler/token_collector.py
==========================
Lightweight per-page token usage collector.

crawl_engine creates one TokenCollector per page visit and passes it as an
optional argument to llm_classifier.classify() and llm_analyzer.analyze().
Each module calls collector.record() when an LLM call completes.

At the end of processing a page, crawl_engine calls collector.to_dict() to
get a structured usage record that is appended (via $push) to the
token_usage array in MongoDB. The array is never overwritten — only appended
— so cost history accumulates across crawl runs.

No LLM imports. No Playwright imports. Pure Python dataclass + helpers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


# ── Per-call record ───────────────────────────────────────────────────────────

@dataclass
class CallRecord:
    """
    Token usage for a single LLM call.

    Fields
    ------
    module        : "llm_classifier" or "llm_analyzer"
    purpose       : human label, e.g. "base_page", "overlay:Create Agent",
                    "page_summary"
    input_tokens  : total prompt tokens (cached + non-cached)
    cached_tokens : subset of input_tokens served from OpenAI cache
    output_tokens : completion tokens generated
    cost_usd      : USD cost for this call
    timestamp     : ISO-8601 UTC string
    """
    module:         str
    purpose:        str
    input_tokens:   int
    cached_tokens:  int
    output_tokens:  int
    cost_usd:       float
    timestamp:      str = ""

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )

    def to_dict(self) -> dict:
        return {
            "module":         self.module,
            "purpose":        self.purpose,
            "input_tokens":   self.input_tokens,
            "cached_tokens":  self.cached_tokens,
            "output_tokens":  self.output_tokens,
            "cost_usd":       round(self.cost_usd, 8),
            "timestamp":      self.timestamp,
        }


# ── Collector ─────────────────────────────────────────────────────────────────

@dataclass
class TokenCollector:
    """
    Accumulates LLM call records for one page visit.

    Usage
    -----
    collector = TokenCollector()

    # inside llm_classifier:
    collector.record(
        module        = "llm_classifier",
        purpose       = "base_page",
        input_tokens  = 734,
        cached_tokens = 0,
        output_tokens = 412,
        cost_usd      = 0.0021,
    )

    # inside llm_analyzer:
    collector.record(
        module        = "llm_analyzer",
        purpose       = "page_summary",
        input_tokens  = 123,
        cached_tokens = 0,
        output_tokens = 22,
        cost_usd      = 0.00017,
    )

    # in crawl_engine, before writing to MongoDB:
    usage_record = collector.to_dict(crawl_date="2026-03-16T11:06:00Z")
    # → append to token_usage array via $push
    """
    _calls: list[CallRecord] = field(default_factory=list)

    def record(
        self,
        module:         str,
        purpose:        str,
        input_tokens:   int,
        cached_tokens:  int,
        output_tokens:  int,
        cost_usd:       float,
    ) -> None:
        """Add one call record. Called by llm_classifier and llm_analyzer."""
        self._calls.append(CallRecord(
            module        = module,
            purpose       = purpose,
            input_tokens  = input_tokens,
            cached_tokens = cached_tokens,
            output_tokens = output_tokens,
            cost_usd      = cost_usd,
        ))

    @property
    def total_input(self) -> int:
        return sum(c.input_tokens for c in self._calls)

    @property
    def total_cached(self) -> int:
        return sum(c.cached_tokens for c in self._calls)

    @property
    def total_output(self) -> int:
        return sum(c.output_tokens for c in self._calls)

    @property
    def total_cost(self) -> float:
        return sum(c.cost_usd for c in self._calls)

    @property
    def call_count(self) -> int:
        return len(self._calls)

    def to_dict(self, crawl_date: str = "") -> dict:
        """
        Produce the record that gets $pushed into MongoDB token_usage array.

        Parameters
        ----------
        crawl_date : ISO-8601 UTC timestamp marking when this crawl run
                     started. Passed in by crawl_engine so all pages in the
                     same run share the same crawl_date (easier to group by).
        """
        return {
            "crawl_date":    crawl_date or datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "total_input":   self.total_input,
            "total_cached":  self.total_cached,
            "total_output":  self.total_output,
            "total_cost_usd": round(self.total_cost, 8),
            "call_count":    self.call_count,
            "calls":         [c.to_dict() for c in self._calls],
        }