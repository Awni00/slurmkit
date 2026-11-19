"""Generation, submission, and resubmission workflows."""

from __future__ import annotations

import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from slurmkit.collections import (
    attempt_is_stale,
    refresh_collection,
    Collection,
    CollectionManager,
    JOB_STATE_COMPLETED,
    JOB_STATE_FAILED,
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
    JOB_STATE_UNKNOWN,
)
from slurmkit.config import Config
from slurmkit.definitions import DefinitionGenerator, find_script_owners, load_definition
from slurmkit.generate import JobGenerator, load_job_spec
from slurmkit.spec_interpolation import has_template_syntax
from slurmkit.slurm import current_cluster_name, resolve_job_output_path, submit_job
from slurmkit.utils.time import now_iso

from .shared import (
    ReviewPlan,
    build_generation_metadata,
    format_review,
    load_python_callback,
    parse_key_value_pairs,
    resolve_generation_context,
    resolve_job_paths_from_spec,
)

RESUBMIT_FILTER_VALUES: Tuple[str, ...] = (
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
    JOB_STATE_COMPLETED,
    JOB_STATE_FAILED,
    JOB_STATE_UNKNOWN,
    "preempted",
    "timeout",
    "cancelled",
    "node_fail",
    "out_of_memory",
    "oom",
    "stale",
    "all",
)
_RESUBMIT_FILTER_VALUE_SET = set(RESUBMIT_FILTER_VALUES)
_RESUBMIT_CANONICAL_FILTERS = {
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
    JOB_STATE_COMPLETED,
    JOB_STATE_FAILED,
    JOB_STATE_UNKNOWN,
}
_RESUBMIT_TERMINAL_FILTER_TOKENS = {
    "preempted": "PREEMPTED",
    "timeout": "TIMEOUT",
    "cancelled": "CANCELLED",
    "node_fail": "NODE_FAIL",
    "out_of_memory": "OUT_OF_MEMORY",
    "oom": "OUT_OF_MEMORY",
}


class ResubmitFilterError(ValueError):
    """Raised when a resubmit filter is invalid or does not match target jobs."""


def format_resubmit_filter_values() -> str:
    return ", ".join(RESUBMIT_FILTER_VALUES)


def normalize_resubmit_filter_name(filter_name: str) -> str:
    normalized = str(filter_name or "").strip().lower()
    if normalized not in _RESUBMIT_FILTER_VALUE_SET:
        raise ResubmitFilterError(
            f"Unsupported --filter value '{filter_name}'. "
            f"Allowed values: {format_resubmit_filter_values()}"
        )
    if normalized == "oom":
        return "out_of_memory"
    return normalized


def _row_matches_resubmit_filter(row: Dict[str, Any], normalized_filter: str) -> bool:
    if normalized_filter == "all":
        return True

    if normalized_filter == "stale":
        # Ran with parameters the collection no longer has (after generate --update).
        return attempt_is_stale(row["job"])

    effective_state = str(row.get("effective_state") or JOB_STATE_UNKNOWN).strip().lower()
    if normalized_filter in _RESUBMIT_CANONICAL_FILTERS:
        return effective_state == normalized_filter

    # Raw-state filters match the job's resolved SLURM state only (never a
    # step row), so --filter oom does not pick up a completed job that had
    # one OOM srun step.
    desired_terminal = _RESUBMIT_TERMINAL_FILTER_TOKENS[normalized_filter]
    resolved_states = {row.get("effective_state_raw")}
    raw_state = row.get("effective_raw_state")
    if isinstance(raw_state, dict) and isinstance(raw_state.get("resolution"), dict):
        resolved_states.add(raw_state["resolution"].get("canonical_state"))
    tokens = {str(value).strip().upper().split(" ")[0].rstrip("+") for value in resolved_states if value}
    return desired_terminal in tokens


