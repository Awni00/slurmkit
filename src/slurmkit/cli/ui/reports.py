"""Report builders and renderers for collection-oriented commands.

Builders turn workflow data into view models (``models.py``); renderers draw
view models with a backend (plain or rich). All timestamps go through
``slurmkit.utils.time`` so naive values are read as local time.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from slurmkit.cli.ui.backend import UIBackend
from slurmkit.cli.ui.models import (
    CollectionAnalyzeReport,
    CollectionListReport,
    CollectionShowReport,
    ProgressSummary,
    StatusCount,
    TableSection,
)
from slurmkit.cli.ui.styles import STATUS_LABELS, STATUS_ORDER, ascii_bar
from slurmkit.slurm import classify_state
from slurmkit.utils.time import format_duration, humanize_delta, now as local_now, parse_ts, seconds_between


DEFAULT_COLLECTION_SHOW_COLUMNS: tuple[str, ...] = (
    "job_name",
    "job_id",
    "state",
    "runtime",
    "eta_completion",
    "attempt",
    "submission_group",
    "resubmissions",
    "output_path",
)

# Columns never hidden even when every cell is empty.
_ALWAYS_SHOWN_COLUMNS = {"job_name", "job_id", "state"}
# Cell values that mean "nothing to say" for a column (column hidden if all rows match).
_UNINFORMATIVE_VALUES: Dict[str, set] = {
    "resubmissions": {"", "0"},
    "attempt": {"", "primary"},
}
_PATH_COLUMNS = {"output_path", "script_path"}
# Rich hides these first (in order) when the jobs table is wider than the terminal.
_DROP_ORDER = (
    "history",
    "submission_group",
    "hostname",
    "primary_state",
    "primary_job_id",
    "attempt",
    "resubmissions",
    "script_path",
    "output_path",
    "runtime",
    "eta_completion",
)
_WRAP_COLUMNS = _PATH_COLUMNS | {"history"}

LIST_BAR_WIDTH = 10


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _format_pct(value: float) -> str:
    return f"{value * 100.0:.1f}"


def _has_submitted_job_id(job_id: Any) -> bool:
    if job_id is None:
        return False
    value = str(job_id).strip()
    return bool(value) and value.upper() not in {"N/A", "NONE", "NULL"}


def _to_non_negative_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _raw_state_token(value: Any) -> Optional[str]:
    """'CANCELLED by 123' -> 'CANCELLED'; None for empty/placeholder values."""
    if value is None:
        return None
    text = str(value).strip().upper()
    if not text or text in {"N/A", "NONE", "NULL"}:
        return None
    return text.split()[0].rstrip("+")


def _format_relative_minutes(total_seconds: int) -> str:
    remaining = max(int(total_seconds), 0)
    if remaining < 60:
        return "due now"
    total_minutes = remaining // 60
    days, rem_minutes = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem_minutes, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}m")
    return f"in {' '.join(parts) or '0m'}"


def _format_eta(value: Any, now: datetime, *, with_zone: bool = True) -> str:
    """'18:24 EST (in 3m)'; the date is added when the ETA is not today."""
    eta = parse_ts(value)
    if eta is None:
        return ""
    eta_local = eta.astimezone(now.tzinfo) if now.tzinfo else eta.astimezone()
    now_local = now.astimezone(eta_local.tzinfo)
    fmt = "%H:%M"
    if eta_local.date() != now_local.date():
        fmt = "%b %d %H:%M"
    if with_zone:
        fmt += " %Z"
    relative = _format_relative_minutes(int((eta_local - now_local).total_seconds()))
    return f"{eta_local.strftime(fmt).strip()} ({relative})"


def _format_eta_relative(value: Any, now: datetime) -> str:
    """Per-job ETA cell: 'in 27m' (the header shows the clock time for the collection)."""
    eta = parse_ts(value)
    if eta is None:
        return ""
    return _format_relative_minutes(int((eta - now).total_seconds()))


def _string_or_empty(value: Any) -> str:
    return "" if value is None else str(value)


def _string_or_dash(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).strip()
    return text if text and text.upper() not in {"N/A", "NONE", "NULL"} else "-"


def display_path(value: Any, project_root: Any = None) -> str:
    """Show ``value`` relative to the project root when it lives inside it."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    path = Path(text).expanduser()
    if not path.is_absolute() or project_root is None:
        return text
    root = Path(project_root).expanduser()
    for candidate_root, candidate in ((root, path), (_safe_resolve(root), _safe_resolve(path))):
        try:
            return str(candidate.relative_to(candidate_root))
        except ValueError:
            continue
    home = str(Path.home())
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _job_category(job: Dict[str, Any]) -> str:
    """Same vocabulary as the summary: not_submitted when no job ID, else classify the state."""
    if not _has_submitted_job_id(job.get("effective_job_id")):
        return "not_submitted"
    state = str(job.get("effective_state") or "").strip().lower()
    if state in STATUS_LABELS:
        return state
    return classify_state(job.get("effective_state_raw"))


