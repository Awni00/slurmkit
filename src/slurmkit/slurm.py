"""
SLURM utilities for interacting with the SLURM job scheduler.

This module provides functions for:
- Querying job status via sacct
- Querying pending/running jobs via squeue
- Finding job output files
- Submitting jobs via sbatch
- Canceling jobs via scancel
- Parsing SLURM command outputs

These utilities wrap SLURM CLI commands and parse their outputs into
Python data structures for easy manipulation.
"""

from __future__ import annotations

import getpass
import os
import re
import shlex
import subprocess
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from slurmkit.config import Config, get_config


# =============================================================================
# Constants
# =============================================================================

CANONICAL_SACCT_FIELDS = [
    "JobID",
    "State",
    "ExitCode",
    "DerivedExitCode",
    "Reason",
    "Start",
    "End",
]

# All available sacct fields for reference (commonly used ones):
# Time: Elapsed, Start, End, Submit, Timelimit, CPUTime, TotalCPU, ElapsedRaw
# Resources: AllocCPUS, AllocNodes, ReqMem, MaxRSS, NCPUS, NNodes, ReqCPUS
# Status: State, ExitCode, DerivedExitCode, Reason
# Identity: JobName, User, Account, Partition, QOS
# Other: NodeList, WorkDir, Comment, Cluster

# Raw SLURM states grouped into slurmkit's five canonical categories.
COMPLETED_STATES = {"COMPLETED"}
FAILED_STATES = {
    "FAILED",
    "CANCELLED",
    "TIMEOUT",
    "NODE_FAIL",
    "PREEMPTED",
    "OUT_OF_MEMORY",
    "DEADLINE",
    "BOOT_FAIL",
}
RUNNING_STATES = {"RUNNING", "COMPLETING", "CONFIGURING", "STAGE_OUT", "SIGNALING"}
PENDING_STATES = {"PENDING", "REQUEUED", "SUSPENDED", "REQUEUE_HOLD", "REQUEUE_FED", "RESIZING"}

# Terminal parent states that are more specific than the CANCELLED that SLURM
# records on the .batch step when it kills a job (time limit, node failure, ...).
_PARENT_OVERRIDES_CANCELLED = {"TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY", "DEADLINE", "BOOT_FAIL", "PREEMPTED"}

STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_UNKNOWN = "unknown"
CANONICAL_STATES = (STATE_PENDING, STATE_RUNNING, STATE_COMPLETED, STATE_FAILED, STATE_UNKNOWN)

DEFAULT_COMMAND_TIMEOUT = 60


class SlurmCommandError(RuntimeError):
    """A SLURM command could not be run or did not finish in time."""

    def __init__(self, message: str, *, command: Optional[List[str]] = None):
        super().__init__(message)
        self.command = command


class SlurmUnavailableError(SlurmCommandError):
    """A SLURM binary (sacct, squeue, sbatch, ...) is not installed or not on PATH."""


def classify_state(state: Optional[str]) -> str:
    """Map a raw SLURM state (e.g. 'TIMEOUT', 'CANCELLED by 123') to a canonical category."""
    if state is None:
        return STATE_UNKNOWN
    text = str(state).strip().upper()
    if not text:
        return STATE_UNKNOWN
    token = text.split()[0].rstrip("+")
    if token in COMPLETED_STATES:
        return STATE_COMPLETED
    if token in FAILED_STATES:
        return STATE_FAILED
    if token in RUNNING_STATES:
        return STATE_RUNNING
    if token in PENDING_STATES:
        return STATE_PENDING
    return STATE_UNKNOWN
_UNKNOWN_SACCT_VALUES = {"", "UNKNOWN", "N/A", "(NULL)"}


# =============================================================================
# Command Execution
# =============================================================================

@lru_cache(maxsize=None)
def _detect_cluster_name() -> Optional[str]:
    env_value = os.environ.get("SLURM_CLUSTER_NAME", "").strip()
    if env_value:
        return env_value
    try:
        result = run_command(["scontrol", "show", "config"], timeout=10)
    except SlurmCommandError:
        return None
    match = re.search(r"^\s*ClusterName\s*=\s*(\S+)", result.stdout or "", re.MULTILINE)
    return match.group(1) if match else None