@dataclass
class GeneratePlan:
    spec_path: Path
    spec_data: Dict[str, Any]
    generator: JobGenerator
    collection_name: str
    existing_collection: Optional[Collection]
    job_subdir: str
    scripts_dir: Path
    logs_dir: Path
    items: List[Dict[str, Any]]
    review: ReviewPlan
    skipped_existing: int = 0
    clashes: Dict[str, str] = field(default_factory=dict)
    allow_duplicates: bool = False


@dataclass
class SubmitPlan:
    collection: Collection
    filter_name: str
    items: List[Dict[str, Any]]
    review: ReviewPlan


@dataclass
class ResubmitPlan:
    collection: Collection
    submission_group: str
    regenerate: bool
    items: List[Dict[str, Any]]
    skipped: List[Dict[str, Any]]
    warnings: List[str]
    resubmit_generator: Optional[JobGenerator]
    generation_context: Optional[Dict[str, Any]]
    review: ReviewPlan


def plan_generate(
    *,
    config: Config,
    manager: CollectionManager,
    spec_path: Path,
    collection_name: str,
    allow_duplicates: bool = False,
) -> GeneratePlan:
    spec_data = load_job_spec(spec_path)
    existing_collection = manager.load(collection_name) if manager.exists(collection_name) else None
    generator = JobGenerator.from_spec(
        spec_path,
        config=config,
        collection_name=collection_name,
    )
    job_paths = resolve_job_paths_from_spec(
        config=config,
        spec_data=spec_data,
        spec_path=spec_path,
        collection_name=collection_name,
    )
    scripts_dir = job_paths["scripts_dir"]
    logs_dir = job_paths["logs_dir"]
    raw_job_subdir = str(spec_data.get("job_subdir", ""))
    job_subdir = str(job_paths["job_subdir"])
    items = generator.plan(
        output_dir=scripts_dir,
        collection=existing_collection,
        skip_existing=not allow_duplicates,
    )
    skipped_existing = getattr(generator, "skipped_existing", 0)
    clashes = find_script_owners(
        manager,
        [Path(item["script_path"]) for item in items],
        exclude=manager.normalize_name(collection_name),
    )
    renamed = [
        f"{item['base_job_name']} -> {item['job_name']}"
        for item in items
        if item["base_job_name"] != item["job_name"]
    ]
    review_items = [item["job_name"] for item in items[:10]]
    if len(items) > 10:
        review_items.append(f"... and {len(items) - 10} more")
    if renamed:
        review_items.extend(f"rename {entry}" for entry in renamed[:5])
    review = format_review(
        "Generation plan",
        [
            f"Spec: {spec_path}",
            f"Collection: {collection_name} ({'existing' if existing_collection else 'new'})",
            *(
                [
                    f"Job subdir (raw): {raw_job_subdir}",
                    f"Job subdir (resolved): {job_subdir}",
                ]
                if has_template_syntax(raw_job_subdir)
                else [f"Job subdir: {job_subdir}"]
            ),
            f"Scripts dir: {scripts_dir}",
            f"Logs dir: {logs_dir}",
            f"Jobs to generate: {len(items)}",
        ]
        + ([f"Already in collection (same params, skipped): {skipped_existing}"] if skipped_existing else [])
        + ([f"Renamed for collisions: {len(renamed)}"] if renamed else [])
        + (
            [f"Script clash: {len(clashes)} script(s) belong to {', '.join(sorted(set(clashes.values())))}"]
            if clashes
            else []
        ),
        review_items,
    )
    return GeneratePlan(
        spec_path=spec_path,
        spec_data=spec_data,
        generator=generator,
        collection_name=collection_name,
        existing_collection=existing_collection,
        job_subdir=job_subdir,
        scripts_dir=scripts_dir,
        logs_dir=logs_dir,
        items=items,
        review=review,
        skipped_existing=skipped_existing,
        clashes=clashes,
        allow_duplicates=allow_duplicates,
    )


