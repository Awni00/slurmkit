"""Run arrays as local processes, the way SLURM would (for ``slurmkit run`` and end-to-end tests).

Like SLURM, it signals only the batch script's own process (the wrapper) on a cancel, a time
limit or a requeue, then kills it after ``kill_wait`` seconds; it sets ``SLURM_ARRAY_JOB_ID``,
``SLURM_ARRAY_TASK_ID``, ``SLURM_JOB_ID`` and (after a requeue) ``SLURM_RESTART_COUNT``; and it
writes the script's output to its ``#SBATCH --output`` file. State lives in this process only.
"""

from __future__ import annotations

import itertools
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from .base import BackendError, JobRecord

__all__ = ["LocalBackend"]


def _stamp(t: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t)) if t else None


@dataclass
class _Task:
    job_id: str
    index: int
    state: str = "PENDING"
    restart: int = 0
    proc: subprocess.Popen | None = None
    started: float | None = None
    ended: float | None = None
    exit_code: int | None = None
    stop_reason: str | None = None  # CANCELLED | TIMEOUT | REQUEUE
    term_sent: float | None = None


@dataclass
class _Array:
    array_id: str
    job_name: str
    script: str
    tasks: list[_Task]
    parallel: int
    submitted: float
    output: str | None
    time_limit: float | None
    env: dict = field(default_factory=dict)
    after: tuple[str, ...] = ()  # --dependency=afterany:<ids>
    begin: float = 0.0  # --begin=now+<seconds>


