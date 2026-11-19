"""Status vocabulary and styles shared by the plain and rich backends."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from slurmkit.slurm import classify_state


# Display order of status categories (same vocabulary everywhere).
STATUS_ORDER: Tuple[str, ...] = (
    "completed",
    "failed",
    "running",
    "pending",
    "unknown",
    "not_submitted",
)

STATUS_LABELS: Dict[str, str] = {
    "completed": "completed",
    "failed": "failed",
    "running": "running",
    "pending": "pending",
    "unknown": "unknown",
    "not_submitted": "not submitted",
}

# category -> (rich style, ANSI escape, progress-bar character for plain mode)
_STYLES: Dict[str, Tuple[str, str, str]] = {
    "completed": ("green", "\033[32m", "#"),
    "failed": ("red", "\033[31m", "x"),
    "running": ("yellow", "\033[33m", ">"),
    "pending": ("blue", "\033[34m", "-"),
    "unknown": ("magenta", "\033[35m", "?"),
    "not_submitted": ("dim", "\033[2m", "."),
}

ANSI_RESET = "\033[0m"

_NOT_SUBMITTED_VALUES = {"", "N/A", "NONE", "NULL", "NOT SUBMITTED", "NOT_SUBMITTED"}


def status_category(value: object) -> Optional[str]:
    """Map a raw SLURM state or a category label to a status category.

    Handles raw states ('TIMEOUT', 'CANCELLED by 123'), category names
    ('completed', 'Not Submitted') and placeholders ('N/A', '').
    """
    text = str(value if value is not None else "").strip()
    if text.upper() in _NOT_SUBMITTED_VALUES:
        return "not_submitted"
    lowered = text.lower().replace(" ", "_")
    if lowered in _STYLES:
        return lowered
    return classify_state(text)


def rich_style(category: Optional[str]) -> str:
    return _STYLES[category][0] if category in _STYLES else ""


def ansi_style(category: Optional[str]) -> str:
    return _STYLES[category][1] if category in _STYLES else ""


def bar_char(category: Optional[str]) -> str:
    """Plain progress-bar character for a category (blank for None)."""
    if category is None:
        return " "
    return _STYLES[category][2] if category in _STYLES else "?"


def allocate_bar(counts: Sequence[Tuple[str, int]], width: int) -> List[Tuple[str, int]]:
    """Split ``width`` cells proportionally between (category, count) pairs.

    Uses largest remainders and gives every non-zero count at least one cell
    (when width allows), so small categories such as one failure stay visible.
    """
    items = [(category, int(count)) for category, count in counts if int(count) > 0]
    total = sum(count for _category, count in items)
    if total <= 0 or width <= 0:
        return []
    exact = [count * width / total for _category, count in items]
    cells = [int(value) for value in exact]
    remainder = width - sum(cells)
    order = sorted(range(len(items)), key=lambda idx: exact[idx] - cells[idx], reverse=True)
    for idx in order[:remainder]:
        cells[idx] += 1
    # Every non-zero category gets at least one cell, borrowed from the largest.
    for idx, value in enumerate(cells):
        if value == 0 and width >= len(items):
            largest = max(range(len(cells)), key=lambda j: cells[j])
            if cells[largest] > 1:
                cells[largest] -= 1
                cells[idx] = 1
    return [(items[idx][0], cells[idx]) for idx in range(len(items)) if cells[idx] > 0]


_CHAR_TO_CATEGORY = {spec[2]: category for category, spec in _STYLES.items()}


def ascii_bar(counts: Sequence[Tuple[str, int]], width: int) -> str:
    """ASCII progress bar such as ``[####xx>>..]`` (one character per category)."""
    cells = allocate_bar(counts, width)
    body = "".join(bar_char(category) * size for category, size in cells)
    return f"[{body:<{width}}]"


def split_ascii_bar(text: str) -> Optional[Tuple[List[Tuple[Optional[str], int]], str]]:
    """Parse a cell produced by ``ascii_bar`` (+ optional suffix) into runs.

    Returns ([(category, length), ...], suffix) or None if ``text`` is not a bar;
    blank padding has category None.
    """
    if not text.startswith("["):
        return None
    end = text.find("]")
    if end < 0:
        return None
    body = text[1:end]
    if any(char not in _CHAR_TO_CATEGORY and char != " " for char in body):
        return None
    runs: List[Tuple[Optional[str], int]] = []
    for char in body:
        category = _CHAR_TO_CATEGORY.get(char)
        if runs and runs[-1][0] == category:
            runs[-1] = (category, runs[-1][1] + 1)
        else:
            runs.append((category, 1))
    return runs, text[end + 1 :]


__all__ = [
    "ANSI_RESET",
    "ascii_bar",
    "split_ascii_bar",
    "STATUS_LABELS",
    "STATUS_ORDER",
    "allocate_bar",
    "ansi_style",
    "bar_char",
    "rich_style",
    "status_category",
]
