"""Collection inspection and maintenance workflows."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from slurmkit.collections import (
    Collection,
    CollectionManager,
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
    RefreshResult,
    refresh_collection,
)
from slurmkit.config import Config
from slurmkit.slurm import SlurmCommandError, cancel_job, get_active_queue_timing
from slurmkit.utils.time import humanize_delta, now as local_now, parse_ts

from .shared import ReviewPlan, format_review


@dataclass
class RenderableReport:
    report: Any
    payload: Optional[Dict[str, Any]]
    warnings: List[str] = field(default_factory=list)


@dataclass
class CollectionShowData:
    """Everything `collections show` / `status` display; the CLI builds the view from it."""

    collection: Collection
    jobs: List[Dict[str, Any]]
    summary_jobs: List[Dict[str, Any]]
    summary: Dict[str, int]
    attempt_mode: str
    submission_group: Optional[str]
    state_filter: str
    include_jobs_table: bool
    jobs_table_columns: Optional[List[str]]
    now: datetime
    estimated_completion_at: Optional[str]
    estimated_remaining_seconds: Optional[int]
    estimable_active_jobs: int
    active_jobs: int
    # (label, absolute path) pairs: Spec, Collection File, Scripts Dir, Logs Dir.
    metadata_links: List[tuple] = field(default_factory=list)


@dataclass
class CollectionAnalyzeData:
    """Data for `collections analyze`; ``jobs`` use the show vocabulary (incl. not_submitted)."""

    collection_name: str
    analysis: Dict[str, Any]
    jobs: List[Dict[str, Any]]
    attempt_mode: str
    min_support: int
    top_k: int
    selected_params: Optional[List[str]]
    submission_group: Optional[str]


def refresh_warning(collection: Collection, result: RefreshResult) -> Optional[str]:
    """One-line warning shown when a refresh could not reach SLURM."""
    if result.ok:
        return None
    saved = humanize_delta(collection.updated_at) or "at an unknown time"
    return f"Could not refresh from SLURM: {result.error} Showing states saved {saved}."


@contextmanager
def _open_collection(manager: CollectionManager, name: str, refresh: bool):
    """Yield (collection, warnings); with refresh, update states under the collection lock."""
    warnings: List[str] = []
    if not refresh:
        yield manager.load(name), warnings
        return
    with manager.transaction(name) as collection:
        warning = refresh_warning(collection, refresh_collection(collection))
        if warning:
            warnings.append(warning)
        yield collection, warnings


def _parse_sort_timestamp(value: Any) -> Optional[float]:
    """Epoch seconds for sorting; naive timestamps are local time. None if unparseable."""
    parsed = parse_ts(value)
    if parsed is None:
        return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _sort_collection_summaries(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Active collections first, then most recently updated, then by name."""

    def _is_active(row: Dict[str, Any]) -> bool:
        return any(int(row.get(key, 0) or 0) > 0 for key in ("running", "pending", "unknown"))

    def _key(row: Dict[str, Any]) -> tuple[bool, bool, float, str]:
        timestamp = _parse_sort_timestamp(row.get("updated_at"))
        return (
            not _is_active(row),
            timestamp is None,
            -timestamp if timestamp is not None else 0.0,
            str(row.get("name", "")),
        )

    return sorted(rows, key=_key)


def _row_eta_key(row: Dict[str, Any]) -> tuple[str, int]:
    job_name = str(row.get("job_name", ""))
    try:
        attempt_index = int(row.get("effective_attempt_index", -1))
    except (TypeError, ValueError):
        attempt_index = -1
    return job_name, attempt_index


def _empty_eta_fields() -> Dict[str, Optional[Any]]:
    return {
        "effective_eta_start_at": None,
        "effective_eta_completion_at": None,
        "effective_eta_remaining_seconds": None,
    }


def _parse_eta_timestamp(value: Any, *, local_tz: Any = None) -> Optional[datetime]:
    """Parse a SLURM/slurmkit timestamp (naive = local time) into local time."""
    parsed = parse_ts(value)
    if parsed is None:
        return None
    return parsed.astimezone(local_tz) if local_tz is not None else parsed.astimezone()


def list_collection_summaries(
    *,
    manager: CollectionManager,
    attempt_mode: str = "latest",
) -> List[Dict[str, Any]]:
    rows = manager.list_collections_with_summary(attempt_mode=attempt_mode)
    return _sort_collection_summaries(rows)


def load_collection(
    *,
    manager: CollectionManager,
    name: str,
) -> Collection:
    return manager.load(name)