def execute_generate(
    *,
    config: Config,
    manager: CollectionManager,
    plan: GeneratePlan,
    dry_run: bool,
    force: bool = False,
) -> Dict[str, Any]:
    if plan.clashes and not force and not dry_run:
        owners = ", ".join(repr(owner) for owner in sorted(set(plan.clashes.values())))
        raise FileExistsError(
            f"{len(plan.clashes)} job script(s) in {plan.scripts_dir} are already tracked by {owners}; "
            "generating would overwrite them. Use a different job_subdir in the spec, or pass --force."
        )
    preview = None
    if plan.items:
        first = plan.items[0]
        preview = plan.generator.render_script(first["parameters"], first["job_name"])

    if dry_run or not plan.items:
        return {
            "generated_count": 0 if dry_run else len(plan.items),
            "preview": preview,
            "collection": None,
        }

    with manager.transaction(
        plan.collection_name,
        create=True,
        description=plan.spec_data.get("description", ""),
    ) as collection:
        generated = plan.generator.generate(
            output_dir=plan.scripts_dir,
            collection=collection,
            dry_run=False,
            skip_existing=not plan.allow_duplicates,
        )
        collection.parameters = plan.spec_data.get("parameters", {})
        if plan.spec_data.get("description"):
            collection.description = plan.spec_data.get("description", "")
        collection.generation = build_generation_metadata(
            generator=plan.generator,
            scripts_dir=plan.scripts_dir,
            logs_dir=plan.logs_dir,
            job_subdir=plan.job_subdir,
            spec_path=plan.spec_path,
            project_root=getattr(config, "project_root", None),
        )
    return {
        "generated_count": len(generated),
        "preview": preview,
        "collection": collection,
    }


def plan_submit_collection(
    *,
    collection: Collection,
    filter_name: str,
) -> SubmitPlan:
    if filter_name == "unsubmitted":
        items = [
            {
                "job_name": job["job_name"],
                "path": Path(job["attempts"][0]["script_path"]),
                "job": job,
            }
            for job in collection.jobs
            if job["attempts"][0].get("script_path") and job["attempts"][0].get("job_id") is None
        ]
    else:
        items = [
            {
                "job_name": job["job_name"],
                "path": Path(job["attempts"][0]["script_path"]),
                "job": job,
            }
            for job in collection.jobs
            if job["attempts"][0].get("script_path")
        ]
    review = format_review(
        "Submit plan",
        [
            f"Collection: {collection.name}",
            f"Target scope: {filter_name}",
            f"Jobs to submit: {len(items)}",
        ],
        [f"{item['job_name']}: {item['path']}" for item in items[:10]],
    )
    return SubmitPlan(
        collection=collection,
        filter_name=filter_name,
        items=items,
        review=review,
    )


class _SubmissionRecorder:
    """Persist submissions durably without holding the collection lock.

    Each accepted job ID is first appended to a journal file (fsync'd), so it
    survives Ctrl-C, SIGTERM or SIGKILL. The collection file itself is updated
    in small batches under the lock, so a job's notify trap is never blocked
    by a long submission loop.
    """

    def __init__(self, manager: CollectionManager, collection: Collection, flush_seconds: float = 2.0):
        self.manager = manager
        self.collection = collection
        self.flush_seconds = flush_seconds
        self._pending: List[Dict[str, Any]] = []
        self._last_flush = time.monotonic()
        self._journal = manager.journal_writer(collection.name)
        self._warned = False

    def record(self, entry: Dict[str, Any]) -> None:
        entry = {
            "submitted_at": now_iso(),
            "hostname": socket.gethostname(),
            "cluster": current_cluster_name(),
            **entry,
        }
        if not self._journal.append(entry) and not self._warned:
            # Still recorded in memory and saved at the next flush; only a hard
            # kill before then could lose it.
            print(
                f"Warning: could not write the submission journal ({self._journal.error}); "
                "job IDs are kept in memory and saved every few seconds.",
                file=sys.stderr,
            )
            self._warned = True
        self.collection.apply_submission(entry)  # keep the in-memory copy current for callers
        self._pending.append(entry)
        if time.monotonic() - self._last_flush >= self.flush_seconds:
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        pending, self._pending = self._pending, []
        try:
            with self.manager.transaction(self.collection.name, create=True) as fresh:
                for entry in pending:
                    fresh.apply_submission(entry)
        except BaseException:
            self._pending = pending + self._pending  # still in the journal; keep for a retry
            raise
        self._journal.clear()
        self._last_flush = time.monotonic()

    def close(self) -> None:
        """Flush, then remove the journal. If saving fails it stays for the next command to replay."""
        try:
            self.flush()
        finally:
            self._journal.close(remove=not self._pending)