def current_cluster_name(config: Optional[Config] = None) -> Optional[str]:
    """Name of the SLURM cluster this process talks to (None if unknown).

    Order: config ``slurm.cluster_name``, ``$SLURM_CLUSTER_NAME``, then
    ``scontrol show config``. Login-node hostnames are deliberately not used,
    since one cluster usually has several login nodes.
    """
    try:
        configured = (config or get_config()).get("slurm.cluster_name")
    except Exception:
        configured = None
    if configured:
        return str(configured).strip() or None
    return _detect_cluster_name()


def _command_timeout() -> Optional[float]:
    try:
        value = get_config().get("slurm.command_timeout", DEFAULT_COMMAND_TIMEOUT)
    except Exception:
        value = DEFAULT_COMMAND_TIMEOUT
    if value in (None, 0, "0"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(DEFAULT_COMMAND_TIMEOUT)


def run_command(
    cmd: List[str],
    check: bool = False,
    capture_output: bool = True,
    timeout: Optional[float] = None,
    cwd: Optional[Union[str, Path]] = None,
) -> subprocess.CompletedProcess:
    """
    Run a SLURM command and return the result.

    Args:
        cmd: Command and arguments as a list.
        check: If True, raise CalledProcessError on non-zero exit.
        capture_output: If True, capture stdout and stderr.
        timeout: Seconds before giving up (default: config ``slurm.command_timeout``, 60).
        cwd: Working directory for the command.

    Raises:
        SlurmUnavailableError: the binary is not installed.
        SlurmCommandError: the command timed out.
    """
    effective_timeout = _command_timeout() if timeout is None else timeout
    try:
        return subprocess.run(
            cmd,
            check=check,
            capture_output=capture_output,
            text=True,
            timeout=effective_timeout,
            cwd=str(cwd) if cwd is not None else None,
        )
    except FileNotFoundError as exc:
        raise SlurmUnavailableError(
            f"'{cmd[0]}' not found. Is SLURM installed and on PATH?",
            command=cmd,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SlurmCommandError(
            f"'{cmd[0]}' did not respond within {effective_timeout:g}s.",
            command=cmd,
        ) from exc


# =============================================================================
# sacct Functions
# =============================================================================

def _is_known_sacct_value(value: Optional[str]) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    return bool(text) and text.upper() not in _UNKNOWN_SACCT_VALUES


def _normalize_sacct_state_token(state: Optional[str]) -> str:
    """Normalize a raw sacct state string to a base uppercase state token."""
    if not _is_known_sacct_value(state):
        return "UNKNOWN"

    # sacct can emit decorated tokens like "COMPLETED+" and phrases such as
    # "CANCELLED by 1234". Canonical logic operates on the base state token.
    text = str(state).strip().upper()
    token = text.split()[0].rstrip("+")
    match = re.match(r"^[A-Z_]+", token)
    if match:
        token = match.group(0)
    return token or "UNKNOWN"


def _parse_exit_code_nonzero(value: Optional[str]) -> Optional[bool]:
    """Parse an ExitCode/DerivedExitCode value and return True when non-zero."""
    if not _is_known_sacct_value(value):
        return None
    text = str(value).strip()
    match = re.match(r"^(-?\d+):(-?\d+)$", text)
    if not match:
        return None
    status = int(match.group(1))
    signal = int(match.group(2))
    return not (status == 0 and signal == 0)


def _reason_indicates_preemption(reason: str) -> bool:
    text = reason.lower()
    return any(fragment in text for fragment in ("preempt", "preemption", "qos preempt"))


def _reason_indicates_timeout(reason: str) -> bool:
    text = reason.lower()
    return any(fragment in text for fragment in ("time limit", "timelimit", "deadline", "timeout"))


def _query_sacct_rows(
    job_ids: Union[str, List[str]],
    fields: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """
    Query sacct and return all matching rows including step rows.

    Unlike get_sacct_info(), this helper does not filter out dot-suffixed job
    step records such as `.batch` and `.extern`.
    """
    if isinstance(job_ids, str):
        job_ids = [job_ids]

    normalized_job_ids = [str(job_id).strip() for job_id in job_ids if str(job_id).strip()]
    if not normalized_job_ids:
        return []

    if fields is None:
        fields = CANONICAL_SACCT_FIELDS.copy()

    if "JobID" not in fields:
        fields = ["JobID"] + list(fields)

    cmd = [
        "sacct",
        "-j", ",".join(normalized_job_ids),
        f"--format={','.join(fields)}",
        "--parsable2",
        "--noheader",
    ]

    result = run_command(cmd)
    if getattr(result, "returncode", 0) != 0:
        detail = (getattr(result, "stderr", "") or result.stdout or "").strip().splitlines()
        raise SlurmCommandError(
            f"sacct failed (exit {result.returncode}): {detail[-1] if detail else 'no output'}",
            command=cmd,
        )
    rows: List[Dict[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.strip().split("|")
        if len(parts) < len(fields):
            continue
        rows.append({field: parts[i] for i, field in enumerate(fields)})
    return rows


def _row_preference_key(row: Dict[str, str], index: int) -> Tuple[int, str, int, str, int]:
    # Deterministic tie-break for duplicate rows:
    # 1) known End, 2) later End, 3) known Start, 4) later Start, 5) latest row.
    end_value = str(row.get("End", "") or "").strip()
    start_value = str(row.get("Start", "") or "").strip()
    return (
        1 if _is_known_sacct_value(end_value) else 0,
        end_value if _is_known_sacct_value(end_value) else "",
        1 if _is_known_sacct_value(start_value) else 0,
        start_value if _is_known_sacct_value(start_value) else "",
        index,
    )


def _pick_preferred_row(rows: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """Pick a deterministic representative row across duplicate sacct records."""
    if not rows:
        return None
    best_index = max(range(len(rows)), key=lambda index: _row_preference_key(rows[index], index))
    return rows[best_index]


def _row_to_raw_state_entry(row: Optional[Dict[str, str]]) -> Optional[Dict[str, Optional[str]]]:
    if row is None:
        return None
    return {
        "job_id": row.get("JobID"),
        "state_raw": row.get("State"),
        "state_base": _normalize_sacct_state_token(row.get("State")),
        "exit_code": row.get("ExitCode"),
        "derived_exit_code": row.get("DerivedExitCode"),
        "reason": row.get("Reason"),
        "start": row.get("Start"),
        "end": row.get("End"),
    }


def _resolve_terminal_state(
    row: Optional[Dict[str, str]],
    parent_row: Optional[Dict[str, str]],
) -> Tuple[str, str]:
    if row is None:
        return "UNKNOWN", "no_terminal_row"

    base_state = _normalize_sacct_state_token(row.get("State"))
    parent_base = _normalize_sacct_state_token(parent_row.get("State")) if parent_row else "UNKNOWN"

    reason_parts = [str(row.get("Reason") or "")]
    if parent_row is not None:
        reason_parts.append(str(parent_row.get("Reason") or ""))
    merged_reason = " ".join(part for part in reason_parts if part).strip()

    if base_state == "COMPLETED":
        # Script-level truth for COMPLETED depends on exit status, not token alone.
        # Prefer ExitCode, then fallback to DerivedExitCode when ExitCode is missing.
        exit_nonzero = _parse_exit_code_nonzero(row.get("ExitCode"))
        if exit_nonzero is None:
            exit_nonzero = _parse_exit_code_nonzero(row.get("DerivedExitCode"))
        if exit_nonzero is False:
            return "COMPLETED", "completed_exit_zero"
        if exit_nonzero is True:
            return "FAILED", "completed_nonzero_exit"
        return "UNKNOWN", "completed_exit_unknown"

    if base_state in FAILED_STATES and base_state != "CANCELLED":
        return base_state, f"terminal_{base_state.lower()}"

    if base_state == "CANCELLED":
        # CANCELLED is ambiguous: when SLURM kills a job for its time limit (or a
        # node failure, OOM, ...) the .batch step says CANCELLED while the parent
        # row carries the real cause.
        if parent_base in _PARENT_OVERRIDES_CANCELLED:
            return parent_base, f"cancelled_parent_{parent_base.lower()}"
        if _reason_indicates_preemption(merged_reason):
            return "PREEMPTED", "cancelled_preempted"
        if _reason_indicates_timeout(merged_reason):
            return "TIMEOUT", "cancelled_timeout"
        return "CANCELLED", "cancelled"

    return "UNKNOWN", f"terminal_unknown_{base_state.lower()}"


def _select_time_value(
    field: str,
    preferred_row: Optional[Dict[str, str]],
    parent_row: Optional[Dict[str, str]],
    batch_row: Optional[Dict[str, str]],
    all_rows: List[Dict[str, str]],
) -> Optional[str]:
    ordered = [preferred_row, parent_row, batch_row, *all_rows]
    for row in ordered:
        if row is None:
            continue
        value = row.get(field)
        if _is_known_sacct_value(value):
            return str(value).strip()
    return None


def _resolve_canonical_state_for_rows(parent_job_id: str, rows: List[Dict[str, str]]) -> Dict[str, Any]:
    parent_rows: List[Dict[str, str]] = []
    batch_rows: List[Dict[str, str]] = []
    extern_rows: List[Dict[str, str]] = []
    other_rows: List[Dict[str, str]] = []
    live_rows: List[Dict[str, str]] = []
    queue_rows: List[Dict[str, str]] = []

    batch_job_id = f"{parent_job_id}.batch"
    extern_job_id = f"{parent_job_id}.extern"

    for row in rows:
        job_id = str(row.get("JobID") or "").strip()
        if job_id == parent_job_id:
            parent_rows.append(row)
        elif job_id == batch_job_id:
            batch_rows.append(row)
        elif job_id == extern_job_id:
            extern_rows.append(row)
        else:
            other_rows.append(row)

        base_state = _normalize_sacct_state_token(row.get("State"))
        if base_state in RUNNING_STATES:
            live_rows.append(row)
        elif base_state in PENDING_STATES:
            queue_rows.append(row)

    parent_row = _pick_preferred_row(parent_rows)
    batch_row = _pick_preferred_row(batch_rows)
    extern_row = _pick_preferred_row(extern_rows)

    resolution_row: Optional[Dict[str, str]] = None
    resolution_used_row = "none"

    # Canonical precedence:
    # 1) live rows override everything,
    # 2) queue rows override terminal rows,
    # 3) terminal resolution prefers .batch over parent.
    if live_rows:
        resolution_row = _pick_preferred_row(live_rows)
        canonical_state = "RUNNING"
        resolution_rule = "live_state_present"
        resolution_used_row = "live"
    elif queue_rows:
        resolution_row = _pick_preferred_row(queue_rows)
        canonical_state = "PENDING"
        resolution_rule = "queue_state_present"
        resolution_used_row = "queue"
    elif batch_row is not None:
        resolution_row = batch_row
        canonical_state, rule_detail = _resolve_terminal_state(batch_row, parent_row)
        resolution_rule = f"batch_{rule_detail}"
        resolution_used_row = "batch"
    elif parent_row is not None:
        resolution_row = parent_row
        canonical_state, rule_detail = _resolve_terminal_state(parent_row, parent_row)
        resolution_rule = f"parent_{rule_detail}"
        resolution_used_row = "parent"
    elif other_rows:
        resolution_row = _pick_preferred_row(other_rows)
        canonical_state, rule_detail = _resolve_terminal_state(resolution_row, parent_row)
        resolution_rule = f"other_{rule_detail}"
        resolution_used_row = "other"
    else:
        canonical_state = "UNKNOWN"
        resolution_rule = "no_rows"

    start_value = _select_time_value("Start", resolution_row, parent_row, batch_row, rows)
    end_value = _select_time_value("End", resolution_row, parent_row, batch_row, rows)

    return {
        "state": canonical_state,
        "start": start_value,
        "end": end_value,
        "raw_state": {
            "rows": {
                "parent": _row_to_raw_state_entry(parent_row),
                "batch": _row_to_raw_state_entry(batch_row),
                "extern": _row_to_raw_state_entry(extern_row),
            },
            "resolution": {
                "canonical_state": canonical_state,
                "rule": resolution_rule,
                "used_row": resolution_used_row,
            },
        },
    }


def get_canonical_sacct_states(job_ids: Union[str, List[str]]) -> Dict[str, Dict[str, Any]]:
    """
    Query sacct full rows and resolve canonical state per parent SLURM job ID.

    Canonical resolution order:
    1) Any RUNNING/COMPLETING row => RUNNING
    2) Else any PENDING/REQUEUED/SUSPENDED row => PENDING
    3) Else terminal mapping using `.batch` first, then parent fallback
    """
    # This function is the full-row state resolver used by collections refresh.
    # It intentionally does not replace get_sacct_info() legacy behavior.
    if isinstance(job_ids, str):
        job_ids = [job_ids]

    requested = [str(job_id).strip() for job_id in job_ids if str(job_id).strip()]
    if not requested:
        return {}

    rows = _query_sacct_rows(requested, fields=CANONICAL_SACCT_FIELDS.copy())
    grouped: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        row_job_id = str(row.get("JobID") or "").strip()
        if not row_job_id:
            continue
        parent_job_id = row_job_id.split(".", 1)[0]
        grouped.setdefault(parent_job_id, []).append(row)

    resolved: Dict[str, Dict[str, Any]] = {}
    for requested_job_id in requested:
        parent_job_id = requested_job_id.split(".", 1)[0]
        if parent_job_id in resolved:
            continue
        parent_rows = grouped.get(parent_job_id, [])
        if not parent_rows:
            continue
        resolved[parent_job_id] = _resolve_canonical_state_for_rows(parent_job_id, parent_rows)
    return resolved


# =============================================================================
# squeue Functions
# =============================================================================

def parse_slurm_duration_to_seconds(value: Optional[str]) -> Optional[int]:
    """
    Parse a SLURM duration string into total seconds.

    Supports formats:
    - "MM:SS"
    - "HH:MM:SS"
    - "D-HH:MM:SS"

    Returns None when parsing fails or value is unknown.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.upper() in {"N/A", "UNKNOWN", "UNLIMITED", "INFINITE", "NOT_SET"}:
        return None

    days = 0
    time_part = text
    if "-" in text:
        day_part, time_part = text.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return None

    parts = time_part.split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = int(parts[0]), int(parts[1]), int(parts[2])
        elif len(parts) == 2:
            hours = 0
            minutes, seconds = int(parts[0]), int(parts[1])
        else:
            return None
    except ValueError:
        return None

    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return total if total >= 0 else None


def get_active_queue_timing(
    job_ids: Optional[List[str]] = None,
    user: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Query active queue timing fields for pending/running jobs.

    Uses:
    squeue --states=PENDING,RUNNING --format=%i|%T|%S|%l|%L --noheader

    Returns a map keyed by job_id with machine-friendly values:
    - job_id
    - state_raw
    - estimated_start_at
    - time_limit_seconds
    - time_left_seconds
    """
    normalized_ids = [
        str(job_id).strip()
        for job_id in (job_ids or [])
        if str(job_id).strip()
    ]
    cmd = [
        "squeue",
        "--states=PENDING,RUNNING",
        "--format=%i|%T|%S|%l|%L",
        "--noheader",
    ]
    if normalized_ids:
        cmd.extend(["-j", ",".join(normalized_ids)])
    elif user:
        cmd.extend(["-u", user])
    else:
        cmd.append("--me")

    result = run_command(cmd)

    timing_map: Dict[str, Dict[str, Any]] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.strip().split("|")
        if len(parts) < 5:
            continue
        job_id_raw, state_raw, start_time_raw, time_limit_raw, time_left_raw = parts[:5]
        job_id = str(job_id_raw).strip()
        if not job_id:
            continue

        estimated_start_at: Optional[str] = None
        start_time_text = str(start_time_raw).strip()
        if start_time_text and start_time_text not in {"N/A", "Unknown", "UNKNOWN"}:
            try:
                parsed_start = datetime.strptime(start_time_text, "%Y-%m-%dT%H:%M:%S")
                estimated_start_at = parsed_start.isoformat(timespec="seconds")
            except ValueError:
                estimated_start_at = None

        timing_map[job_id] = {
            "job_id": job_id,
            "state_raw": str(state_raw).strip() or None,
            "estimated_start_at": estimated_start_at,
            "time_limit_seconds": parse_slurm_duration_to_seconds(time_limit_raw),
            "time_left_seconds": parse_slurm_duration_to_seconds(time_left_raw),
        }
    return timing_map


# =============================================================================
# Job Output Files
# =============================================================================

_TOKEN_RE = re.compile(r"%(\d*)([%A-Za-z])")


def _expand_slurm_filename_tokens(pattern: str, *, job_id: str, job_name: Optional[str]) -> Optional[str]:
    """Expand SLURM filename tokens (%j, %x, %A, %a, %u, %4j, ...).

    Returns None when the pattern uses a token whose value is not known after
    the fact (e.g. %N node name, %t task id).
    """
    array_job_id = job_id
    array_task_id: Optional[str] = None
    if "_" in job_id:
        array_job_id, array_task_id = job_id.split("_", 1)

    values = {
        "j": job_id,
        "J": job_id,
        "A": array_job_id,
        "a": array_task_id,
        "x": job_name,
        "u": getpass.getuser(),
    }
    unknown = False

    def _sub(match: "re.Match[str]") -> str:
        nonlocal unknown
        width, token = match.group(1), match.group(2)
        if token == "%":
            return "%"
        value = values.get(token)
        if value is None:
            unknown = True
            return ""
        text = str(value)
        if width and text.isdigit():
            text = text.zfill(int(width))
        return text

    expanded = _TOKEN_RE.sub(_sub, pattern)
    return None if unknown else expanded


def _extract_output_directive(script_path: Path, *, long: str = "--output", short: str = "-o") -> Optional[str]:
    """Return the ``#SBATCH --output``/``-o`` (or --error/-e) value of a job script, if any."""
    try:
        lines = script_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("#SBATCH"):
            continue
        directive = stripped[len("#SBATCH"):].strip()
        if not directive:
            continue
        if directive.startswith(f"{long}="):
            return directive.split("=", 1)[1].strip().strip("'\"")
        if directive.startswith(short) and len(directive) > 2 and not directive[2].isspace():
            return directive[2:].strip().strip("'\"")
        try:
            parts = shlex.split(directive)
        except ValueError:
            parts = directive.split()
        for index, part in enumerate(parts):
            if part in {long, short} and index + 1 < len(parts):
                return parts[index + 1].strip().strip("'\"")
    return None


def _output_pattern_regex(pattern: str, *, job_id: str, job_name: Optional[str]) -> "re.Pattern[str]":
    """Compile an ``output_patterns`` entry ("{job_name}.{job_id}.out") into an anchored regex."""
    regex = ""
    for piece in re.split(r"(\{job_name\}|\{job_id\}|\*)", pattern):
        if piece == "{job_id}":
            regex += re.escape(job_id)
        elif piece == "{job_name}":
            regex += re.escape(job_name) if job_name else r".+?"
        elif piece == "*":
            regex += r"[^/]*"
        else:
            regex += re.escape(piece)
    return re.compile(f"^{regex}$")


def find_job_output(
    job_id: str,
    jobs_dir: Optional[Path] = None,
    config: Optional[Config] = None,
    *,
    job_name: Optional[str] = None,
) -> List[Path]:
    """
    Find output files for a job ID under ``jobs_dir`` using ``output_patterns``.

    The job ID must match as a whole token, so ``123`` never matches
    ``train.41234.out``. Results are sorted newest first.
    """
    if config is None:
        config = get_config()
    if jobs_dir is None:
        jobs_dir = config.get_path("jobs_dir")
    if jobs_dir is None or not Path(jobs_dir).exists():
        return []

    job_id = str(job_id).strip()
    if not job_id:
        return []
    regexes = [
        _output_pattern_regex(pattern, job_id=job_id, job_name=job_name)
        for pattern in config.get_output_patterns()
    ]
    matches = []
    for candidate in Path(jobs_dir).rglob(f"*{job_id}*"):
        if not candidate.is_file():
            continue
        if any(regex.match(candidate.name) for regex in regexes):
            matches.append(candidate)
    matches.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return matches


def resolve_job_output_path(
    script_path: Union[str, Path],
    job_id: str,
    *,
    job_name: Optional[str] = None,
    jobs_dir: Optional[Path] = None,
    config: Optional[Config] = None,
) -> Optional[Path]:
    """
    Resolve the SLURM output path of a submitted job.

    Uses the script's ``#SBATCH --output`` directive (relative paths resolve
    against the project root, which is where slurmkit submits from). Falls back
    to ``find_job_output`` when the script has no usable directive.
    """
    if config is None:
        config = get_config()
    script = Path(script_path)
    output_pattern = _extract_output_directive(script)
    if output_pattern:
        expanded = _expand_slurm_filename_tokens(
            output_pattern,
            job_id=str(job_id),
            job_name=job_name or script.stem,
        )
        if expanded:
            output_path = Path(expanded).expanduser()
            if not output_path.is_absolute():
                output_path = Path(config.project_root) / output_path
            return output_path

    matches = find_job_output(str(job_id), jobs_dir=jobs_dir, config=config, job_name=job_name)
    if len(matches) == 1:
        return matches[0]
    return None


# =============================================================================
# Job Submission
# =============================================================================

def _ensure_log_dirs(script_path: Path, cwd: Path) -> None:
    """Create the folders of #SBATCH --output/--error: SLURM does not, and a job
    whose log folder is missing fails at start without writing anything."""
    chdir = _extract_output_directive(script_path, long="--chdir", short="-D")
    base = cwd
    if chdir and "%" not in chdir:
        base = Path(chdir).expanduser()
        base = base if base.is_absolute() else cwd / base
    job_name = _extract_output_directive(script_path, long="--job-name", short="-J") or script_path.stem
    for long, short in (("--output", "-o"), ("--error", "-e")):
        value = _extract_output_directive(script_path, long=long, short=short)
        if not value:
            continue
        parent_text = str(Path(value).expanduser().parent)
        if "%" in parent_text:
            # Expand what is known before submission (%x, %u); job-id tokens are not.
            parent_text = _expand_slurm_filename_tokens(parent_text, job_id="", job_name=job_name) or ""
            if not parent_text or any(token in str(Path(value).parent) for token in ("%j", "%A", "%a", "%J")):
                continue
        if parent_text in ("", "."):
            continue
        parent = Path(parent_text)
        target = parent if parent.is_absolute() else base / parent
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # sbatch reports the real problem


def submit_job(
    script_path: Union[str, Path],
    dry_run: bool = False,
    extra_args: Optional[List[str]] = None,
    cwd: Optional[Union[str, Path]] = None,
) -> Tuple[bool, Optional[str], str]:
    """
    Submit a job script with sbatch.

    Jobs are submitted from ``cwd`` (default: the project root), so relative
    paths in scripts resolve the same way no matter where slurmkit is run.

    Returns:
        (success, job_id, message). ``job_id`` is None for dry runs and failures.
    """
    script_path = Path(script_path)
    if not script_path.exists():
        return False, None, f"Script not found: {script_path}"

    cmd = ["sbatch", *(extra_args or []), str(script_path)]
    if dry_run:
        return True, None, f"[dry-run] {' '.join(cmd)}"

    if cwd is None:
        cwd = get_config().project_root
    _ensure_log_dirs(script_path, Path(cwd))
    try:
        result = run_command(cmd, cwd=cwd)
    except SlurmCommandError as exc:
        return False, None, str(exc)

    if result.returncode != 0:
        error_msg = result.stderr.strip() or result.stdout.strip()
        return False, None, f"sbatch failed: {error_msg}"

    output = result.stdout.strip()
    match = re.search(r"Submitted batch job (\d+)", output) or re.match(r"^(\d+)(?:;\S+)?$", output)
    return True, (match.group(1) if match else None), output


def cancel_job(
    job_id: str,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """Cancel one job with scancel. Returns (success, message)."""
    cmd = ["scancel", str(job_id)]
    if dry_run:
        return True, f"[dry-run] {' '.join(cmd)}"
    try:
        result = run_command(cmd)
    except SlurmCommandError as exc:
        return False, str(exc)
    if result.returncode == 0:
        return True, f"Cancelled job {job_id}"
    error_msg = result.stderr.strip() or result.stdout.strip()
    return False, f"scancel failed: {error_msg}"