# ---------------------------------------------------------------------------
# Progress summary (shared by show, status and analyze)
# ---------------------------------------------------------------------------


def build_progress_summary(
    counts: Dict[str, int],
    *,
    total: Optional[int] = None,
    raw_breakdowns: Optional[Dict[str, Dict[str, int]]] = None,
    extras: Sequence[str] = (),
) -> ProgressSummary:
    """Non-zero categories in display order, with raw-state details only when informative."""
    items = []
    for state in STATUS_ORDER:
        count = int(counts.get(state, 0) or 0)
        if count <= 0:
            continue
        details = None
        breakdown = (raw_breakdowns or {}).get(state) or {}
        informative = set(breakdown) != {state.upper()} and bool(breakdown)
        if informative:
            pairs = sorted(breakdown.items(), key=lambda item: (-item[1], item[0]))
            details = ", ".join(f"{raw} {raw_count}" for raw, raw_count in pairs)
        items.append(StatusCount(state=state, count=count, details=details))
    if total is None:
        total = sum(int(counts.get(state, 0) or 0) for state in STATUS_ORDER)
    return ProgressSummary(total=int(total), counts=items, extras=tuple(extras))


# ---------------------------------------------------------------------------
# collections show / status
# ---------------------------------------------------------------------------


def _format_runtime(job: Dict[str, Any], now: datetime) -> str:
    started = job.get("effective_started_at")
    completed = job.get("effective_completed_at")
    if parse_ts(started) is None:
        return ""
    if parse_ts(completed) is not None:
        return format_duration(seconds_between(started, completed))
    if classify_state(job.get("effective_state_raw")) != "running":
        return ""
    return format_duration(seconds_between(started, now))


def _state_cell(job: Dict[str, Any]) -> str:
    if not _has_submitted_job_id(job.get("effective_job_id")):
        return "not submitted"
    raw = job.get("effective_state_raw")
    text = "" if raw is None else str(raw).strip()
    return text or "UNKNOWN"


def _attempt_cell(job: Dict[str, Any]) -> str:
    label = _string_or_empty(job.get("effective_attempt_label", ""))
    return label.replace("resubmission ", "resub ")


_COLUMN_DEF = Tuple[str, Callable[[Dict[str, Any], datetime, Any], str], bool]