def execute_submit_collection(
    *,
    manager: CollectionManager,
    plan: SubmitPlan,
    delay: float,
    dry_run: bool,
) -> Dict[str, Any]:
    submitted = 0
    results: List[Dict[str, Any]] = []
    recorder = _SubmissionRecorder(manager, plan.collection)
    try:
        for index, item in enumerate(plan.items):
            success, job_id, message = submit_job(item["path"], dry_run=dry_run)
            results.append(
                {
                    "job_name": item["job_name"],
                    "success": success,
                    "job_id": job_id,
                    "message": message,
                }
            )
            if success:
                submitted += 1
                if not dry_run:
                    output_path = None
                    if job_id is not None:
                        output_path = resolve_job_output_path(
                            item["path"],
                            str(job_id),
                            job_name=item["job_name"],
                            jobs_dir=manager.config.get_path("jobs_dir"),
                            config=manager.config,
                        )
                    recorder.record(
                        {
                            "kind": "submit",
                            "job_name": item["job_name"],
                            "job_id": job_id,
                            "script_path": str(item["path"]),
                            "output_path": str(output_path) if output_path else None,
                        }
                    )
            if delay > 0 and index < len(plan.items) - 1 and not dry_run:
                time.sleep(delay)
    finally:
        recorder.close()

    return {
        "submitted_count": submitted,
        "dry_run": dry_run,
        "results": results,
    }


