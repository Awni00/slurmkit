"""
Attempts-based job collections for organizing and tracking SLURM jobs.

Collections are stored as YAML files with a v2 schema. Each tracked job keeps
stable metadata plus an ordered list of attempts, where the first attempt is
the primary/generated submission and later attempts are regenerated or reused
resubmissions.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Union

import yaml

from slurmkit.config import Config, get_config
from slurmkit.slurm import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_UNKNOWN,
    SlurmCommandError,
    SlurmUnavailableError,
    classify_state,
    current_cluster_name,
    get_canonical_sacct_states,
    resolve_job_output_path,
)
from slurmkit.utils.time import now_iso, parse_ts, seconds_between, sort_key, to_iso

try:  # libyaml bindings are ~5x faster for large collections
    _YamlLoader = yaml.CSafeLoader
    _YamlDumper = yaml.CSafeDumper
except AttributeError:  # pragma: no cover - depends on how PyYAML was built
    _YamlLoader = yaml.SafeLoader
    _YamlDumper = yaml.SafeDumper


COLLECTION_SCHEMA_VERSION = 2

JOB_STATE_PENDING = STATE_PENDING
JOB_STATE_RUNNING = STATE_RUNNING
JOB_STATE_COMPLETED = STATE_COMPLETED
JOB_STATE_FAILED = STATE_FAILED
JOB_STATE_UNKNOWN = STATE_UNKNOWN
JOB_STATE_NOT_SUBMITTED = "not_submitted"

_COLLECTION_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _now_iso() -> str:
    return now_iso()


def _run_git_command(args: List[str]) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value if value else None


@lru_cache(maxsize=1)
def _get_git_metadata() -> Dict[str, Optional[str]]:
    return {
        "git_branch": _run_git_command(["rev-parse", "--abbrev-ref", "HEAD"]),
        "git_commit_id": _run_git_command(["rev-parse", "HEAD"]),
    }


def _string_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _invalid_collection_id(value: Any, reason: str) -> ValueError:
    return ValueError(f"Invalid collection ID {value!r}: {reason}")


def normalize_collection_id(value: Any) -> str:
    text = "" if value is None else str(value)
    if not text:
        raise _invalid_collection_id(value, "value cannot be empty")
    if text != text.strip():
        raise _invalid_collection_id(value, "leading or trailing whitespace is not allowed")
    if any(char.isspace() for char in text):
        raise _invalid_collection_id(value, "whitespace is not allowed")
    if "\\" in text:
        raise _invalid_collection_id(value, "backslashes are not allowed; use '/' separators")
    if text.startswith("/"):
        raise _invalid_collection_id(value, "absolute paths are not allowed")
    if text.startswith("."):
        if text in {".", ".."} or text.startswith("./") or text.startswith("../"):
            raise _invalid_collection_id(value, "'.' and '..' path segments are not allowed")
    if text.endswith("/"):
        raise _invalid_collection_id(value, "trailing '/' is not allowed")

    segments = text.split("/")
    if any(segment == "" for segment in segments):
        raise _invalid_collection_id(value, "empty path segments are not allowed")

    for segment in segments:
        if segment in {".", ".."}:
            raise _invalid_collection_id(value, "'.' and '..' path segments are not allowed")
        if not _COLLECTION_SEGMENT_RE.fullmatch(segment):
            raise _invalid_collection_id(
                value,
                "segments must contain only letters, numbers, '.', '_', or '-'",
            )

    return "/".join(segments)


def collection_id_to_relative_path(name: Any) -> Path:
    canonical_name = normalize_collection_id(name)
    segments = canonical_name.split("/")
    return Path(*segments[:-1], f"{segments[-1]}.yaml")


def collection_id_from_relative_path(path: Union[str, Path]) -> str:
    relative_path = Path(path)
    if relative_path.is_absolute():
        raise _invalid_collection_id(path, "collection paths must be relative to the collections directory")
    if relative_path.suffix != ".yaml":
        raise _invalid_collection_id(path, "collection files must use the .yaml suffix")
    parts = list(relative_path.parts)
    if not parts:
        raise _invalid_collection_id(path, "collection path cannot be empty")
    parts[-1] = Path(parts[-1]).stem
    return normalize_collection_id("/".join(parts))


class Collection:
    """A collection of related SLURM jobs stored in an attempts-based schema."""

    def __init__(
        self,
        name: str,
        description: str = "",
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        cluster: Optional[str] = None,
        parameters: Optional[Dict[str, Any]] = None,
        jobs: Optional[List[Dict[str, Any]]] = None,
        generation: Optional[Dict[str, Any]] = None,
        notifications: Optional[Dict[str, Any]] = None,
        version: int = COLLECTION_SCHEMA_VERSION,
    ):
        self.version = version
        self.name = name
        self.description = description
        self.cluster = cluster or current_cluster_name() or socket.gethostname()
        now = _now_iso()
        self.created_at = created_at or now
        self.updated_at = updated_at or now
        self.parameters = dict(parameters or {})
        self.generation = dict(generation or {})
        self.notifications = dict(notifications or {})
        # Top-level keys this version does not model (kept on save).
        self.extra: Dict[str, Any] = {}
        self._jobs: List[Dict[str, Any]] = [
            self._normalize_job(job)
            for job in (jobs or [])
        ]

    @property
    def jobs(self) -> List[Dict[str, Any]]:
        return self._jobs

    def _touch(self) -> None:
        self.updated_at = _now_iso()

    def _normalize_state(self, state: Optional[str]) -> str:
        return classify_state(state)

    def _new_attempt(
        self,
        *,
        kind: str,
        job_id: Optional[str] = None,
        state: Optional[str] = None,
        hostname: Optional[str] = None,
        submitted_at: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        script_path: Optional[Union[str, Path]] = None,
        output_path: Optional[Union[str, Path]] = None,
        submission_group: Optional[str] = None,
        attempt_job_name: Optional[str] = None,
        parameters: Optional[Dict[str, Any]] = None,
        extra_params: Optional[Dict[str, Any]] = None,
        regenerated: Optional[bool] = None,
        raw_state: Optional[Dict[str, Any]] = None,
        cluster: Optional[str] = None,
        stamp: bool = True,
    ) -> Dict[str, Any]:
        # Provenance (host, cluster, git) is stamped only on attempts created
        # here and now; attempts loaded from disk keep exactly what they had.
        git_metadata = _get_git_metadata() if stamp else {"git_branch": None, "git_commit_id": None}
        if stamp:
            hostname = _string_or_none(hostname) or socket.gethostname()
            cluster = _string_or_none(cluster) or current_cluster_name()
        return {
            "kind": kind,
            "job_id": _string_or_none(job_id),
            # Canonical operational state used by all filtering/summaries.
            "state": _string_or_none(state),
            "hostname": _string_or_none(hostname),
            "cluster": _string_or_none(cluster),
            "submitted_at": _string_or_none(submitted_at),
            "started_at": _string_or_none(started_at),
            "completed_at": _string_or_none(completed_at),
            "script_path": str(script_path) if script_path else None,
            "output_path": str(output_path) if output_path else None,
            "submission_group": _string_or_none(submission_group),
            "job_name": _string_or_none(attempt_job_name),
            "parameters": dict(parameters or {}),
            "extra_params": dict(extra_params or {}),
            "regenerated": regenerated,
            # raw_state is diagnostics-only metadata; deepcopy avoids sharing mutable
            # nested structures across attempts/callers.
            "raw_state": deepcopy(raw_state) if raw_state is not None else None,
            "git_branch": git_metadata["git_branch"],
            "git_commit_id": git_metadata["git_commit_id"],
        }

    def _normalize_attempt(self, raw_attempt: Dict[str, Any], *, default_kind: str) -> Dict[str, Any]:
        attempt = self._new_attempt(
            kind=str(raw_attempt.get("kind") or default_kind),
            job_id=raw_attempt.get("job_id"),
            state=raw_attempt.get("state"),
            hostname=raw_attempt.get("hostname"),
            submitted_at=raw_attempt.get("submitted_at"),
            started_at=raw_attempt.get("started_at"),
            completed_at=raw_attempt.get("completed_at"),
            script_path=raw_attempt.get("script_path"),
            output_path=raw_attempt.get("output_path"),
            submission_group=raw_attempt.get("submission_group"),
            attempt_job_name=raw_attempt.get("job_name"),
            parameters=raw_attempt.get("parameters"),
            extra_params=raw_attempt.get("extra_params"),
            regenerated=raw_attempt.get("regenerated"),
            raw_state=raw_attempt.get("raw_state"),
            cluster=raw_attempt.get("cluster"),
            stamp=False,
        )
        attempt["git_branch"] = raw_attempt.get("git_branch")
        attempt["git_commit_id"] = raw_attempt.get("git_commit_id")
        # Keep any extra keys written by newer slurmkit versions or by users.
        for key, value in raw_attempt.items():
            attempt.setdefault(key, value)
        return attempt

    def _normalize_job(self, raw_job: Dict[str, Any]) -> Dict[str, Any]:
        attempts = raw_job.get("attempts") or []
        if not isinstance(attempts, list) or not attempts:
            raise ValueError("Collection jobs must define a non-empty 'attempts' list.")

        normalized_attempts = []
        for index, raw_attempt in enumerate(attempts):
            if not isinstance(raw_attempt, dict):
                raise ValueError("Collection attempt entries must be mappings.")
            normalized_attempts.append(
                self._normalize_attempt(
                    raw_attempt,
                    default_kind="primary" if index == 0 else "resubmission",
                )
            )

        job = {
            "job_name": str(raw_job.get("job_name") or normalized_attempts[0].get("job_name") or "unnamed"),
            "parameters": dict(raw_job.get("parameters") or normalized_attempts[0].get("parameters") or {}),
            "attempts": normalized_attempts,
        }
        for key, value in raw_job.items():
            job.setdefault(key, value)
        return job

    def primary_attempt(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return job["attempts"][0]

    def latest_attempt(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return job["attempts"][-1]

    def add_job(
        self,
        job_name: str,
        script_path: Optional[Union[str, Path]] = None,
        output_path: Optional[Union[str, Path]] = None,
        job_id: Optional[str] = None,
        state: Optional[str] = None,
        parameters: Optional[Dict[str, Any]] = None,
        hostname: Optional[str] = None,
        submitted_at: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        job = {
            "job_name": job_name,
            "parameters": dict(parameters or {}),
            "attempts": [
                self._new_attempt(
                    kind="primary",
                    job_id=job_id,
                    state=state,
                    hostname=hostname,
                    submitted_at=submitted_at,
                    started_at=started_at,
                    completed_at=completed_at,
                    script_path=script_path,
                    output_path=output_path,
                    attempt_job_name=job_name,
                    parameters=parameters,
                    regenerated=False,
                )
            ],
        }
        self._jobs.append(job)
        self._touch()
        return job

    def get_job(self, job_name: str) -> Optional[Dict[str, Any]]:
        for job in self._jobs:
            if job["job_name"] == job_name:
                return job
        return None

    def get_job_by_id(self, job_id: str) -> Optional[Dict[str, Any]]:
        for job in self._jobs:
            for attempt in job.get("attempts", []):
                if attempt.get("job_id") == job_id:
                    return job
        return None

    def update_job(
        self,
        job_name: str,
        job_id: Optional[str] = None,
        state: Optional[str] = None,
        output_path: Optional[Union[str, Path]] = None,
        submitted_at: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        **kwargs: Any,
    ) -> bool:
        job = self.get_job(job_name)
        if job is None:
            return False
        attempt = self.primary_attempt(job)
        if job_id is not None:
            attempt["job_id"] = _string_or_none(job_id)
        if state is not None:
            attempt["state"] = _string_or_none(state)
        if output_path is not None:
            attempt["output_path"] = str(output_path)
        if submitted_at is not None:
            attempt["submitted_at"] = _string_or_none(submitted_at)
        if started_at is not None:
            attempt["started_at"] = _string_or_none(started_at)
        if completed_at is not None:
            attempt["completed_at"] = _string_or_none(completed_at)
        for key, value in kwargs.items():
            attempt[key] = value
        self._touch()
        return True

    def add_resubmission(
        self,
        job_name: str,
        job_id: str,
        output_path: Optional[Union[str, Path]] = None,
        extra_params: Optional[Dict[str, Any]] = None,
        submission_group: Optional[str] = None,
        hostname: Optional[str] = None,
        attempt_job_name: Optional[str] = None,
        attempt_script_path: Optional[Union[str, Path]] = None,
        attempt_parameters: Optional[Dict[str, Any]] = None,
        regenerated: Optional[bool] = None,
        state: Optional[str] = "PENDING",
    ) -> bool:
        job = self.get_job(job_name)
        if job is None:
            return False
        attempt = self._new_attempt(
            kind="resubmission",
            job_id=job_id,
            state=state,
            hostname=hostname,
            submitted_at=_now_iso(),
            output_path=output_path,
            submission_group=submission_group,
            attempt_job_name=attempt_job_name or job_name,
            script_path=attempt_script_path,
            parameters=attempt_parameters,
            extra_params=extra_params,
            regenerated=regenerated,
        )
        job["attempts"].append(attempt)
        self._touch()
        return True

    def remove_job(self, job_name: str) -> bool:
        for index, job in enumerate(self._jobs):
            if job["job_name"] == job_name:
                del self._jobs[index]
                self._touch()
                return True
        return False

    def _normalize_attempt_mode(self, attempt_mode: str) -> str:
        normalized = str(attempt_mode).strip().lower()
        if normalized not in {"primary", "latest"}:
            raise ValueError("attempt_mode must be 'primary' or 'latest'")
        return normalized

    def _normalize_submission_group(self, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text if text else None

    def _effective_attempt_for_job(
        self,
        job: Dict[str, Any],
        *,
        attempt_mode: str = "primary",
        submission_group: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        attempt_mode = self._normalize_attempt_mode(attempt_mode)
        group = self._normalize_submission_group(submission_group)
        attempts = job["attempts"]

        if group is not None:
            matched: List[tuple[int, Dict[str, Any]]] = []
            for index, attempt in enumerate(attempts[1:], start=1):
                if self._normalize_submission_group(attempt.get("submission_group")) == group:
                    matched.append((index, attempt))
            if not matched:
                return None
            attempt_index, attempt = matched[-1]
            return {
                "attempt": attempt,
                "attempt_index": attempt_index,
                "attempt_label": f"resubmission #{attempt_index}",
                "is_primary": False,
                "submission_group": self._normalize_submission_group(attempt.get("submission_group")),
            }

        if attempt_mode == "latest":
            attempt_index = len(attempts) - 1
            attempt = attempts[-1]
            return {
                "attempt": attempt,
                "attempt_index": attempt_index,
                "attempt_label": "primary" if attempt_index == 0 else f"resubmission #{attempt_index}",
                "is_primary": attempt_index == 0,
                "submission_group": self._normalize_submission_group(attempt.get("submission_group")),
            }

        attempt = attempts[0]
        return {
            "attempt": attempt,
            "attempt_index": 0,
            "attempt_label": "primary",
            "is_primary": True,
            "submission_group": None,
        }

    def get_effective_jobs(
        self,
        attempt_mode: str = "primary",
        submission_group: Optional[str] = None,
        state: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        state_filter = None if state is None else str(state).strip().lower()
        if state_filter == "all":
            state_filter = None
        if state_filter is not None and state_filter not in {
            JOB_STATE_PENDING,
            JOB_STATE_RUNNING,
            JOB_STATE_COMPLETED,
            JOB_STATE_FAILED,
            JOB_STATE_UNKNOWN,
            JOB_STATE_NOT_SUBMITTED,
        }:
            raise ValueError(
                "state must be one of pending, running, completed, failed, unknown, not_submitted"
            )

        rows: List[Dict[str, Any]] = []
        for job in self._jobs:
            resolved = self._effective_attempt_for_job(
                job,
                attempt_mode=attempt_mode,
                submission_group=submission_group,
            )
            if resolved is None:
                continue

            primary = self.primary_attempt(job)
            effective = resolved["attempt"]
            effective_state = self._normalize_state(effective.get("state"))
            if state_filter == JOB_STATE_NOT_SUBMITTED:
                if effective.get("job_id") is not None:
                    continue
            elif state_filter is not None and (
                effective_state != state_filter or effective.get("job_id") is None
            ):
                continue

            history = [
                f"{str(attempt.get('job_id') or 'N/A')}({str(attempt.get('state') or 'N/A')})"
                for attempt in job["attempts"]
            ]

            rows.append(
                {
                    "job_name": job["job_name"],
                    "parameters": dict(job.get("parameters", {}) or {}),
                    "attempts_count": len(job["attempts"]),
                    "resubmissions_count": max(len(job["attempts"]) - 1, 0),
                    "primary_job_id": primary.get("job_id"),
                    "primary_state_raw": primary.get("state"),
                    "primary_state": self._normalize_state(primary.get("state")),
                    "primary_hostname": primary.get("hostname"),
                    "effective_job_id": effective.get("job_id"),
                    "effective_state_raw": effective.get("state"),
                    "effective_raw_state": effective.get("raw_state"),
                    "effective_state": effective_state,
                    "effective_hostname": effective.get("hostname"),
                    "effective_submitted_at": effective.get("submitted_at"),
                    "effective_started_at": effective.get("started_at"),
                    "effective_completed_at": effective.get("completed_at"),
                    "effective_script_path": effective.get("script_path"),
                    "effective_output_path": effective.get("output_path"),
                    "effective_is_primary": resolved["is_primary"],
                    "effective_attempt_index": resolved["attempt_index"],
                    "effective_attempt_label": resolved["attempt_label"],
                    "effective_submission_group": resolved["submission_group"],
                    "attempt_history": history,
                    "job": job,
                }
            )
        return rows

    def get_effective_summary(
        self,
        attempt_mode: str = "primary",
        submission_group: Optional[str] = None,
    ) -> Dict[str, int]:
        rows = self.get_effective_jobs(
            attempt_mode=attempt_mode,
            submission_group=submission_group,
        )
        summary = {
            "total": len(rows),
            "pending": 0,
            "running": 0,
            "completed": 0,
            "failed": 0,
            "unknown": 0,
            "not_submitted": 0,
        }
        for row in rows:
            if row.get("effective_job_id") is None:
                summary["not_submitted"] += 1
                continue
            state = row.get("effective_state", JOB_STATE_UNKNOWN)
            summary[state] = summary.get(state, 0) + 1
        return summary

    def get_summary(self) -> Dict[str, int]:
        return self.get_effective_summary(attempt_mode="primary")

    def _get_analysis_rows(
        self,
        attempt_mode: str = "primary",
        submission_group: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rows = self.get_effective_jobs(
            attempt_mode=attempt_mode,
            submission_group=submission_group,
        )
        return [
            {
                "job_name": row["job_name"],
                "state": row.get("effective_state", JOB_STATE_UNKNOWN),
                "parameters": row.get("parameters", {}) or {},
            }
            for row in rows
        ]

    def _format_param_value(self, value: Any) -> str:
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, sort_keys=True)
        return str(value)

    def analyze_status_by_params(
        self,
        attempt_mode: str = "primary",
        submission_group: Optional[str] = None,
        min_support: int = 3,
        selected_params: Optional[List[str]] = None,
        top_k: int = 10,
    ) -> Dict[str, Any]:
        if min_support < 1:
            raise ValueError("min_support must be >= 1")
        if top_k < 1:
            raise ValueError("top_k must be >= 1")

        effective_mode = "latest" if self._normalize_submission_group(submission_group) else self._normalize_attempt_mode(attempt_mode)
        rows = self._get_analysis_rows(
            attempt_mode=effective_mode,
            submission_group=submission_group,
        )

        summary_counts = {
            JOB_STATE_COMPLETED: 0,
            JOB_STATE_FAILED: 0,
            JOB_STATE_RUNNING: 0,
            JOB_STATE_PENDING: 0,
            JOB_STATE_UNKNOWN: 0,
        }
        for row in rows:
            summary_counts[row["state"]] = summary_counts.get(row["state"], 0) + 1

        total_jobs = len(rows)
        summary_rates = {
            state: (count / total_jobs) if total_jobs > 0 else 0.0
            for state, count in summary_counts.items()
        }

        available_params = sorted({
            key
            for row in rows
            for key in row.get("parameters", {}).keys()
        })
        if selected_params:
            params_to_analyze = list(dict.fromkeys(selected_params))
            skipped_params = [name for name in params_to_analyze if name not in available_params]
        else:
            params_to_analyze = available_params
            skipped_params = []

        parameter_results = []
        all_value_entries = []
        for param in params_to_analyze:
            grouped: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                params = row.get("parameters", {})
                if param not in params:
                    continue
                value_key = self._format_param_value(params[param])
                if value_key not in grouped:
                    grouped[value_key] = {
                        "value": value_key,
                        "n": 0,
                        "counts": {
                            JOB_STATE_COMPLETED: 0,
                            JOB_STATE_FAILED: 0,
                            JOB_STATE_RUNNING: 0,
                            JOB_STATE_PENDING: 0,
                            JOB_STATE_UNKNOWN: 0,
                        },
                    }
                grouped[value_key]["n"] += 1
                grouped[value_key]["counts"][row["state"]] += 1

            if not grouped:
                continue

            values = []
            for value_key, data in grouped.items():
                count = data["n"]
                failure_rate = data["counts"][JOB_STATE_FAILED] / count
                completion_rate = data["counts"][JOB_STATE_COMPLETED] / count
                entry = {
                    "value": value_key,
                    "n": count,
                    "counts": data["counts"],
                    "rates": {
                        "failure_rate": failure_rate,
                        "completion_rate": completion_rate,
                    },
                    "low_sample": count < min_support,
                }
                values.append(entry)
                all_value_entries.append({"param": param, **entry})

            values.sort(key=lambda item: (-item["rates"]["failure_rate"], -item["n"], item["value"]))
            parameter_results.append({"param": param, "values": values})

        eligible = [entry for entry in all_value_entries if entry["n"] >= min_support]
        top_risky = sorted(
            eligible,
            key=lambda item: (-item["rates"]["failure_rate"], -item["n"], item["param"], item["value"]),
        )[:top_k]
        top_stable = sorted(
            eligible,
            key=lambda item: (-item["rates"]["completion_rate"], -item["n"], item["param"], item["value"]),
        )[:top_k]

        return {
            "summary": {
                "total_jobs": total_jobs,
                "counts": summary_counts,
                "rates": summary_rates,
            },
            "parameters": parameter_results,
            "top_risky_values": top_risky,
            "top_stable_values": top_stable,
            "metadata": {
                "min_support": min_support,
                "attempt_mode": effective_mode,
                "submission_group": self._normalize_submission_group(submission_group),
                "selected_params": selected_params or [],
                "skipped_params": skipped_params,
            },
        }

    def _refreshable_attempts(self) -> List[tuple]:
        """(job, attempt) pairs whose job ID belongs to the cluster we can query."""
        here = current_cluster_name()
        pairs = []
        for job in self._jobs:
            for attempt in job["attempts"]:
                if not attempt.get("job_id"):
                    continue
                cluster = attempt.get("cluster")
                if here and cluster and cluster != here:
                    continue  # ran on another cluster; its ID means nothing here
                pairs.append((job, attempt))
        return pairs

    def refresh_states(self) -> int:
        """Update attempt states from sacct. Returns the number of state changes.

        Raises:
            SlurmCommandError / SlurmUnavailableError when sacct cannot be queried.
        """
        pairs = self._refreshable_attempts()
        if not pairs:
            return 0

        # Only attempts SLURM has not settled yet need sacct, which keeps
        # refreshes of large finished collections cheap (see _is_settled).
        pending_pairs = [(job, attempt) for job, attempt in pairs if not _is_settled(attempt)]
        queried_ids = {str(attempt["job_id"]) for _job, attempt in pending_pairs}
        info_map = get_canonical_sacct_states(sorted(queried_ids)) if queried_ids else {}
        updated = 0
        changed = False
        config = get_config()
        jobs_dir = config.get_path("jobs_dir")
        for job, attempt in pairs:
            job_id_text = str(attempt["job_id"])
            if not attempt.get("output_path") and attempt.get("script_path"):
                output_path = resolve_job_output_path(
                    attempt["script_path"],
                    job_id_text,
                    job_name=attempt.get("job_name") or job.get("job_name"),
                    jobs_dir=jobs_dir,
                    config=config,
                )
                if output_path is not None:
                    attempt["output_path"] = str(output_path)
                    changed = True
            info = info_map.get(job_id_text)
            if info is None:
                if job_id_text not in queried_ids:
                    continue
                # sacct answered (it raises otherwise) and has no record of the
                # job, e.g. purged from accounting.
                if _done_marker_proves_completion(job, attempt, Path(config.project_root)):
                    attempt["state"] = "COMPLETED"
                    attempt["raw_state"] = {"resolution": {"canonical_state": "COMPLETED", "rule": "done_file"}}
                    updated += 1
                    changed = True
                elif classify_state(attempt.get("state")) in {JOB_STATE_COMPLETED, JOB_STATE_FAILED} and attempt.get("completed_at"):
                    # Keep the stored outcome and stop asking about it.
                    attempt["raw_state"] = {
                        "resolution": {"canonical_state": attempt.get("state"), "rule": "no_sacct_record"}
                    }
                    changed = True
                continue
            new_state = info.get("state")
            if _resolution_rule(attempt) in _PROVISIONAL_RULES and not _sacct_overrides_provisional(attempt, info):
                # The job's own EXIT trap recorded its outcome and sacct still shows
                # the run that trap belonged to: sacct has not caught up yet.
                continue
            if attempt.get("state") != new_state:
                attempt["state"] = new_state
                updated += 1
                changed = True
            raw_state = info.get("raw_state")
            if attempt.get("raw_state") != raw_state:
                attempt["raw_state"] = raw_state
                changed = True
            for field, key in (("started_at", "start"), ("completed_at", "end")):
                value = to_iso(info.get(key))  # sacct times are naive local time
                if value and attempt.get(field) != value:
                    attempt[field] = value
                    changed = True
            if classify_state(new_state) in {JOB_STATE_RUNNING, JOB_STATE_PENDING} and attempt.get("completed_at"):
                attempt["completed_at"] = None  # running again (requeued): the old end time no longer applies
                changed = True

        if changed:
            self._touch()
        return updated

    def apply_submission(self, entry: Dict[str, Any]) -> bool:
        """Record one accepted sbatch submission (idempotent by SLURM job id).

        ``entry`` is a journal record: kind ("submit" or "resubmit"), job_name,
        job_id and optional output_path, script_path, submitted_at, extra_params,
        submission_group, attempt_job_name, attempt_parameters, regenerated,
        hostname, cluster. Returns True when the collection changed.
        """
        job = self.get_job(str(entry.get("job_name")))
        job_id = _string_or_none(entry.get("job_id"))
        if job is None or job_id is None:
            return False
        if any(str(attempt.get("job_id")) == job_id for attempt in job["attempts"]):
            return False
        primary = job["attempts"][0]
        if entry.get("kind") == "submit" and primary.get("job_id") is None:
            primary.update(
                job_id=job_id,
                state="PENDING",  # sbatch accepted it; the next refresh has the real state
                submitted_at=entry.get("submitted_at") or _now_iso(),
                hostname=entry.get("hostname"),
                cluster=entry.get("cluster"),
            )
            if entry.get("output_path"):
                primary["output_path"] = str(entry["output_path"])
            self._touch()
            return True
        self.add_resubmission(
            str(entry["job_name"]),
            job_id=job_id,
            output_path=entry.get("output_path"),
            extra_params=entry.get("extra_params"),
            submission_group=entry.get("submission_group"),
            hostname=entry.get("hostname"),
            attempt_job_name=entry.get("attempt_job_name") or str(entry["job_name"]),
            attempt_script_path=entry.get("script_path"),
            attempt_parameters=entry.get("attempt_parameters") or job.get("parameters", {}),
            regenerated=entry.get("regenerated"),
        )
        attempt = job["attempts"][-1]
        if entry.get("submitted_at"):
            attempt["submitted_at"] = entry["submitted_at"]
        if entry.get("cluster"):
            attempt["cluster"] = entry["cluster"]
        return True

    _STATE_FIELDS = ("state", "raw_state", "started_at", "completed_at", "output_path")

    def merge_states_from(self, other: "Collection") -> None:
        """Copy SLURM-derived fields from ``other`` onto matching attempts (by job ID)."""
        by_id = {
            str(attempt["job_id"]): attempt
            for job in other.jobs
            for attempt in job["attempts"]
            if attempt.get("job_id")
        }
        changed = False
        for job in self._jobs:
            for attempt in job["attempts"]:
                source = by_id.get(str(attempt.get("job_id")))
                if source is None:
                    continue
                for field in self._STATE_FIELDS:
                    if source.get(field) is not None and attempt.get(field) != source.get(field):
                        attempt[field] = source[field]
                        changed = True
        if changed:
            self._touch()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": COLLECTION_SCHEMA_VERSION,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cluster": self.cluster,
            "parameters": self.parameters,
            "generation": self.generation,
            "notifications": self.notifications,
            **self.extra,
            "jobs": self._jobs,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Collection":
        version = int(data.get("version", 0) or 0)
        if version != COLLECTION_SCHEMA_VERSION:
            raise ValueError(
                f"Collection schema version {version or 'unknown'} is unsupported. "
                "Run `slurmkit migrate` to upgrade local collections."
            )
        collection = cls(
            name=str(data.get("name", "unnamed")),
            description=str(data.get("description", "")),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            cluster=data.get("cluster"),
            parameters=data.get("parameters"),
            jobs=data.get("jobs"),
            generation=data.get("generation"),
            notifications=data.get("notifications"),
            version=version,
        )
        # Never stamp this machine's hostname onto a collection loaded from disk.
        collection.cluster = _string_or_none(data.get("cluster"))
        for key, value in data.items():
            if key not in collection.to_dict():
                collection.extra[key] = value
        return collection

    def __len__(self) -> int:
        return len(self._jobs)

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        return iter(self._jobs)

    def __repr__(self) -> str:
        return f"Collection(name={self.name!r}, jobs={len(self._jobs)})"


# States SLURM may requeue a job from: never treat them as final.
_REQUEUE_STATES = {"PREEMPTED", "NODE_FAIL"}
# Outcomes recorded by slurmkit itself (a job's EXIT trap) that sacct must confirm.
_PROVISIONAL_RULES = {"trigger_exit_code"}


def _resolution_rule(attempt: Dict[str, Any]) -> Optional[str]:
    raw = attempt.get("raw_state")
    if isinstance(raw, dict) and isinstance(raw.get("resolution"), dict):
        return raw["resolution"].get("rule")
    return None


# A preempted or node-failed job that has not come back within this long is
# not going to be requeued; stop asking sacct about it.
_REQUEUE_WINDOW_SECONDS = 7 * 86400


def _is_settled(attempt: Dict[str, Any]) -> bool:
    """True when SLURM has confirmed a final state, so sacct need not be asked again."""
    state = str(attempt.get("state") or "").upper().split(" ")[0]
    if classify_state(state) not in {JOB_STATE_COMPLETED, JOB_STATE_FAILED}:
        return False
    if not attempt.get("completed_at"):
        return False
    rule = _resolution_rule(attempt)
    if rule is None or rule in _PROVISIONAL_RULES:
        return False
    if state in _REQUEUE_STATES and rule != "no_sacct_record":
        age = seconds_between(attempt.get("completed_at"))
        return age is not None and age > _REQUEUE_WINDOW_SECONDS
    return True


def _sacct_overrides_provisional(attempt: Dict[str, Any], info: Dict[str, Any]) -> bool:
    """Whether sacct's answer replaces an outcome recorded by the job's own EXIT trap.

    A final state always does (it may refine FAILED into TIMEOUT). PENDING means
    the job was requeued. RUNNING counts only for a run that started after the
    trap fired (a requeue); otherwise sacct simply has not caught up yet.
    """
    category = classify_state(info.get("state"))
    if category in {JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_PENDING}:
        return True
    if category == JOB_STATE_RUNNING:
        started = parse_ts(info.get("start"))
        recorded = parse_ts(attempt.get("completed_at"))
        return started is not None and recorded is not None and started > recorded
    return False


def _done_marker_proves_completion(job: Dict[str, Any], attempt: Dict[str, Any], project_root: Path) -> bool:
    """A done_when file counts only for the latest attempt, if written after it was submitted."""
    if attempt is not job["attempts"][-1] or not job.get("done_path"):
        return False
    if classify_state(attempt.get("state")) in {JOB_STATE_COMPLETED, JOB_STATE_FAILED}:
        return False
    marker = project_root / str(job["done_path"])
    try:
        written = marker.stat().st_mtime
    except OSError:
        return False
    submitted = parse_ts(attempt.get("submitted_at"))
    return submitted is not None and written >= submitted.timestamp()


def attempt_is_stale(job: Dict[str, Any]) -> bool:
    """True when the job's latest submitted attempt ran with parameters other than the job's current ones.

    Extra params added at resubmit time are not counted as a difference.
    """
    latest = job["attempts"][-1]
    if not latest.get("job_id"):
        return False
    extra = latest.get("extra_params") or {}
    ran_with = {key: value for key, value in (latest.get("parameters") or {}).items() if key not in extra}
    return ran_with != dict(job.get("parameters") or {})


class CollectionNotFoundError(FileNotFoundError):
    """Raised when a collection name does not exist (message includes a suggestion)."""

    def __init__(self, name: str, suggestion: Optional[str] = None):
        message = f"Collection '{name}' not found."
        if suggestion:
            message += f" Did you mean '{suggestion}'?"
        message += " Run `slurmkit collections list` to see all collections."
        super().__init__(message)
        self.name = name
        self.suggestion = suggestion


@dataclass
class RefreshResult:
    """Outcome of refreshing one collection from SLURM."""

    updated: int = 0
    error: Optional[str] = None
    unavailable: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None


def refresh_collection(collection: "Collection") -> RefreshResult:
    """Refresh states from sacct, turning SLURM errors into a result instead of raising."""
    try:
        return RefreshResult(updated=collection.refresh_states())
    except SlurmUnavailableError as exc:
        return RefreshResult(error=str(exc), unavailable=True)
    except SlurmCommandError as exc:
        return RefreshResult(error=str(exc))


@dataclass
class _JournalReplay:
    changed: bool = False
    files: List[tuple] = field(default_factory=list)  # (path, size, mtime_ns, missing entries)


class SubmissionJournal:
    """One submitting process's journal file, locked for as long as it is open.

    ``append`` returns False (instead of raising) when the file cannot be
    written, so a full disk never costs a job ID that sbatch already accepted.
    """

    def __init__(self, directory: Path):
        host = re.sub(r"[^A-Za-z0-9_-]", "_", socket.gethostname())
        self.path = directory / f"{host}.{os.getpid()}.{uuid.uuid4().hex[:8]}.jsonl"
        self._fd: Optional[int] = None
        self.error: Optional[str] = None

    def append(self, entry: Dict[str, Any]) -> bool:
        try:
            if self._fd is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # unique file: never contended
            os.write(self._fd, (json.dumps(entry, default=str) + "\n").encode("utf-8"))
            os.fsync(self._fd)
            return True
        except OSError as exc:
            self.error = str(exc)
            return False

    def clear(self) -> None:
        """Forget entries that are now saved in the collection file."""
        if self._fd is not None:
            try:
                os.ftruncate(self._fd, 0)
                os.fsync(self._fd)
            except OSError:
                pass

    def close(self, *, remove: bool) -> None:
        if self._fd is None:
            return
        if remove:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        os.close(self._fd)  # releases the lock
        self._fd = None


_LOCK_REGISTRY_GUARD = threading.Lock()
_HELD_LOCKS: Dict[str, Dict[str, int]] = {}


class CollectionLockTimeout(TimeoutError):
    """Another slurmkit process held a collection lock for too long."""


def _acquire_flock(fd: int, *, timeout: Optional[float], name: str) -> None:
    if timeout is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    import time

    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise CollectionLockTimeout(
                    f"Collection '{name}' is locked by another slurmkit process; gave up after {timeout:g}s."
                ) from None
            time.sleep(0.05)


def _snapshot(collection: "Collection") -> str:
    return json.dumps(collection.to_dict(), sort_keys=True, default=str)


@dataclass
class JobIdMatch:
    """Match payload for a tracked SLURM job ID lookup."""

    collection_name: str
    collection: Collection
    job: Dict[str, Any]


@dataclass
class JobIdResolution:
    """Resolution output for a tracked SLURM job ID lookup."""

    job_id: str
    matches: List[JobIdMatch]
    warnings: List[str]


class CollectionManager:
    """Load, save, and organize v2 collections."""

    def __init__(
        self,
        collections_dir: Optional[Union[str, Path]] = None,
        config: Optional[Config] = None,
    ):
        explicit_config = config is not None
        if config is None:
            config = get_config()
        self.config = config
        if collections_dir is not None:
            self.collections_dir = Path(collections_dir)
        else:
            self.collections_dir = config.collections_dir
        if explicit_config or collections_dir is None:
            self.collection_locks_dir = config.collection_locks_dir
        else:
            self.collection_locks_dir = self.collections_dir.parent / "locks" / "collections"

    def _ensure_dir(self) -> None:
        self.collections_dir.mkdir(parents=True, exist_ok=True)

    def normalize_name(self, name: Any) -> str:
        return normalize_collection_id(name)

    def get_collection_path(self, name: Any) -> Path:
        relative_path = collection_id_to_relative_path(name)
        path = self.collections_dir / relative_path
        collections_root = self.collections_dir.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        try:
            resolved_path.relative_to(collections_root)
        except ValueError as exc:
            raise _invalid_collection_id(name, "resolved path escapes the collections directory") from exc
        return path

    def exists(self, name: str) -> bool:
        return self.get_collection_path(name).exists()

    def _not_found(self, name: str) -> CollectionNotFoundError:
        import difflib

        matches = difflib.get_close_matches(name, self.list_collections(), n=1, cutoff=0.5)
        return CollectionNotFoundError(name, matches[0] if matches else None)

    def _get_collection_lock_path(self, name: Any) -> Path:
        relative_path = collection_id_to_relative_path(name).with_suffix(".lock")
        path = self.collection_locks_dir / relative_path
        locks_root = self.collection_locks_dir.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        try:
            resolved_path.relative_to(locks_root)
        except ValueError as exc:
            raise _invalid_collection_id(name, "resolved lock path escapes the collection locks directory") from exc
        return path

    @contextmanager
    def lock(self, name: Any, *, timeout: Optional[float] = None) -> Iterator[None]:
        """Hold the collection's exclusive lock (re-entrant within this process).

        Every read-modify-write of a collection goes through this lock, so
        concurrent slurmkit processes (a refresh, a job's notify trap, a
        submit) never overwrite each other's updates.
        """
        lock_path = self._get_collection_lock_path(name)
        key = str(lock_path.resolve(strict=False))
        with _LOCK_REGISTRY_GUARD:
            held = _HELD_LOCKS.get(key)
            if held is not None and held["thread"] == threading.get_ident():
                held["depth"] += 1
                reentered = True
            else:
                reentered = False
        if reentered:
            try:
                yield
            finally:
                with _LOCK_REGISTRY_GUARD:
                    _HELD_LOCKS[key]["depth"] -= 1
            return

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            _acquire_flock(fd, timeout=timeout, name=self.normalize_name(name))
            with _LOCK_REGISTRY_GUARD:
                _HELD_LOCKS[key] = {"depth": 1, "thread": threading.get_ident()}
            try:
                yield
            finally:
                with _LOCK_REGISTRY_GUARD:
                    _HELD_LOCKS.pop(key, None)
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # Backwards-compatible private alias.
    _collection_lock = lock

    @contextmanager
    def transaction(
        self,
        name: str,
        *,
        create: bool = False,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Iterator[Collection]:
        """Lock, load, yield the collection, then save it if it changed.

        Use this for every read-modify-write::

            with manager.transaction("exp1") as collection:
                collection.refresh_states()
        """
        canonical_name = self.normalize_name(name)
        with self.lock(canonical_name, timeout=timeout):
            if self.exists(canonical_name):
                collection = self.load(canonical_name)
            elif create:
                collection = Collection(name=canonical_name, description=description)
            else:
                raise self._not_found(canonical_name)
            replay = getattr(collection, "_journal_replay", None) or _JournalReplay()
            # Entries replayed by load() are a change to save, not a reason to rewrite every time.
            before = None if replay.changed else _snapshot(collection)
            yield collection
            if not self.exists(canonical_name) or before is None or _snapshot(collection) != before:
                self.save(collection)
            # Every replayed entry is now in the saved file (or was already).
            self._prune_journals(replay)

    def load(self, name: str) -> Collection:
        canonical_name = self.normalize_name(name)
        path = self.get_collection_path(canonical_name)
        if not path.exists():
            raise self._not_found(canonical_name)
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.load(handle, Loader=_YamlLoader) or {}
        collection = Collection.from_dict(data)
        collection.name = canonical_name
        collection._journal_replay = self._replay_journals(collection)
        return collection

    # -- submission journal --------------------------------------------------
    # Every job ID sbatch accepts is first appended (and fsync'd) to the
    # submitting process's own journal file, which it keeps locked while it
    # runs. Loads replay all journals of the collection idempotently; a
    # transaction removes a journal once its entries are saved and no process
    # holds its lock (this works across login nodes wherever locking works).
    # Layout: .slurmkit/journal/<collection id>/<host>.<pid>.<random>.jsonl

    @property
    def journal_dir(self) -> Path:
        return self.collections_dir.parent / "journal"

    def _journal_dir_for(self, name: str) -> Path:
        return self.journal_dir / collection_id_to_relative_path(name).with_suffix("")

    def _journal_glob(self, name: str) -> List[Path]:
        directory = self._journal_dir_for(name)
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.glob("*.jsonl") if path.is_file())

    def journal_writer(self, name: str) -> "SubmissionJournal":
        return SubmissionJournal(self._journal_dir_for(self.normalize_name(name)))

    def _replay_journals(self, collection: Collection) -> "_JournalReplay":
        replay = _JournalReplay()
        entries: List[Dict[str, Any]] = []
        for path in self._journal_glob(collection.name):
            try:
                stat_before = path.stat()
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            missing = 0
            for line in lines:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue  # a torn last line from a killed writer
                if collection.get_job(str(entry.get("job_name"))) is None:
                    missing += 1  # keep the file: its entry belongs to no job here
                    continue
                entries.append(entry)
            replay.files.append((path, stat_before.st_size, stat_before.st_mtime_ns, missing))
        # Attempts must be added in the order they were submitted, across all writers.
        for entry in sorted(entries, key=lambda item: sort_key(item.get("submitted_at"))):
            replay.changed = collection.apply_submission(entry) or replay.changed
        return replay

    def _prune_journals(self, replay: "_JournalReplay") -> None:
        """Remove replayed journals whose writer is gone and that did not grow since."""
        for path, size, mtime_ns, missing in replay.files:
            if missing:
                continue
            try:
                fd = os.open(str(path), os.O_RDWR)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue  # its writer is still running and will clean up
                stat_now = os.fstat(fd)
                if stat_now.st_size != size or stat_now.st_mtime_ns != mtime_ns:
                    continue  # new entries arrived after the replay
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            finally:
                os.close(fd)

    def _delete_journals(self, name: str) -> None:
        for path in self._journal_glob(name):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        try:
            self._journal_dir_for(name).rmdir()
        except OSError:
            pass

    def save(self, collection: Collection) -> Path:
        self._ensure_dir()
        collection.name = self.normalize_name(collection.name)
        path = self.get_collection_path(collection.name)
        path.parent.mkdir(parents=True, exist_ok=True)

        with self.lock(collection.name):
            self._atomic_write_collection(path, collection)
        return path

    def _atomic_write_collection(self, path: Path, collection: Collection) -> None:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
        fd: Optional[int] = None
        tmp_path: Optional[Path] = None
        try:
            fd, raw_tmp_path = tempfile.mkstemp(
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(raw_tmp_path)
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                yaml.dump(
                    collection.to_dict(),
                    handle,
                    Dumper=_YamlDumper,
                    default_flow_style=False,
                    sort_keys=False,
                    allow_unicode=True,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
            try:
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
            except OSError:
                dir_fd = None
            if dir_fd is not None:
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            if fd is not None:
                os.close(fd)
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except FileNotFoundError:
                    pass

    def create(
        self,
        name: str,
        description: str = "",
        parameters: Optional[Dict[str, Any]] = None,
        overwrite: bool = False,
    ) -> Collection:
        canonical_name = self.normalize_name(name)
        if self.exists(canonical_name) and not overwrite:
            raise FileExistsError(
                f"Collection already exists: {canonical_name}. Use overwrite=True to replace."
            )
        collection = Collection(
            name=canonical_name,
            description=description,
            parameters=parameters,
        )
        self.save(collection)
        return collection

    def get_or_create(
        self,
        name: str,
        description: str = "",
        parameters: Optional[Dict[str, Any]] = None,
    ) -> Collection:
        canonical_name = self.normalize_name(name)
        if self.exists(canonical_name):
            return self.load(canonical_name)
        return self.create(canonical_name, description, parameters)

    def _prune_empty_parent_dirs(self, directory: Path) -> None:
        current = directory
        while current != self.collections_dir:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def delete(self, name: str) -> bool:
        path = self.get_collection_path(name)
        if path.exists():
            path.unlink()
            self._prune_empty_parent_dirs(path.parent)
            self._delete_journals(self.normalize_name(name))
            return True
        return False

    def list_collections(self) -> List[str]:
        if not self.collections_dir.exists():
            return []
        names: List[str] = []
        for path in sorted(self.collections_dir.rglob("*.yaml")):
            if not path.is_file():
                continue
            try:
                names.append(collection_id_from_relative_path(path.relative_to(self.collections_dir)))
            except ValueError:
                continue
        return names

    def resolve_job_id(
        self,
        job_id: str,
        *,
        collection_name: Optional[str] = None,
    ) -> JobIdResolution:
        """Resolve one tracked SLURM job ID to matching collection/job records."""
        normalized_job_id = str(job_id).strip()
        warnings: List[str] = []
        matches: List[JobIdMatch] = []

        if not normalized_job_id:
            return JobIdResolution(job_id=normalized_job_id, matches=matches, warnings=warnings)

        if collection_name is not None:
            names = [collection_name]
        else:
            names = self.list_collections()

        for name in names:
            if collection_name is not None and not self.exists(name):
                warnings.append(f"Collection '{name}' was not found.")
                continue
            try:
                collection = self.load(name)
            except Exception as exc:
                warnings.append(f"Failed to load collection '{name}': {exc}")
                continue
            job = collection.get_job_by_id(normalized_job_id)
            if job is None:
                continue
            matches.append(
                JobIdMatch(
                    collection_name=name,
                    collection=collection,
                    job=job,
                )
            )

        return JobIdResolution(job_id=normalized_job_id, matches=matches, warnings=warnings)

    def list_collections_with_summary(self, attempt_mode: str = "primary") -> List[Dict[str, Any]]:
        rows = []
        for name in self.list_collections():
            try:
                collection = self.load(name)
            except Exception:
                continue
            rows.append(
                {
                    "name": name,
                    "description": collection.description,
                    "cluster": collection.cluster,
                    "created_at": collection.created_at,
                    "updated_at": collection.updated_at,
                    **collection.get_effective_summary(attempt_mode=attempt_mode),
                }
            )
        return rows

    def __repr__(self) -> str:
        return f"CollectionManager(collections_dir={self.collections_dir})"


def get_collection_manager(
    collections_dir: Optional[Union[str, Path]] = None,
    config: Optional[Config] = None,
) -> CollectionManager:
    return CollectionManager(collections_dir=collections_dir, config=config)
