"""View models for human-readable CLI reports."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple


KeyValueList = Sequence[Tuple[str, str]]
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?%?$")


@dataclass(frozen=True)
class StatusCount:
    """One non-zero status category in a progress summary."""

    state: str  # completed / failed / running / pending / unknown / not_submitted
    count: int
    details: Optional[str] = None  # raw-state breakdown, e.g. "FAILED 4, TIMEOUT 2"

    @property
    def label(self) -> str:
        return self.state.replace("_", " ")


@dataclass(frozen=True)
class ProgressSummary:
    """Compact one-line status summary with a proportional progress bar."""

    total: int
    counts: Sequence[StatusCount]
    extras: Sequence[str] = field(default_factory=tuple)
    noun: str = "jobs"


@dataclass(frozen=True)
class TableSection:
    """A titled table section."""

    title: str
    headers: Sequence[str]
    rows: Sequence[Sequence[str]]
    status_columns: Sequence[int] = field(default_factory=tuple)
    empty_message: str = "  (no rows)"
    # Columns holding file paths (rendered as hyperlinks in rich mode).
    path_columns: Sequence[int] = field(default_factory=tuple)
    # Columns allowed to wrap/fold when the terminal is narrow (all others never wrap).
    wrap_columns: Sequence[int] = field(default_factory=tuple)
    # Columns whose cells start with an ASCII progress bar from styles.ascii_bar
    # (backends recolour it; rich draws solid blocks).
    bar_columns: Sequence[int] = field(default_factory=tuple)
    # Base directory for relative paths in path_columns.
    link_root: Optional[str] = None
    # Rich only: columns that may be hidden (first listed = first hidden) when
    # the table is wider than the terminal; cells are never wrapped instead.
    optional_columns: Sequence[int] = field(default_factory=tuple)
    # Rich only: hyperlink labels drop this directory prefix (e.g. the logs dir
    # shown in the header) to keep the column narrow; plain keeps full paths.
    path_label_prefix: Optional[str] = None

    def alignments(self) -> List[str]:
        """'right' for columns whose non-empty cells are all numbers (counts, IDs, rates)."""
        result = []
        for idx in range(len(self.headers)):
            values = [str(row[idx]).strip() for row in self.rows if idx < len(row) and str(row[idx]).strip()]
            numeric = bool(values) and all(_NUMBER_RE.match(value) for value in values)
            result.append("right" if numeric else "left")
        return result


@dataclass(frozen=True)
class CollectionShowReport:
    """View model for `collections show` / `status` output."""

    title: str
    metadata: KeyValueList
    summary: ProgressSummary
    jobs_table: Optional[TableSection]
    link_root: Optional[str] = None


@dataclass(frozen=True)
class CollectionListReport:
    """View model for `collections list` table output."""

    title: str
    table: TableSection
    hint: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class CollectionAnalyzeReport:
    """View model for `collections analyze` table output."""

    title: str
    metadata_lines: Sequence[str]
    overall: ProgressSummary
    info_messages: Sequence[str]
    parameter_tables: Sequence[TableSection]
    top_risky_table: Optional[TableSection]
    top_stable_table: Optional[TableSection]
    notes: Sequence[str]