def _collection_show_column_registry() -> Dict[str, _COLUMN_DEF]:
    return {
        "job_name": ("Job Name", lambda job, _now, _root: _string_or_empty(job.get("job_name", "")), False),
        "job_id": ("Job ID", lambda job, _now, _root: _string_or_dash(job.get("effective_job_id")), False),
        "state": ("State", lambda job, _now, _root: _state_cell(job), True),
        "runtime": ("Runtime", lambda job, now, _root: _format_runtime(job, now), False),
        "eta_completion": ("ETA", lambda job, now, _root: _format_eta_relative(job.get("effective_eta_completion_at"), now), False),
        "attempt": ("Attempt", lambda job, _now, _root: _attempt_cell(job), False),
        "submission_group": (
            "Group",
            lambda job, _now, _root: _string_or_empty(job.get("effective_submission_group", "")),
            False,
        ),
        "resubmissions": ("Resubs", lambda job, _now, _root: _string_or_empty(job.get("resubmissions_count", "")), False),
        "hostname": ("Hostname", lambda job, _now, _root: _string_or_empty(job.get("effective_hostname", "")), False),
        "output_path": ("Output", lambda job, _now, root: display_path(job.get("effective_output_path"), root), False),
        "script_path": ("Script", lambda job, _now, root: display_path(job.get("effective_script_path"), root), False),
        "primary_job_id": ("Primary Job ID", lambda job, _now, _root: _string_or_dash(job.get("primary_job_id")), False),
        "primary_state": ("Primary State", lambda job, _now, _root: _string_or_dash(job.get("primary_state_raw")), True),
        "history": ("History", lambda job, _now, _root: " -> ".join(str(item) for item in job.get("attempt_history", [])), False),
    }


def _resolve_collection_show_columns(configured: Optional[Sequence[str]]) -> tuple[str, ...]:
    registry = _collection_show_column_registry()
    selected: list[str] = []
    for candidate in configured or ():
        key = str(candidate).strip()
        if key and key in registry and key not in selected:
            selected.append(key)
    return tuple(selected or DEFAULT_COLLECTION_SHOW_COLUMNS)


def _build_collection_show_jobs_table(
    jobs: Sequence[Dict[str, Any]],
    *,
    columns: Optional[Sequence[str]],
    now: datetime,
    project_root: Any = None,
    title: str,
    path_label_prefix: Optional[str] = None,
) -> TableSection:
    registry = _collection_show_column_registry()
    column_ids = list(_resolve_collection_show_columns(columns))
    cells = [[registry[column_id][1](job, now, project_root) for column_id in column_ids] for job in jobs]

    # Hide columns with nothing to say for any row (e.g. ETA when nothing is active).
    # Attempt is also hidden when it only repeats Resubs (latest attempt of every job).
    attempt_redundant = "resubmissions" in column_ids and all(
        _to_non_negative_int(job.get("effective_attempt_index")) == _to_non_negative_int(job.get("resubmissions_count"))
        for job in jobs
    )
    keep = []
    for idx, column_id in enumerate(column_ids):
        if column_id in _ALWAYS_SHOWN_COLUMNS or not cells:
            keep.append(idx)
            continue
        if column_id == "attempt" and attempt_redundant:
            continue
        empty_values = _UNINFORMATIVE_VALUES.get(column_id, {""})
        if any(row[idx].strip() not in empty_values for row in cells):
            keep.append(idx)
    column_ids = [column_ids[idx] for idx in keep]
    rows = [[row[idx] for idx in keep] for row in cells]

    return TableSection(
        title=title,
        headers=[registry[column_id][0] for column_id in column_ids],
        rows=rows,
        status_columns=tuple(idx for idx, column_id in enumerate(column_ids) if registry[column_id][2]),
        empty_message="  (no jobs)",
        path_columns=tuple(idx for idx, column_id in enumerate(column_ids) if column_id in _PATH_COLUMNS),
        wrap_columns=tuple(idx for idx, column_id in enumerate(column_ids) if column_id in _WRAP_COLUMNS),
        link_root=str(project_root) if project_root is not None else None,
        path_label_prefix=path_label_prefix,
        optional_columns=tuple(column_ids.index(column_id) for column_id in _DROP_ORDER if column_id in column_ids),
    )