class LocalBackend:
    name = "local"

    def __init__(self, *, time_limit: float | None = None, kill_wait: float = 5.0, env: dict | None = None, poll: float = 0.02):
        """``time_limit`` (seconds) replaces the scripts' ``--time`` (handy in tests)."""
        self.time_limit = time_limit
        self.kill_wait = kill_wait
        self.env = dict(env or {})
        self.poll = poll
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self.arrays: dict[str, _Array] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # -- Backend -----------------------------------------------------------------------

    def submit(self, script: str, *, job_name: str, array: str, args: Sequence[str] = ()) -> str:
        m = re.fullmatch(r"0-(\d+)(?:%(\d+))?", array)
        if not m:
            raise BackendError(f"local backend: unsupported array spec {array!r}")
        size, parallel = int(m.group(1)) + 1, int(m.group(2) or 0) or 10**9
        text = Path(script).read_text()
        output = _directive(text, "output")
        limit = self.time_limit
        if limit is None and _directive(text, "time"):
            from ..define import parse_time

            limit = float(parse_time(_directive(text, "time")))
        options = [*args, *(f"--{k}={v}" for k, v in re.findall(r"^#SBATCH\s+--(dependency|begin)=(\S+)", text, re.MULTILINE))]
        after: tuple[str, ...] = ()
        begin = 0.0
        for opt in options:
            if opt.startswith("--dependency=afterany:"):
                after = tuple(opt.split(":", 1)[1].split(":"))
            elif opt.startswith("--begin=now+"):
                begin = time.time() + float(opt.split("+", 1)[1])
        with self._lock:
            array_id = str(next(self._ids))
            tasks = [_Task(f"{array_id}_{i}", i) for i in range(size)]
            self.arrays[array_id] = _Array(array_id, job_name, script, tasks, parallel, time.time(), output, limit, after=after, begin=begin)
        return array_id

    def query(self, job_ids: Sequence[str], history: Iterable[str] = ()) -> dict[str, JobRecord]:
        history = set(history)
        out = {}
        with self._lock:
            for job_id in job_ids:
                task = self._task(job_id)
                if task is None:
                    continue
                live = task.state in ("PENDING", "RUNNING")
                if live or job_id in history:
                    out[job_id] = JobRecord(
                        job_id, task.state, task.state, task.restart,
                        task.exit_code if not live else None, _stamp(task.started), _stamp(task.ended), live,
                    )
        return out

    def find(self, job_name: str, since: float) -> list[str]:
        with self._lock:
            return sorted((a.array_id for a in self.arrays.values() if a.job_name == job_name and a.submitted >= since), key=int)

    def cancel(self, job_ids: Iterable[str]) -> None:
        with self._lock:
            for job_id in job_ids:
                tasks = self.arrays[job_id].tasks if job_id in self.arrays else [self._task(job_id)]
                for task in tasks:
                    if task is None:
                        continue
                    if task.state == "PENDING":
                        task.state, task.ended = "CANCELLED", time.time()
                    elif task.state == "RUNNING":
                        self._signal(task, "CANCELLED")

    # -- extras for tests --------------------------------------------------------------

    def requeue(self, job_id: str) -> None:
        with self._lock:
            task = self._task(job_id)
            if task is not None and task.state == "RUNNING":
                self._signal(task, "REQUEUE")

    def wait(self, timeout: float = 60.0) -> None:
        """Block until no task is pending or running."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if all(t.state not in ("PENDING", "RUNNING") for a in self.arrays.values() for t in a.tasks):
                    return
            time.sleep(self.poll)
        raise TimeoutError("local jobs still running")

    def wait_for(self, job_id: str, state: str, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                task = self._task(job_id)
                if task is not None and task.state == state:
                    return
            time.sleep(self.poll)
        raise TimeoutError(f"{job_id} did not reach {state}")

    def close(self) -> None:
        with self._lock:
            for a in self.arrays.values():
                for t in a.tasks:
                    if t.proc is not None and t.proc.poll() is None:
                        t.proc.kill()
        self._stop.set()

    # -- internals ---------------------------------------------------------------------

    def _task(self, job_id: str) -> _Task | None:
        array_id, _, index = str(job_id).partition("_")
        arr = self.arrays.get(array_id)
        if arr is None or not index.isdigit() or int(index) >= len(arr.tasks):
            return None
        return arr.tasks[int(index)]

    def _signal(self, task: _Task, reason: str) -> None:
        task.stop_reason = task.stop_reason or reason
        if task.proc is not None and task.proc.poll() is None and task.term_sent is None:
            task.term_sent = time.time()
            try:
                task.proc.send_signal(signal.SIGTERM)  # the batch script only, like SLURM
            except ProcessLookupError:
                pass

    def _launch(self, arr: _Array, task: _Task) -> None:
        env = {**os.environ, **self.env, "SLURM_JOB_ID": str(int(arr.array_id) * 100000 + task.index), "SLURM_ARRAY_JOB_ID": arr.array_id,
               "SLURM_ARRAY_TASK_ID": str(task.index), "SLURM_JOB_NAME": arr.job_name}
        env.pop("SLURM_RESTART_COUNT", None)
        if task.restart:
            env["SLURM_RESTART_COUNT"] = str(task.restart)
        out = subprocess.DEVNULL
        if arr.output:
            path = Path(arr.output.replace("%A", arr.array_id).replace("%a", str(task.index)).replace("%j", env["SLURM_JOB_ID"]))
            path.parent.mkdir(parents=True, exist_ok=True)
            out = open(path, "ab")
        try:
            task.proc = subprocess.Popen(["bash", arr.script], env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        finally:
            if out is not subprocess.DEVNULL:
                out.close()
        task.state, task.started, task.ended, task.exit_code = "RUNNING", time.time(), None, None
        task.stop_reason, task.term_sent = None, None

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                now = time.time()
                for arr in self.arrays.values():
                    running = 0
                    for task in arr.tasks:
                        if task.state != "RUNNING":
                            continue
                        rc = task.proc.poll()
                        if rc is None:
                            running += 1
                            if arr.time_limit is not None and task.term_sent is None and now - task.started > arr.time_limit:
                                self._signal(task, "TIMEOUT")
                            if task.term_sent is not None and now - task.term_sent > self.kill_wait:
                                task.proc.kill()
                            continue
                        task.ended, task.exit_code = now, (rc if rc >= 0 else None)
                        if task.stop_reason == "REQUEUE":
                            task.state, task.restart = "PENDING", task.restart + 1
                        elif task.stop_reason:
                            task.state = task.stop_reason
                        else:
                            task.state = "COMPLETED" if rc == 0 else "FAILED"
                    if now < arr.begin or any(
                        t.state in ("PENDING", "RUNNING") for dep in arr.after if dep in self.arrays for t in self.arrays[dep].tasks
                    ):
                        continue
                    for task in arr.tasks:
                        if running >= arr.parallel:
                            break
                        if task.state == "PENDING":
                            self._launch(arr, task)
                            running += 1
            time.sleep(self.poll)


def _directive(script: str, name: str) -> str | None:
    m = re.search(rf"^#SBATCH\s+--{name}=(\S+)", script, re.MULTILINE)
    return m.group(1) if m else None
