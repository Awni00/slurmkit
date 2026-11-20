"""Plain terminal output: ANSI colour on terminals, aligned tables, durations and times."""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from datetime import datetime
from typing import Any, Sequence, TextIO

__all__ = ["Style", "duration", "parse_stamp", "relative", "table", "visible_len"]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Colour per run phase / cause.
_COLOURS = {
    "ok": "32",
    "completed": "32",
    "running": "36",
    "finishing": "36",
    "pending": "33",
    "submitting": "33",
    "new": "2",
    "unknown": "35",
    "error": "31",
    "setup": "31",
    "no_result": "31",
    "timeout": "31",
    "oom": "31",
    "node_fail": "31",
    "preempted": "33",
    "cancelled": "2;31",
    "warn": "33",
    "bad": "31",
    "dim": "2",
    "bold": "1",
}


class Style:
    """Colours text when writing to a terminal (respects ``NO_COLOR`` and ``--no-color``)."""

    def __init__(self, stream: TextIO | None = None, enabled: bool | None = None):
        stream = stream or sys.stdout
        if enabled is None:
            enabled = hasattr(stream, "isatty") and stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
        self.enabled = enabled

    def __call__(self, text: Any, key: str | None) -> str:
        text = str(text)
        code = _COLOURS.get(key or "")
        if not self.enabled or not code or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"


def visible_len(text: str) -> int:
    return len(_ANSI.sub("", text))


def table(rows: Sequence[Sequence[str]], headers: Sequence[str], style: Style, *, width: int | None = None) -> str:
    """Left-aligned columns. The widest column is cut (with an ellipsis) to fit the terminal."""
    width = width or shutil.get_terminal_size((120, 24)).columns
    cells = [list(map(str, headers))] + [list(map(str, r)) for r in rows]
    widths = [max(visible_len(row[i]) for row in cells) for i in range(len(headers))]
    total = sum(widths) + 2 * (len(widths) - 1)
    if total > width and widths:
        widest = max(range(len(widths)), key=lambda i: widths[i])
        widths[widest] = max(8, widths[widest] - (total - width))
    lines = []
    for n, row in enumerate(cells):
        out = []
        for i, cell in enumerate(row):
            if visible_len(cell) > widths[i]:
                plain = _ANSI.sub("", cell)
                cell = plain[: widths[i] - 1] + "…"
            pad = widths[i] - visible_len(cell)
            out.append(cell + " " * pad if i < len(row) - 1 else cell)
        line = "  ".join(out).rstrip()
        lines.append(style(line, "bold") if n == 0 else line)
    return "\n".join(lines)


def parse_stamp(text: str | None) -> float | None:
    """SLURM times (``2026-11-20T16:10:48``, local time) as epoch seconds."""
    if not text or text in ("Unknown", "None", "N/A"):
        return None
    try:
        return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except ValueError:
        return None


def duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h}h{m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d{h:02d}h"


def relative(t: float | None, now: float | None = None) -> str:
    if not t:
        return ""
    delta = (now or time.time()) - t
    return f"{duration(delta)} ago" if delta >= 0 else f"in {duration(-delta)}"