def _format_collection_eta(
    *,
    estimated_completion_at: Optional[str],
    estimable_active_jobs: int,
    active_jobs: int,
    now: datetime,
) -> str:
    formatted = _format_eta(estimated_completion_at, now, with_zone=True)
    if not formatted:
        return ""
    if active_jobs and estimable_active_jobs < active_jobs:
        # "18:24 EST (in 3m)" -> "18:24 EST (in 3m; 1/2 active jobs estimable)"
        formatted = f"{formatted[:-1]}; {estimable_active_jobs}/{active_jobs} active jobs estimable)"
    return formatted


def build_collection_show_report(
    *,
    collection: Any,
    jobs: Sequence[Dict[str, Any]],
    summary: Dict[str, int],
    attempt_mode: str,
    submission_group: Optional[str],
    summary_jobs: Optional[Sequence[Dict[str, Any]]] = None,
    include_jobs_table: bool = True,
    jobs_table_columns: Optional[Sequence[str]] = None,
    metadata_links: Optional[Sequence[Tuple[str, Any]]] = None,
    runtime_now: Optional[datetime] = None,
    estimated_completion_at: Optional[str] = None,
    estimated_remaining_seconds: Optional[int] = None,
    estimable_active_jobs: int = 0,
    active_jobs: int = 0,
    project_root: Any = None,
    state_filter: str = "all",
) -> CollectionShowReport:
    """Build the view model for `collections show` (with table) and `status` (without)."""
    now = runtime_now or local_now()
    if now.tzinfo is None:
        now = now.astimezone()
    summary_source_jobs = list(summary_jobs if summary_jobs is not None else jobs)

    # Metadata: only rows that carry information.
    metadata: List[Tuple[str, str]] = []
    description = str(getattr(collection, "description", "") or "").strip()
    if description and include_jobs_table:
        metadata.append(("Description", description))
    cluster = str(getattr(collection, "cluster", "") or "").strip()
    if cluster and include_jobs_table:
        metadata.append(("Cluster", cluster))
    updated = humanize_delta(getattr(collection, "updated_at", None), reference=now)
    if updated:
        created = humanize_delta(getattr(collection, "created_at", None), reference=now)
        if created and created != updated and include_jobs_table:
            updated = f"{updated} (created {created})"
        metadata.append(("Updated", updated))
    if attempt_mode and attempt_mode != "latest":
        metadata.append(("Attempt mode", str(attempt_mode)))
    if submission_group:
        metadata.append(("Submission group", str(submission_group)))
    eta = _format_collection_eta(
        estimated_completion_at=estimated_completion_at,
        estimable_active_jobs=estimable_active_jobs,
        active_jobs=active_jobs,
        now=now,
    )
    if eta:
        metadata.append(("ETA", eta))
    logs_dir_label = None
    if include_jobs_table:
        for label, value in metadata_links or ():
            shown = display_path(value, project_root)
            if shown:
                metadata.append((label, shown))
                if label == "Logs Dir":
                    logs_dir_label = shown

    # Summary line.
    raw_breakdowns: Dict[str, Dict[str, int]] = {}
    for job in summary_source_jobs:
        category = _job_category(job)
        raw = _raw_state_token(job.get("effective_state_raw"))
        if category == "not_submitted" or raw is None:
            continue
        bucket = raw_breakdowns.setdefault(category, {})
        bucket[raw] = bucket.get(raw, 0) + 1

    submitted_primary = sum(1 for job in summary_source_jobs if _has_submitted_job_id(job.get("primary_job_id")))
    resubmissions = sum(_to_non_negative_int(job.get("resubmissions_count", 0)) for job in summary_source_jobs)
    extras = []
    if resubmissions:
        extras.append(f"+{resubmissions} resubmission{'s' if resubmissions != 1 else ''}")
    progress = build_progress_summary(
        summary,
        total=int(summary.get("total", len(summary_source_jobs)) or 0),
        raw_breakdowns=raw_breakdowns,
        extras=extras,
    )

    jobs_table = None
    if include_jobs_table:
        title = f"Jobs ({len(jobs)})"
        if state_filter and state_filter != "all":
            title = f"Jobs ({len(jobs)} of {progress.total}, state: {state_filter.replace('_', ' ')})"
        jobs_table = _build_collection_show_jobs_table(
            jobs,
            columns=jobs_table_columns,
            now=now,
            project_root=project_root,
            title=title,
            path_label_prefix=logs_dir_label,
        )

    return CollectionShowReport(
        title=f"Collection: {collection.name}",
        metadata=metadata,
        summary=progress,
        jobs_table=jobs_table,
        link_root=str(project_root) if project_root is not None else None,
    )


