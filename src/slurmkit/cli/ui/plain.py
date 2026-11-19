"""Plain-text backend with optional ANSI status coloring."""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

from tabulate import tabulate

from slurmkit.cli.ui.models import ProgressSummary, TableSection
from slurmkit.cli.ui.styles import (
    ANSI_RESET,
    ansi_style,
    ascii_bar,
    bar_char,
    split_ascii_bar,
    status_category,
)


SUMMARY_BAR_WIDTH = 20


class PlainBackend:
    """Plain text renderer; colour only when enabled (TTY without NO_COLOR)."""

    def __init__(self, enable_color: bool = False, width: int = 80):
        self.enable_color = enable_color
        self.width = width

    def _color(self, text: str, category: Optional[str]) -> str:
        style = ansi_style(category)
        if not self.enable_color or not style or not text:
            return text
        return f"{style}{text}{ANSI_RESET}"

    def heading(self, text: str) -> None:
        print(text)
        self.divider()

    def kv_block(self, rows: Sequence[Tuple[str, str]], link_root: Optional[str] = None) -> None:
        if not rows:
            return
        label_width = max(len(label) for label, _ in rows)
        for label, value in rows:
            print(f"{label:<{label_width}}  {value}")

    def section(self, title: str) -> None:
        print()
        print(title)

    def text(self, text: str = "") -> None:
        print(text)

    def divider(self) -> None:
        print("-" * self.width)

    def summary(self, summary: ProgressSummary) -> None:
        counts = [(item.state, item.count) for item in summary.counts]
        bar = self._color_bar(ascii_bar(counts, SUMMARY_BAR_WIDTH))
        parts = [f"{summary.total} {summary.noun}"]
        for item in summary.counts:
            part = self._color(f"{item.count} {item.label}", item.state)
            if item.details:
                part += f" ({item.details})"
            parts.append(part)
        parts.extend(summary.extras)
        print(f"{bar}  " + "   ".join(parts))

    def table(self, table: TableSection) -> None:
        if table.title:
            self.section(table.title)
            self.divider()
        if not table.rows:
            print(table.empty_message)
            return

        rendered_rows = []
        for row in table.rows:
            rendered = [str(value) for value in row]
            for idx in table.status_columns:
                if 0 <= idx < len(rendered):
                    rendered[idx] = self.style_status(rendered[idx])
            for idx in table.bar_columns:
                if 0 <= idx < len(rendered):
                    rendered[idx] = self._color_bar(rendered[idx])
            rendered_rows.append(rendered)
        print(
            tabulate(
                rendered_rows,
                headers=list(table.headers),
                tablefmt="simple",
                disable_numparse=True,  # keep values verbatim (e.g. "1e-3", "0.10")
                colalign=table.alignments(),
            )
        )

    def notes(self, lines: Sequence[str], title: str = "Notes:") -> None:
        if not lines:
            return
        self.section(title)
        for line in lines:
            print(f"  - {line}")

    def style_status(self, value: str) -> str:
        return self._color(value, status_category(value))

    def _color_bar(self, text: str) -> str:
        if not self.enable_color:
            return text
        parsed = split_ascii_bar(text)
        if parsed is None:
            return text
        runs, suffix = parsed
        body = "".join(self._color(bar_char(category) * size, category) for category, size in runs)
        return f"[{body}]{suffix}"
