"""SLURM through its command-line tools (``sbatch``, ``squeue``, ``sacct``, ``scancel``)."""

from __future__ import annotations

import getpass
import os
import re
import subprocess
import time
from typing import Iterable, Sequence

from .base import BackendError, JobRecord, SubmitLimitError, SubmitRejected, normalize_state

__all__ = ["SlurmBackend", "parse_sacct", "parse_squeue"]

# sbatch errors that mean "refused because of a per-user submission limit" (nothing was submitted).
_LIMIT_PATTERNS = (
    "jobs per hour limit",  # job_submit/throttle (Misha: ycrc_throttle)
    "MaxSubmitJobs",
    "AssocMaxSubmitJobLimit",
    "QOSMaxSubmitJobPerUserLimit",
    "submit limit",
)
_CHUNK = 400  # job ids per squeue/sacct call


def _run(cmd: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise BackendError(f"{cmd[0]} not found: is this a SLURM cluster?") from None
    except subprocess.TimeoutExpired:
        raise BackendError(f"{cmd[0]} did not answer within {timeout:.0f}s") from None
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout).strip().splitlines()
        raise BackendError(f"{cmd[0]} failed: {message[-1] if message else f'exit {proc.returncode}'}")
    return proc.stdout


def parse_squeue(text: str) -> dict[str, JobRecord]:
    """Lines of ``%i|%T|%S|%r`` (``squeue -r``: array tasks one per line)."""
    out = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 2 or not parts[0]:
            continue
        job_id, raw = parts[0], parts[1]
        start = parts[2] if len(parts) > 2 and parts[2] not in ("", "N/A", "Unknown") else None
        out[job_id] = JobRecord(job_id=job_id, state=normalize_state(raw), raw=raw, start=start, live=True)
    return out


def parse_sacct(text: str) -> dict[str, JobRecord]:
    """Lines of ``JobID|State|ExitCode|Start|End|Restarts`` (``sacct -X -n -P``); the last row of a job wins."""
    out = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 6 or not parts[0] or "." in parts[0]:
            continue
        job_id, raw, exit_code, start, end, restarts = parts[:6]
        code: int | None = None
        if ":" in exit_code:
            status, signal = exit_code.split(":", 1)
            if status.isdigit() and signal == "0":
                code = int(status)
        out[job_id] = JobRecord(
            job_id=job_id,
            state=normalize_state(raw),
            raw=raw,
            restart=int(restarts) if restarts.isdigit() else 0,
            exit_code=code,
            start=start if start not in ("", "None", "Unknown") else None,
            end=end if end not in ("", "None", "Unknown") else None,
            live=False,
        )
    return out


class SlurmBackend:
    name = "slurm"

    def __init__(self, timeout: float = 60.0, user: str | None = None):
        self.timeout = timeout
        self.user = user or os.environ.get("USER") or getpass.getuser()

    def submit(self, script: str, *, job_name: str, array: str, args: Sequence[str] = ()) -> str:
        cmd = ["sbatch", "--parsable", f"--job-name={job_name}", f"--array={array}", *args, script]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        except FileNotFoundError:
            raise BackendError("sbatch not found: is this a SLURM cluster?") from None
        except subprocess.TimeoutExpired:
            # The job may or may not exist; recovery will look it up by name.
            raise BackendError(f"sbatch did not answer within {self.timeout:.0f}s") from None
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout).strip()
            if any(p.lower() in message.lower() for p in _LIMIT_PATTERNS):
                raise SubmitLimitError(message.splitlines()[-1] if message else "submission limit")
            raise SubmitRejected(message.splitlines()[-1] if message else f"sbatch exit {proc.returncode}")
        first = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
        job_id = first.split(";")[0]
        if not job_id.isdigit():
            raise BackendError(f"sbatch printed no job id: {proc.stdout.strip()!r}")
        return job_id

    def query(self, job_ids: Sequence[str], history: Iterable[str] = ()) -> dict[str, JobRecord]:
        wanted = set(job_ids)
        live = parse_squeue(_run(["squeue", "-h", "-r", "-u", self.user, "-o", "%i|%T|%S|%r"], self.timeout))
        out = {j: r for j, r in live.items() if j in wanted}
        past = [j for j in history if j in wanted and j not in out]
        for i in range(0, len(past), _CHUNK):
            chunk = past[i:i + _CHUNK]
            text = _run(["sacct", "-X", "-n", "-P", "-j", ",".join(chunk), "-o", "JobID,State,ExitCode,Start,End,Restarts"], self.timeout)
            for job_id, rec in parse_sacct(text).items():
                if job_id in wanted and job_id not in out:
                    out[job_id] = rec
        return out

    def find(self, job_name: str, since: float) -> list[str]:
        ids: set[str] = set()
        text = _run(["squeue", "-h", "-u", self.user, f"--name={job_name}", "-o", "%F"], self.timeout)
        ids.update(line.strip() for line in text.splitlines() if line.strip().isdigit())
        start = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(max(since, 0)))
        text = _run(["sacct", "-X", "-n", "-P", "-u", self.user, f"--name={job_name}", "-S", start, "-o", "JobID"], self.timeout)
        for line in text.splitlines():
            base = re.split(r"[_.+]", line.strip(), maxsplit=1)[0]
            if base.isdigit():
                ids.add(base)
        return sorted(ids, key=int)

    def cancel(self, job_ids: Iterable[str]) -> None:
        ids = list(job_ids)
        if ids:
            _run(["scancel", *ids], self.timeout)