def show_collection(
    *,
    config: Config,
    manager: CollectionManager,
    name: str,
    refresh: bool,
    state_filter: str = "all",
    json_mode: bool,
    attempt_mode: str,
    submission_group: Optional[str] = None,
    include_jobs_table: bool = True,
    include_jobs_in_payload: bool = True,
    jobs_table_columns: Optional[List[str]] = None,
    compact_payload: bool = False,
) -> RenderableReport:
    def _resolve_link_path(raw: Any) -> Optional[str]:
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = config.project_root / path
        try:
            return str(path.resolve())
        except OSError:
            return str(path)

    with _open_collection(manager, name, refresh) as (collection, warnings):
        pass

    effective_state = None if state_filter == "all" else state_filter
    all_effective_jobs = collection.get_effective_jobs(
        attempt_mode=attempt_mode,
        submission_group=submission_group,
        state=None,
    )
    effective_jobs = all_effective_jobs
    if effective_state is not None:
        effective_jobs = collection.get_effective_jobs(
            attempt_mode=attempt_mode,
            submission_group=submission_group,
            state=effective_state,
        )
    effective_summary = collection.get_effective_summary(
        attempt_mode=attempt_mode,
        submission_group=submission_group,
    )
    summary_jobs = all_effective_jobs

    now_local = local_now()
    eta_by_row: Dict[tuple[str, int], Dict[str, Optional[Any]]] = {
        _row_eta_key(row): _empty_eta_fields()
        for row in summary_jobs
    }
    active_rows: List[Dict[str, Any]] = []
    active_job_ids: set[str] = set()
    for row in summary_jobs:
        normalized = str(row.get("effective_state", "")).strip().lower()
        effective_job_id = row.get("effective_job_id")
        if normalized not in {JOB_STATE_PENDING, JOB_STATE_RUNNING}:
            continue
        if effective_job_id is None or not str(effective_job_id).strip():
            continue
        active_rows.append(row)
        active_job_ids.add(str(effective_job_id).strip())

    queue_timing: Dict[str, Dict[str, Any]] = {}
    if active_job_ids:
        try:
            queue_timing = get_active_queue_timing(job_ids=sorted(active_job_ids))
        except SlurmCommandError:
            queue_timing = {}
    estimable_active_jobs = 0
    aggregate_completion: Optional[datetime] = None
    for row in active_rows:
        key = _row_eta_key(row)
        normalized = str(row.get("effective_state", "")).strip().lower()
        job_id = str(row.get("effective_job_id")).strip()
        timing = queue_timing.get(job_id, {})

        start_dt: Optional[datetime] = None
        completion_dt: Optional[datetime] = None

        if normalized == JOB_STATE_PENDING:
            start_dt = _parse_eta_timestamp(
                timing.get("estimated_start_at"),
                local_tz=now_local.tzinfo,
            )
            time_limit_seconds = timing.get("time_limit_seconds")
            if start_dt is not None and isinstance(time_limit_seconds, int):
                completion_dt = start_dt + timedelta(seconds=time_limit_seconds)

        elif normalized == JOB_STATE_RUNNING:
            time_left_seconds = timing.get("time_left_seconds")
            if isinstance(time_left_seconds, int):
                completion_dt = now_local + timedelta(seconds=time_left_seconds)
                start_dt = _parse_eta_timestamp(
                    row.get("effective_started_at"),
                    local_tz=now_local.tzinfo,
                )
            else:
                start_dt = _parse_eta_timestamp(
                    row.get("effective_started_at"),
                    local_tz=now_local.tzinfo,
                )
                time_limit_seconds = timing.get("time_limit_seconds")
                if start_dt is not None and isinstance(time_limit_seconds, int):
                    completion_dt = start_dt + timedelta(seconds=time_limit_seconds)

        if completion_dt is None:
            eta_by_row[key] = _empty_eta_fields()
            continue

        estimable_active_jobs += 1
        if aggregate_completion is None or completion_dt > aggregate_completion:
            aggregate_completion = completion_dt
        eta_by_row[key] = {
            "effective_eta_start_at": (
                start_dt.isoformat(timespec="seconds")
                if start_dt is not None
                else None
            ),
            "effective_eta_completion_at": completion_dt.isoformat(timespec="seconds"),
            "effective_eta_remaining_seconds": max(
                int((completion_dt - now_local).total_seconds()),
                0,
            ),
        }

    for row in summary_jobs:
        row.update(eta_by_row.get(_row_eta_key(row), _empty_eta_fields()))
    for row in effective_jobs:
        row.update(eta_by_row.get(_row_eta_key(row), _empty_eta_fields()))

    active_jobs = len(active_rows)
    estimated_completion_at = (
        aggregate_completion.isoformat(timespec="seconds")
        if aggregate_completion is not None
        else None
    )
    estimated_remaining_seconds = None
    if aggregate_completion is not None:
        estimated_remaining_seconds = max(
            int((aggregate_completion - now_local).total_seconds()),
            0,
        )

    generation = collection.generation if isinstance(collection.generation, dict) else {}
    links = {
        "spec_path": _resolve_link_path(generation.get("spec_path")),
        "collection_file": _resolve_link_path(manager.collections_dir / f"{collection.name}.yaml"),
        "scripts_dir": _resolve_link_path(generation.get("scripts_dir")),
        "logs_dir": _resolve_link_path(generation.get("logs_dir")),
    }
    metadata_links = [
        (label, links[key])
        for label, key in (
            ("Spec", "spec_path"),
            ("Collection File", "collection_file"),
            ("Scripts Dir", "scripts_dir"),
            ("Logs Dir", "logs_dir"),
        )
        if links[key]
    ]

    payload = None
    if json_mode:
        if compact_payload:
            payload = {
                "collection": {
                    "name": collection.name,
                    "description": collection.description,
                    "created_at": collection.created_at,
                    "updated_at": collection.updated_at,
                    "cluster": collection.cluster,
                    "attempt_mode": attempt_mode,
                    "submission_group": submission_group,
                    "estimated_completion_at": estimated_completion_at,
                    "estimated_remaining_seconds": estimated_remaining_seconds,
                    "estimable_active_jobs": estimable_active_jobs,
                    "active_jobs": active_jobs,
                },
                "summary": effective_summary,
                "links": links,
            }
        else:
            payload = {
                **collection.to_dict(),
                "effective_summary": effective_summary,
                "effective_attempt_mode": attempt_mode,
                "effective_submission_group": submission_group,
                "links": links,
                "estimated_completion_at": estimated_completion_at,
                "estimated_remaining_seconds": estimated_remaining_seconds,
                "estimable_active_jobs": estimable_active_jobs,
                "active_jobs": active_jobs,
            }
            if include_jobs_in_payload:
                serialized_jobs = []
                for row in effective_jobs:
                    serialized_jobs.append(
                        {
                            "job_name": row["job_name"],
                            "parameters": row.get("parameters", {}),
                            "attempts_count": row.get("attempts_count"),
                            "resubmissions_count": row.get("resubmissions_count"),
                            "effective_job_id": row.get("effective_job_id"),
                            "effective_state": row.get("effective_state_raw"),
                            "effective_state_normalized": row.get("effective_state"),
                            # JSON/debug contract: expose full row diagnostics
                            # without altering default human table rendering.
                            "effective_raw_state": row.get("effective_raw_state"),
                            "effective_hostname": row.get("effective_hostname"),
                            "effective_attempt_label": row.get("effective_attempt_label"),
                            "effective_attempt_index": row.get("effective_attempt_index"),
                            "effective_submission_group": row.get("effective_submission_group"),
                            "effective_started_at": row.get("effective_started_at"),
                            "effective_completed_at": row.get("effective_completed_at"),
                            "effective_eta_start_at": row.get("effective_eta_start_at"),
                            "effective_eta_completion_at": row.get("effective_eta_completion_at"),
                            "effective_eta_remaining_seconds": row.get("effective_eta_remaining_seconds"),
                            "effective_script_path": row.get("effective_script_path"),
                            "effective_output_path": row.get("effective_output_path"),
                            "effective_attempt_history": row.get("attempt_history", []),
                            "primary_job_id": row.get("primary_job_id"),
                            "primary_state": row.get("primary_state_raw"),
                        }
                    )
                payload["jobs"] = serialized_jobs

    # The CLI turns this data into a view (slurmkit.cli.ui.reports); workflows stay UI-free.
    report = CollectionShowData(
        collection=collection,
        jobs=effective_jobs,
        summary_jobs=summary_jobs,
        summary=effective_summary,
        attempt_mode=attempt_mode,
        submission_group=submission_group,
        state_filter=state_filter,
        include_jobs_table=include_jobs_table,
        jobs_table_columns=jobs_table_columns,
        now=now_local,
        estimated_completion_at=estimated_completion_at,
        estimated_remaining_seconds=estimated_remaining_seconds,
        estimable_active_jobs=estimable_active_jobs,
        active_jobs=active_jobs,
        metadata_links=metadata_links,
    )
    return RenderableReport(report=report, payload=payload, warnings=warnings)


