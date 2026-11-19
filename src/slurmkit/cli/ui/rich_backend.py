"""Rich backend for enhanced CLI rendering."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence, Tuple

from rich import box
from rich.console import Console
from rich.measure import Measurement
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from slurmkit.cli.ui.models import ProgressSummary, TableSection
from slurmkit.cli.ui.styles import allocate_bar, rich_style, split_ascii_bar, status_category


SUMMARY_BAR_WIDTH = 30
_BAR_BLOCK = "█"  # full block
_BAR_EMPTY = "░"  # light shade


def _file_uri(value: str, link_root: Optional[str]) -> Optional[str]:
    target = str(value or "").strip()
    if not target:
        return None
    path = Path(target).expanduser()
    try:
        if not path.is_absolute():
            path = Path(link_root) / path if link_root else Path.cwd() / path
        return path.resolve().as_uri()
    except (ValueError, OSError):
        return None


class RichBackend:
    """Rich renderer for interactive terminals.

    Every report value is wrapped in ``Text`` so Rich never interprets square
    brackets in data (e.g. ``[0.1, 0.2]``) as markup.
    """

    _HEADER_PATH_LABELS = {"spec", "collection file", "scripts dir", "logs dir"}

    def __init__(self, console: Console | None = None):
        self.console = console or Console()

    def heading(self, text: str) -> None:
        self.console.print(Panel.fit(Text(text, style="bold"), border_style="cyan"))

    def kv_block(self, rows: Sequence[Tuple[str, str]], link_root: Optional[str] = None) -> None:
        if not rows:
            return
        table = Table.grid(padding=(0, 2))
        table.add_column(style="bold cyan", no_wrap=True)
        table.add_column()
        for label, value in rows:
            table.add_row(Text(label), self._render_kv_value(label, value, link_root))
        self.console.print(table)

    def section(self, title: str) -> None:
        self.console.print()
        self.console.print(Text(title, style="bold"))

    def text(self, text: str = "") -> None:
        self.console.print(Text(text))

    def divider(self) -> None:
        self.console.rule(style="grey42")

    def summary(self, summary: ProgressSummary) -> None:
        bar = self._bar([(item.state, item.count) for item in summary.counts], SUMMARY_BAR_WIDTH)
        line = Text()
        line.append_text(bar)
        line.append("  ")
        line.append(f"{summary.total} {summary.noun}", style="bold")
        for item in summary.counts:
            line.append("   ")
            line.append(f"{item.count} {item.label}", style=rich_style(item.state))
            if item.details:
                line.append(f" ({item.details})", style="dim")
        for extra in summary.extras:
            line.append("   ")
            line.append(extra, style="dim")
        self.console.print(line)

    def table(self, table: TableSection) -> None:
        if table.title:
            self.section(table.title)
        if not table.rows:
            self.console.print(Text(table.empty_message))
            return

        # Never wrap cells: drop optional columns (in the table's drop order)
        # until the table fits the terminal, and say what was hidden.
        columns = list(range(len(table.headers)))
        rich_table = self._build_table(table, columns)
        hidden: list[str] = []
        for idx in table.optional_columns:
            if self._natural_width(rich_table) <= self.console.width:
                break
            if idx in columns:
                columns.remove(idx)
                hidden.append(str(table.headers[idx]))
                rich_table = self._build_table(table, columns)
        self.console.print(rich_table)
        if hidden:
            self.console.print(
                Text(f"Hidden to fit: {', '.join(hidden)} (widen the terminal or use --ui plain)", style="dim")
            )

    def _natural_width(self, rich_table: Table) -> int:
        return Measurement.get(self.console, self.console.options.update(width=10_000), rich_table).maximum

    def _build_table(self, table: TableSection, columns: Sequence[int]) -> Table:
        rich_table = Table(
            show_lines=False,
            header_style="bold cyan",
            box=box.SIMPLE_HEAD,
            show_edge=False,
            pad_edge=False,
            collapse_padding=True,
        )
        alignments = table.alignments()
        for idx in columns:
            justify = "right" if alignments[idx] == "right" else "left"
            header = Text(str(table.headers[idx]))
            if idx in table.wrap_columns:
                # Last resort on very narrow terminals: fold paths, keep a readable minimum.
                rich_table.add_column(header, overflow="fold", justify=justify, min_width=16)
            else:
                rich_table.add_column(header, no_wrap=True, overflow="ellipsis", justify=justify)

        for row in table.rows:
            rendered = []
            for idx in columns:
                value = str(row[idx]) if idx < len(row) else ""
                if idx in table.path_columns:
                    rendered.append(self._render_path(value, table.link_root, table.path_label_prefix))
                elif idx in table.status_columns:
                    rendered.append(self.style_status(value))
                elif idx in table.bar_columns:
                    rendered.append(self._render_bar_cell(value))
                else:
                    rendered.append(Text(value))
            rich_table.add_row(*rendered)
        return rich_table

    def notes(self, lines: Sequence[str], title: str = "Notes:") -> None:
        if not lines:
            return
        self.section(title)
        for line in lines:
            text = Text("  - ", style="dim")
            text.append(line, style="")
            self.console.print(text)

    def style_status(self, value: str) -> Text:
        return Text(value, style=rich_style(status_category(value)))

    def _bar(self, counts: Sequence[Tuple[str, int]], width: int) -> Text:
        text = Text()
        used = 0
        for category, size in allocate_bar(counts, width):
            text.append(_BAR_BLOCK * size, style=rich_style(category) or None)
            used += size
        if used < width:
            text.append(_BAR_EMPTY * (width - used), style="dim")
        return text

    def _render_bar_cell(self, value: str) -> Text:
        parsed = split_ascii_bar(value)
        if parsed is None:
            return Text(value)
        runs, suffix = parsed
        text = Text()
        for category, size in runs:
            if category is None:
                text.append(_BAR_EMPTY * size, style="dim")
            else:
                text.append(_BAR_BLOCK * size, style=rich_style(category) or None)
        text.append(suffix)
        return text

    def _render_path(self, value: str, link_root: Optional[str], label_prefix: Optional[str] = None) -> Text:
        """Show the path (relative to the project, minus ``label_prefix``) linked to the file."""
        target = str(value or "").strip()
        label = target
        prefix = (label_prefix or "").rstrip("/")
        if prefix and target.startswith(prefix + "/"):
            label = target[len(prefix) + 1 :]
        text = Text(label)
        uri = _file_uri(target, link_root)
        if uri and label:
            text.stylize(f"link {uri}", 0, len(label))
        return text

    def _render_kv_value(self, label: str, value: str, link_root: Optional[str] = None) -> Text:
        if str(label).strip().lower() not in self._HEADER_PATH_LABELS:
            return Text(str(value))
        return self._render_path(value, link_root)