def _resolve_resubmit_jobs(
    collection: Collection,
    filter_name: str,
    target_job_names: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    normalized_filter = normalize_resubmit_filter_name(filter_name)
    latest_rows_by_name = {
        row["job_name"]: row
        for row in collection.get_effective_jobs(attempt_mode="latest")
    }

    if target_job_names:
        missing = [job_name for job_name in target_job_names if job_name not in latest_rows_by_name]
        if missing:
            missing_text = ", ".join(sorted(set(missing)))
            raise ValueError(
                f"Target jobs not found in collection '{collection.name}': {missing_text}"
            )

        mismatched = [
            job_name
            for job_name in target_job_names
            if not _row_matches_resubmit_filter(latest_rows_by_name[job_name], normalized_filter)
        ]
        if mismatched:
            mismatch_text = ", ".join(sorted(set(mismatched)))
            raise ResubmitFilterError(
                f"Target job(s) do not match --filter {normalized_filter}: {mismatch_text}"
            )
        return [latest_rows_by_name[job_name]["job"] for job_name in target_job_names]

    return [
        row["job"]
        for row in latest_rows_by_name.values()
        if _row_matches_resubmit_filter(row, normalized_filter)
    ]


def _latest_state(job: Dict[str, Any]) -> str:
    return str(job["attempts"][-1].get("state") or "unknown")


def plan_resubmit_collection(
    *,
    config: Config,
    collection: Collection,
    filter_name: str,
    template: Optional[Path],
    extra_params: Optional[str],
    extra_params_file: Optional[Path],
    extra_params_function: str,
    select_file: Optional[Path],
    select_function: str,
    submission_group: Optional[str],
    regenerate: Optional[bool],
    target_job_names: Optional[List[str]] = None,
) -> ResubmitPlan:
    normalized_filter = normalize_resubmit_filter_name(filter_name)
    refresh_result = refresh_collection(collection)
    static_extra_params = parse_key_value_pairs(extra_params)
    resolved_regenerate = True if regenerate is None else bool(regenerate)
    group_name = submission_group or datetime.now().strftime("resubmit_%Y%m%d_%H%M%S")

    extra_params_callback = load_python_callback(
        extra_params_file,
        extra_params_function,
        callback_kind="extra_params",
    )
    select_callback = load_python_callback(
        select_file,
        select_function,
        callback_kind="selection",
    )

    jobs_to_consider = _resolve_resubmit_jobs(
        collection,
        normalized_filter,
        target_job_names=target_job_names,
    )
    warnings: List[str] = []
    if not refresh_result.ok:
        warnings.append(f"Could not refresh from SLURM ({refresh_result.error}); using saved states.")
    generation_context: Optional[Dict[str, Any]] = None
    resubmit_generator: Optional[JobGenerator] = None
    generation_meta = collection.generation if isinstance(collection.generation, dict) else {}
    source = generation_meta.get("source") or {}
    if regenerate is None and not (source.get("kind") == "python" or generation_meta.get("template_path")):
        resolved_regenerate = False
        warnings.append("No generation metadata; resubmitting the existing scripts (--no-regenerate).")
    if resolved_regenerate and source.get("kind") == "python":
        project_root = Path(config.project_root)
        definition = load_definition(
            project_root / str(source.get("path")),
            name=source.get("collection"),
            project_root=project_root,
        )
        if template is not None:
            definition.template, definition.command = template, None
        resubmit_generator = DefinitionGenerator(definition, config=config)
        generation_context = {
            "scripts_dir": resubmit_generator.scripts_dir,
            "logs_dir": resubmit_generator.logs_dir,
        }
    elif resolved_regenerate:
        generation_context = resolve_generation_context(
            collection,
            template_override=template,
        )
        resubmit_generator = JobGenerator(
            template_path=generation_context["template_path"],
            parameters={"mode": "list", "values": []},
            slurm_defaults=generation_context["slurm_defaults"],
            slurm_logic_file=generation_context["slurm_logic_file"],
            slurm_logic_function=generation_context["slurm_logic_function"],
            job_name_pattern=generation_context["job_name_pattern"],
            logs_dir=generation_context["logs_dir"],
            config=config,
        )

    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for job in jobs_to_consider:
        latest_attempt = job["attempts"][-1]
        callback_context = {
            "job_name": job["job_name"],
            "script_path": latest_attempt.get("script_path"),
            "original_job_id": latest_attempt.get("job_id"),
            "collection_name": collection.name,
            "collection_job": job,
            "submission_group": group_name,
            "static_extra_params": static_extra_params.copy(),
        }

        reason = None
        if select_callback is not None:
            decision = select_callback(callback_context.copy())
            if isinstance(decision, bool):
                include_job = decision
            elif (
                isinstance(decision, tuple)
                and len(decision) == 2
                and isinstance(decision[0], bool)
            ):
                include_job = decision[0]
                reason = "" if decision[1] is None else str(decision[1])
            else:
                raise ValueError(
                    "selection callback must return bool or (bool, reason)"
                )
            if not include_job:
                skipped.append({"job_name": job["job_name"], "reason": reason})
                continue

        dynamic_extra_params: Dict[str, Any] = {}
        if extra_params_callback is not None:
            callback_result = extra_params_callback(callback_context.copy())
            if callback_result is None:
                callback_result = {}
            if not isinstance(callback_result, dict):
                raise ValueError("extra params callback must return a dict")
            dynamic_extra_params = dict(callback_result)

        resolved_extra_params = dict(dynamic_extra_params)
        resolved_extra_params.update(static_extra_params)

        attempt_script_path = Path(str(latest_attempt.get("script_path") or ""))
        attempt_job_name = job["job_name"]
        effective_params = dict(job.get("parameters", {}) or {})
        effective_params.update(resolved_extra_params)

        if resolved_regenerate:
            resubmit_count = max(len(job["attempts"]) - 1, 0) + 1
            attempt_job_name = f"{job['job_name']}.resubmit-{resubmit_count}"
            attempt_script_path = generation_context["scripts_dir"] / f"{attempt_job_name}.job"

        items.append(
            {
                "job": job,
                "job_name": job["job_name"],
                "original_job_id": latest_attempt.get("job_id"),
                "resolved_extra_params": resolved_extra_params,
                "regenerated": resolved_regenerate,
                "attempt_job_name": attempt_job_name,
                "attempt_script_path": attempt_script_path,
                "effective_params": effective_params,
            }
        )

    review_items = []
    distinct_extra = {repr(sorted(item["resolved_extra_params"].items())) for item in items}
    shared_extra = items[0]["resolved_extra_params"] if items and len(distinct_extra) == 1 else None
    for item in items[:10]:
        line = f"{item['job_name']} (was {item['original_job_id']}, {item['job'] and _latest_state(item['job'])})"
        if item["resolved_extra_params"] and shared_extra is None:
            line += f" extra params: {item['resolved_extra_params']}"
        review_items.append(line)
    if len(items) > 10:
        review_items.append(f"... and {len(items) - 10} more")
    if skipped:
        review_items.extend(
            f"skip {item['job_name']}{': ' + item['reason'] if item.get('reason') else ''}"
            for item in skipped[:5]
        )

    review = format_review(
        "Resubmit plan",
        [
            f"Collection: {collection.name}",
            f"Target scope: {normalized_filter}",
            f"Regenerate scripts: {'yes' if resolved_regenerate else 'no'}",
            f"Submission group: {group_name}",
            f"Jobs to resubmit: {len(items)}",
            *([f"Extra params: {', '.join(f'{k}={v}' for k, v in shared_extra.items())}"] if shared_extra else []),
        ] + ([f"Warnings: {len(warnings)}"] if warnings else []),
        review_items,
    )
    return ResubmitPlan(
        collection=collection,
        submission_group=group_name,
        regenerate=resolved_regenerate,
        items=items,
        skipped=skipped,
        warnings=warnings,
        resubmit_generator=resubmit_generator,
        generation_context=generation_context,
        review=review,
    )


def execute_resubmit_collection(
    *,
    manager: CollectionManager,
    plan: ResubmitPlan,
    dry_run: bool,
) -> Dict[str, Any]:
    resubmitted = 0
    results = []
    recorder = _SubmissionRecorder(manager, plan.collection)
    try:
        _resubmit_items(manager, plan, dry_run, results, recorder)
    finally:
        recorder.close()
    resubmitted = sum(1 for result in results if result["success"])
    return {
        "resubmitted_count": resubmitted,
        "dry_run": dry_run,
        "results": results,
        "skipped": plan.skipped,
    }


def _resubmit_items(manager, plan, dry_run, results, recorder) -> None:
    for item in plan.items:
        attempt_script_path = item["attempt_script_path"]
        if item["regenerated"]:
            assert plan.resubmit_generator is not None
            plan.resubmit_generator.generate_one(
                output_dir=plan.generation_context["scripts_dir"],
                params=item["effective_params"],
                job_name=item["attempt_job_name"],
                dry_run=dry_run,
            )

        if dry_run and item["regenerated"]:
            # The regenerated script is not written in a dry run, so there is nothing to check.
            success, job_id, message = True, None, f"[dry-run] would write and submit {attempt_script_path}"
        else:
            success, job_id, message = submit_job(attempt_script_path, dry_run=dry_run)
        results.append(
            {
                "job_name": item["job_name"],
                "success": success,
                "job_id": job_id,
                "message": message,
            }
        )
        if success and not dry_run:
            output_path = None
            if job_id is not None:
                output_path = resolve_job_output_path(
                    attempt_script_path,
                    str(job_id),
                    job_name=item["attempt_job_name"],
                    jobs_dir=manager.config.get_path("jobs_dir"),
                    config=manager.config,
                )
            attempt_parameters = item["effective_params"] if item["regenerated"] else item["job"].get("parameters", {})
            recorder.record(
                {
                    "kind": "resubmit",
                    "job_name": item["job_name"],
                    "job_id": job_id,
                    "output_path": str(output_path) if output_path else None,
                    "extra_params": item["resolved_extra_params"],
                    "submission_group": plan.submission_group,
                    "attempt_job_name": item["attempt_job_name"],
                    "script_path": str(attempt_script_path),
                    "attempt_parameters": attempt_parameters,
                    "regenerated": item["regenerated"],
                }
            )