def analyze_collection(
    *,
    manager: CollectionManager,
    name: str,
    refresh: bool,
    json_mode: bool,
    attempt_mode: str,
    min_support: int,
    params: Optional[List[str]],
    submission_group: Optional[str],
    top_k: int,
) -> RenderableReport:
    with _open_collection(manager, name, refresh) as (collection, warnings):
        pass
    analysis = collection.analyze_status_by_params(
        attempt_mode=attempt_mode,
        submission_group=submission_group,
        min_support=min_support,
        selected_params=params,
        top_k=top_k,
    )
    payload = analysis if json_mode else None
    effective_mode = analysis["metadata"]["attempt_mode"]
    # Same state vocabulary as `show`: unsubmitted jobs are "not_submitted".
    jobs = [
        {
            "state": "not_submitted" if row.get("effective_job_id") is None else row.get("effective_state"),
            "parameters": row.get("parameters", {}) or {},
        }
        for row in collection.get_effective_jobs(
            attempt_mode=effective_mode,
            submission_group=submission_group,
        )
    ]
    report = CollectionAnalyzeData(
        collection_name=collection.name,
        analysis=analysis,
        jobs=jobs,
        attempt_mode=effective_mode,
        min_support=min_support,
        top_k=top_k,
        selected_params=params,
        submission_group=submission_group,
    )
    return RenderableReport(report=report, payload=payload, warnings=warnings)