def build_collection_show_report_from_data(data: Any, *, project_root: Any = None) -> CollectionShowReport:
    """Build the show/status view model from ``workflows.collections.CollectionShowData``."""
    return build_collection_show_report(
        collection=data.collection,
        jobs=data.jobs,
        summary=data.summary,
        attempt_mode=data.attempt_mode,
        submission_group=data.submission_group,
        summary_jobs=data.summary_jobs,
        include_jobs_table=data.include_jobs_table,
        jobs_table_columns=data.jobs_table_columns,
        metadata_links=data.metadata_links,
        runtime_now=data.now,
        estimated_completion_at=data.estimated_completion_at,
        estimated_remaining_seconds=data.estimated_remaining_seconds,
        estimable_active_jobs=data.estimable_active_jobs,
        active_jobs=data.active_jobs,
        project_root=project_root,
        state_filter=data.state_filter,
    )


# ---------------------------------------------------------------------------
# collections list
# ---------------------------------------------------------------------------


def build_collection_list_report(
    *,
    rows: Sequence[Dict[str, Any]],
    now: Optional[datetime] = None,
    hint: Sequence[str] = (),
) -> CollectionListReport:
    """Build view-model for collection list output (counts always add up to Total)."""
    reference = now or local_now()
    show_unknown = any(int(row.get("unknown", 0) or 0) for row in rows)
    states = ["completed", "failed", "running", "pending", "not_submitted"]
    if show_unknown:
        states.append("unknown")

    table_rows = []
    for row in rows:
        total = int(row.get("total", 0) or 0)
        counts = [(state, int(row.get(state, 0) or 0)) for state in STATUS_ORDER]
        completed = int(row.get("completed", 0) or 0)
        pct = f"{round(100 * completed / total):>3d}%" if total else "  -"
        table_rows.append(
            [
                str(row.get("name", "")),
                f"{ascii_bar(counts, LIST_BAR_WIDTH)} {pct}",
                str(total),
                *[str(int(row.get(state, 0) or 0)) for state in states],
                humanize_delta(row.get("updated_at"), reference=reference) or "-",
            ]
        )

    headers = ["Name", "Progress", "Total", *[STATUS_LABELS[state].title() for state in states], "Updated"]
    return CollectionListReport(
        title=f"Collections ({len(rows)})" if rows else "Collections",
        table=TableSection(
            title="",
            headers=headers,
            rows=table_rows,
            empty_message="  (no collections)",
            bar_columns=(1,),
        ),
        hint=tuple(hint),
    )


# ---------------------------------------------------------------------------
# collections analyze
# ---------------------------------------------------------------------------


def _format_param_value(value: Any) -> str:
    # Same formatting as Collection.analyze_status_by_params.
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _value_sort_key(value: str) -> tuple:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return (1, 0.0, str(value))
    if number != number:  # NaN
        return (1, 0.0, str(value))
    return (0, number, str(value))


def _group_counts(
    jobs: Iterable[Dict[str, Any]],
    param: str,
) -> Dict[str, Dict[str, int]]:
    grouped: Dict[str, Dict[str, int]] = {}
    for job in jobs:
        params = job.get("parameters") or {}
        if param not in params:
            continue
        key = _format_param_value(params[param])
        bucket = grouped.setdefault(key, {state: 0 for state in STATUS_ORDER})
        bucket[job["state"]] = bucket.get(job["state"], 0) + 1
    return grouped


