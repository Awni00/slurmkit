"""An in-memory scheduler for tests: submit arrays, then move tasks through states by hand."""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from .base import FINAL_STATES, BackendError, JobRecord, SubmitLimitError

__all__ = ["FakeScheduler"]


@dataclass
class _Task:
    job_id: str
    state: str = "PENDING"
    restart: int = 0
    exit_code: int | None = None
    start: str | None = None
    end: str | None = None
    purged: bool = False  # accounting has forgotten it


@dataclass
class _Array:
    array_id: str
    job_name: str
    script: str
    size: int
    args: tuple[str, ...]
    submitted: float
    tasks: list[_Task] = field(default_factory=list)


class FakeScheduler:
    """Implements :class:`slurmkit.backend.base.Backend` in memory.

    Test controls: :meth:`start`, :meth:`finish`, :meth:`requeue`, :meth:`purge`, and the flags
    ``fail_queries`` / ``fail_submits`` / ``submit_limit``.
    """

    name = "fake"

    def __init__(self, clock: Callable[[], float] = time.time, first_id: int = 1000):
        self.clock = clock
        self._ids = itertools.count(first_id)
        self.arrays: dict[str, _Array] = {}
        self.fail_queries = False
        self.fail_submits = False
        self.submit_limit: int | None = None
        self.submissions = 0

    # -- Backend -----------------------------------------------------------------------

    def submit(self, script: str, *, job_name: str, array: str, args: Sequence[str] = ()) -> str:
        if self.fail_submits:
            raise BackendError("sbatch: error: fake failure")
        if self.submit_limit is not None and self.submissions >= self.submit_limit:
            raise SubmitLimitError("sbatch: error: Reached jobs per hour limit")
        self.submissions += 1
        size = _array_size(array)
        array_id = str(next(self._ids))
        arr = _Array(array_id, job_name, script, size, tuple(args), self.clock())
        arr.tasks = [_Task(f"{array_id}_{i}") for i in range(size)]
        self.arrays[array_id] = arr
        return array_id

    def query(self, job_ids: Sequence[str], history: Iterable[str] = ()) -> dict[str, JobRecord]:
        if self.fail_queries:
            raise BackendError("squeue: error: fake failure")
        history = set(history)
        out = {}
        for job_id in job_ids:
            task = self._task(job_id)
            if task is None:
                continue
            live = task.state not in FINAL_STATES
            if live or (job_id in history and not task.purged):
                out[job_id] = JobRecord(
                    job_id=job_id,
                    state=task.state,
                    raw=task.state,
                    restart=task.restart,
                    exit_code=task.exit_code,
                    start=task.start,
                    end=task.end,
                    live=live,
                )
        return out

    def find(self, job_name: str, since: float) -> list[str]:
        if self.fail_queries:
            raise BackendError("sacct: error: fake failure")
        return sorted(a.array_id for a in self.arrays.values() if a.job_name == job_name and a.submitted >= since)

    def cancel(self, job_ids: Iterable[str]) -> None:
        for job_id in job_ids:
            tasks = self.arrays[job_id].tasks if job_id in self.arrays else [self._task(job_id)]
            for task in tasks:
                if task is not None and task.state not in FINAL_STATES:
                    task.state, task.end = "CANCELLED", _stamp(self.clock())

    # -- test controls -----------------------------------------------------------------

    def task(self, job_id: str) -> _Task:
        task = self._task(job_id)
        if task is None:
            raise KeyError(job_id)
        return task

    def start(self, job_id: str) -> None:
        task = self.task(job_id)
        task.state, task.start = "RUNNING", _stamp(self.clock())

    def finish(self, job_id: str, state: str = "COMPLETED", exit_code: int | None = 0) -> None:
        task = self.task(job_id)
        task.state, task.exit_code, task.end = state, exit_code, _stamp(self.clock())

    def requeue(self, job_id: str) -> None:
        task = self.task(job_id)
        task.state, task.restart, task.end, task.exit_code = "PENDING", task.restart + 1, None, None

    def purge(self, job_id: str) -> None:
        self.task(job_id).purged = True

    def pending_tasks(self) -> list[str]:
        return [t.job_id for a in self.arrays.values() for t in a.tasks if t.state == "PENDING"]

    def running_tasks(self) -> list[str]:
        return [t.job_id for a in self.arrays.values() for t in a.tasks if t.state == "RUNNING"]

    def _task(self, job_id: str) -> _Task | None:
        array_id, _, index = job_id.partition("_")
        arr = self.arrays.get(array_id)
        if arr is None or not index.isdigit() or int(index) >= arr.size:
            return None
        return arr.tasks[int(index)]


def _array_size(spec: str) -> int:
    """``"0-9%5"`` -> 10 (only contiguous ranges from 0, which is all slurmkit submits)."""
    body = spec.split("%")[0]
    first, _, last = body.partition("-")
    if first != "0":
        raise ValueError(f"FakeScheduler only supports arrays starting at 0, got {spec!r}")
    return int(last or 0) + 1


def _stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))
