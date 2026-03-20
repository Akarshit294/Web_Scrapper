"""
logger.py
=========
Central logging setup. Import and call setup_logging() once in main.py.
All modules use: logger = logging.getLogger(__name__)
"""

import logging
import os
import sys
from datetime import datetime


def setup_logging(level: str = "INFO"):
    """
    Call once at startup in main.py.
    Level can be overridden via LOG_LEVEL env var.
    Console shows INFO+, file captures DEBUG+.
    Logs saved to ./logs/crawl_YYYY-MM-DD_HH-MM-SS.log
    """
    level = os.getenv("LOG_LEVEL", level).upper()

    # ── Create logs directory next to main.py ─────────────────────────────────
    logs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    os.makedirs(logs_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    log_file  = os.path.join(logs_dir, f"crawl_{timestamp}.log")

    # ── Root logger ───────────────────────────────────────────────────────────
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)   # capture everything, handlers filter level

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    # ── Console handler — respects LOG_LEVEL (default INFO) ──────────────────
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(getattr(logging, level, logging.INFO))
    console.setFormatter(fmt)

    # ── File handler — always DEBUG so nothing is lost ────────────────────────
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    # ── Attach handlers (force=True clears any existing handlers first) ───────
    root.handlers.clear()
    root.addHandler(console)
    root.addHandler(file_handler)

    # ── Quiet noisy third-party libraries ─────────────────────────────────────
    for noisy in (
        "playwright",
        "motor",
        "pymongo",
        "asyncio",
        "anthropic",
        "httpcore",
        "httpx",
        "openai._base_client",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    logging.info("Log file: %s", log_file)


"""
Usage
─────

main.py — call once at startup:

    from logger import setup_logging
    setup_logging()          # INFO to console + DEBUG to file
    setup_logging("DEBUG")   # DEBUG to both

Every other file — just this at the top:

    import logging
    logger = logging.getLogger(__name__)

Log lines look like:
    10:42:31 | INFO     | crawler.nav_extractor | [NAV_EXTRACTOR] Starting extraction...
    10:42:31 | WARNING  | crawler.crawl_engine  | [CRAWL_ENGINE] networkidle timeout...
    10:42:31 | DEBUG    | crawler.dom_cleaner   | [DOM_CLEANER] Extracted 18 elements

To switch to debug mode without touching code:
    LOG_LEVEL=DEBUG uv run python main.py xebit --crawl
"""