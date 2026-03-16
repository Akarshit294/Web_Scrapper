"""
logger.py
=========
Central logging setup. Import and call setup_logging() once in main.py.
All modules use: logger = logging.getLogger(__name__)
"""

import logging
import sys


def setup_logging(level: str = "INFO"):
    """
    Call once at startup in main.py.
    Level can be overridden via LOG_LEVEL env var.
    """
    import os
    level = os.getenv("LOG_LEVEL", level).upper()

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
        force=True,   # overrides any existing handlers (e.g. from playwright)
    )

    # Quiet down noisy third-party loggers
    logging.getLogger("playwright").setLevel(logging.WARNING)
    logging.getLogger("motor").setLevel(logging.WARNING)
    logging.getLogger("pymongo").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)


"""
Here's how every file uses it:
main.py — call once at startup:
pythonfrom logger import setup_logging
setup_logging()   # or setup_logging("DEBUG") for verbose output
Every other file — just this at the top:
pythonimport logging
logger = logging.getLogger(__name__)
```

That's it. `__name__` means each module gets its own named logger automatically — so log lines will look like:
```
10:42:31 | INFO     | crawler.nav_extractor | [NAV_EXTRACTOR] Starting extraction...
10:42:31 | WARNING  | crawler.crawl_engine  | [CRAWL_ENGINE] networkidle timeout...
10:42:31 | DEBUG    | crawler.url_normalizer| Segment replaced with {id}
To switch to debug mode without touching code:
bashLOG_LEVEL=DEBUG uv run python main.py xebit
No config.py needed — LOG_LEVEL env var in .env covers everything.
"""