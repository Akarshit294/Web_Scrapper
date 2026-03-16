"""
crawler/models.py
=================
Shared dataclasses used across multiple crawler modules.
No imports from other crawler modules — keeps the dependency graph clean.
"""

from dataclasses import dataclass, field


@dataclass
class ClickStep:
    label:         str
    selector:      str
    nav_path_hint: str
    source_url:    str


@dataclass
class QueueItem:
    url:              str | None
    canonical:        str | None
    nav_path:         list[str]
    click_path:       list[ClickStep]
    source_url:       str
    element_label:    str
    element_selector: str