def _counts_from_analysis_entry(entry: Dict[str, Any]) -> Dict[str, int]:
    counts = {state: 0 for state in STATUS_ORDER}
    for state, value in (entry.get("counts") or {}).items():
        counts[state] = int(value or 0)
    return counts


def build_collection_analyze_report(
    *,
    collection_name: str,
    analysis: Dict[str, Any],
    attempt_mode: str,
    min_support: int,
    top_k: int,
    selected_params: Optional[Sequence[str]],
    submission_group: Optional[str] = None,
    jobs: Optional[Sequence[Dict[str, Any]]] = None,
) -> CollectionAnalyzeReport:
    """Build view-model for collection analyze output.

    ``jobs`` are ``{"state": <category>, "parameters": {...}}`` rows using the
    same vocabulary as `show` (including not_submitted). Without them, the
    counts stored in ``analysis`` are used.
    """
    summary = analysis["summary"]
    parameters = analysis["parameters"]
    skipped_requested = analysis["metadata"].get("skipped_params") or []

    metadata_lines = [f"Attempt mode: {attempt_mode} | Min support: {min_support} | Top-k: {top_k}"]
    if submission_group:
        metadata_lines.append(f"Submission group: {submission_group} (latest attempt within group)")
    if selected_params:
        metadata_lines.append(f"Selected params: {', '.join(selected_params)}")

    # Overall counts in the show vocabulary.
    if jobs is not None:
        overall_counts = {state: 0 for state in STATUS_ORDER}
        for job in jobs:
            overall_counts[job["state"]] = overall_counts.get(job["state"], 0) + 1
        total_jobs = len(jobs)
    else:
        overall_counts = {state: int(summary["counts"].get(state, 0)) for state in STATUS_ORDER}
        total_jobs = int(summary["total_jobs"])
    overall = build_progress_summary(overall_counts, total=total_jobs)
    shown_states = [state for state in STATUS_ORDER if overall_counts.get(state, 0) > 0]

    info_messages: List[str] = []
    parameter_tables: List[TableSection] = []
    notes: List[str] = []
    unique_params: List[str] = []
    constant_params: List[str] = []
    displayed: set[str] = set()
    param_rows: List[Tuple[str, List[List[str]]]] = []
    any_low_n = False

    for block in parameters:
        param = block["param"]
        if jobs is not None:
            grouped = _group_counts(jobs, param)
        else:
            grouped = {str(entry["value"]): _counts_from_analysis_entry(entry) for entry in block["values"]}
        if len(grouped) < 2:
            constant_params.append(param)
            continue
        sizes = {value: sum(counts.values()) for value, counts in grouped.items()}
        if not selected_params and all(size == 1 for size in sizes.values()):
            unique_params.append(param)
            continue

        rows = []
        for value in sorted(grouped, key=_value_sort_key):
            counts = grouped[value]
            n = sizes[value]
            low = n < min_support
            any_low_n = any_low_n or low
            rows.append(
                [
                    value,
                    str(n),
                    *[str(counts.get(state, 0)) for state in shown_states],
                    _format_pct(counts.get("failed", 0) / n if n else 0.0),
                    _format_pct(counts.get("completed", 0) / n if n else 0.0),
                    "yes" if low else "",
                ]
            )
        displayed.add(param)
        param_rows.append((param, rows))

    # The Low N column only appears when some group is below min_support.
    keep = None if any_low_n else -1
    headers = ["Value", "N", *[STATUS_LABELS[state].title() for state in shown_states], "Fail %", "Complete %", "Low N"]
    for param, rows in param_rows:
        parameter_tables.append(
            TableSection(
                title=f"Parameter: {param}",
                headers=headers[:keep],
                rows=[row[:keep] for row in rows],
            )
        )
    if any_low_n:
        notes.append(f"Low N marks groups with n < min_support ({min_support}).")

    if unique_params:
        info_messages.append(f"Skipped (unique per job): {', '.join(unique_params)}")
    if constant_params:
        info_messages.append(f"Skipped (same for every job): {', '.join(constant_params)}")
    if skipped_requested:
        info_messages.append(f"Requested params not found: {', '.join(skipped_requested)}")
    if not parameter_tables:
        info_messages.insert(0, "No parameter breakdown: no parameter splits the jobs into groups.")

    top_risky_table = None
    top_stable_table = None
    if parameter_tables:
        risky = [
            entry
            for entry in analysis["top_risky_values"]
            if entry["param"] in displayed and entry["rates"]["failure_rate"] > 0
        ]
        stable = [
            entry
            for entry in analysis["top_stable_values"]
            if entry["param"] in displayed and entry["rates"]["completion_rate"] > 0
        ]
        if risky:
            top_risky_table = _build_top_values_table("Top risky values (by failure rate):", risky, "failure_rate")
        if stable:
            top_stable_table = _build_top_values_table("Top stable values (by completion rate):", stable, "completion_rate")

    return CollectionAnalyzeReport(
        title=f"Collection Analysis: {collection_name}",
        metadata_lines=metadata_lines,
        overall=overall,
        info_messages=info_messages,
        parameter_tables=parameter_tables,
        top_risky_table=top_risky_table,
        top_stable_table=top_stable_table,
        notes=notes,
    )