def refresh_collections(
    *,
    manager: CollectionManager,
    name: Optional[str],
    refresh_all: bool,
) -> Dict[str, Any]:
    names = manager.list_collections() if refresh_all else [str(name)]
    total_updates = 0
    refreshed = 0
    errors: List[str] = []
    for collection_name in names:
        if not collection_name or not manager.exists(collection_name):
            continue
        with manager.transaction(collection_name) as collection:
            result = refresh_collection(collection)
        if not result.ok:
            errors.append(f"{collection_name}: {result.error}")
            if result.unavailable:
                break  # same answer for every other collection
            continue
        total_updates += result.updated
        refreshed += 1
    return {"collections_refreshed": refreshed, "jobs_updated": total_updates, "errors": errors}


@dataclass
class CancelPlan:
    collection: Collection
    targets: List[Dict[str, Any]]
    review: ReviewPlan


def plan_cancel_collection(
    *,
    collection: Collection,
) -> CancelPlan:
    targets = []
    for job in collection.jobs:
        for index, attempt in enumerate(job.get("attempts", [])):
            normalized = collection._normalize_state(attempt.get("state"))
            if normalized not in {JOB_STATE_PENDING, JOB_STATE_RUNNING}:
                continue
            targets.append(
                {
                    "job_name": job["job_name"],
                    "attempt_index": index,
                    "attempt_label": "primary" if index == 0 else f"resubmission #{index}",
                    "job_id": str(attempt.get("job_id")),
                    "state": str(attempt.get("state") or "UNKNOWN"),
                }
            )
    review = format_review(
        "Cancel plan",
        [
            f"Collection: {collection.name}",
            f"Active attempts to cancel: {len(targets)}",
        ],
        [
            f"{target['job_name']} [{target['attempt_label']}] (ID: {target['job_id']}, State: {target['state']})"
            for target in targets
        ],
    )
    return CancelPlan(collection=collection, targets=targets, review=review)


def execute_cancel_collection(
    *,
    manager: CollectionManager,
    plan: CancelPlan,
    dry_run: bool,
) -> Dict[str, Any]:
    cancelled_ids: List[str] = []
    errors: List[str] = []
    for target in plan.targets:
        if dry_run:
            continue
        success, message = cancel_job(target["job_id"], dry_run=False)
        if success:
            cancelled_ids.append(target["job_id"])
        else:
            errors.append(f"{target['job_id']}: {message}")

    if not dry_run and cancelled_ids:
        with manager.transaction(plan.collection.name) as collection:
            for job in collection.jobs:
                for attempt in job.get("attempts", []):
                    if str(attempt.get("job_id")) in cancelled_ids:
                        attempt["state"] = "CANCELLED"

    return {"cancelled_ids": cancelled_ids, "errors": errors}


def delete_collection(
    *,
    manager: CollectionManager,
    name: str,
) -> bool:
    return manager.delete(name)