def build_collection_analyze_report_from_data(data: Any) -> CollectionAnalyzeReport:
    """Build the analyze view model from ``workflows.collections.CollectionAnalyzeData``."""
    return build_collection_analyze_report(
        collection_name=data.collection_name,
        analysis=data.analysis,
        attempt_mode=data.attempt_mode,
        min_support=data.min_support,
        top_k=data.top_k,
        selected_params=data.selected_params,
        submission_group=data.submission_group,
        jobs=data.jobs,
    )


def _build_top_values_table(
    title: str,
    entries: Sequence[Dict[str, Any]],
    rate_key: str,
) -> TableSection:
    rows = [
        [
            str(entry["param"]),
            str(entry["value"]),
            str(entry["n"]),
            _format_pct(entry["rates"][rate_key]),
            str(entry["counts"].get("failed", 0)),
            str(entry["counts"].get("completed", 0)),
        ]
        for entry in entries
    ]
    return TableSection(
        title=title,
        headers=["Param", "Value", "N", "Rate %", "Failed", "Completed"],
        rows=rows,
        empty_message="  (no groups met min support)",
    )


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def render_collection_show_report(report: CollectionShowReport, backend: UIBackend) -> None:
    """Render collection show/status report with selected backend."""
    backend.heading(report.title)
    backend.kv_block(report.metadata, link_root=report.link_root)
    backend.text()
    backend.summary(report.summary)
    if report.jobs_table is not None:
        backend.table(report.jobs_table)


def render_collection_list_report(report: CollectionListReport, backend: UIBackend) -> None:
    """Render collection list report with selected backend."""
    backend.heading(report.title)
    backend.table(report.table)
    for line in report.hint:
        backend.text(line)


def render_collection_analyze_report(report: CollectionAnalyzeReport, backend: UIBackend) -> None:
    """Render collection analyze report with selected backend."""
    backend.heading(report.title)
    for line in report.metadata_lines:
        backend.text(line)
    backend.text()
    backend.summary(report.overall)
    for table in report.parameter_tables:
        backend.table(table)
    if report.info_messages:
        backend.text()
        for message in report.info_messages:
            backend.text(message)
    if report.top_risky_table:
        backend.table(report.top_risky_table)
    if report.top_stable_table:
        backend.table(report.top_stable_table)
    backend.notes(report.notes)
