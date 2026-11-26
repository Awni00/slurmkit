"""Helpers for code running inside a slurmkit job.

::

    import slurmkit

    job = slurmkit.job()
    if job.resuming:
        state = load_checkpoint(job.results_dir)
    for step in range(start, steps):
        train_step()
        if job.stop_requested:          # TERM (time limit, cancel, requeue) or USR1 arrived
            save_checkpoint(job.results_dir)
            break
    job.log_metrics(accuracy=0.91)
    job.done(accuracy=0.91)            # writes the collection's done file

Outside a slurmkit job, ``job()`` still works: ``in_job`` is False and the results folder is
the current directory, so the same script runs by hand.
"""

from __future__ import annotations

import json
import os
import signal
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = ["Job", "job"]


@dataclass
class Job:
    collection: str | None
    run: str | None
    attempt: int | None
    restart: int
    resuming: bool
    results_dir: Path
    job_id: str | None
    done_file: str | None
    _stop: list = field(default_factory=lambda: [None], repr=False)

    @property
    def in_job(self) -> bool:
        return self.run is not None

    @property
    def stop_requested(self) -> str | None:
        """The signal name ("SIGTERM" or "SIGUSR1") once one has arrived, else None."""
        return self._stop[0]

    def watch_signals(self) -> None:
        """Set ``stop_requested`` on TERM or USR1 instead of dying (idempotent: repeats are harmless)."""

        def handler(signum, frame):
            if self._stop[0] is None:
                self._stop[0] = signal.Signals(signum).name

        for sig in (signal.SIGTERM, signal.SIGUSR1):
            try:
                signal.signal(sig, handler)
            except ValueError:  # not the main thread
                pass

    def _write_json(self, name: str, data: dict[str, Any]) -> Path:
        path = self.results_dir / name  # the name may include a subfolder (done="out/final.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {**data, "_slurmkit": {"run": self.run, "attempt": self.attempt, "restart": self.restart, "job": self.job_id}}
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=1, sort_keys=True, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return path

    def log_metrics(self, filename: str = "metrics.json", **metrics: Any) -> Path:
        """Write metrics atomically (the collection's ``metrics`` file name by default)."""
        return self._write_json(os.environ.get("SLURMKIT_METRICS_FILE") or filename, metrics)

    def done(self, **summary: Any) -> Path:
        """Mark the run as succeeded by writing the collection's ``done`` file atomically."""
        return self._write_json(self.done_file or "done.json", summary)


def job(watch_signals: bool = True) -> Job:
    env = os.environ
    attempt = env.get("SLURMKIT_ATTEMPT")
    restart = int(env.get("SLURMKIT_RESTART") or env.get("SLURM_RESTART_COUNT") or 0)
    j = Job(
        collection=env.get("SLURMKIT_COLLECTION"),
        run=env.get("SLURMKIT_RUN"),
        attempt=int(attempt) if attempt else None,
        restart=restart,
        resuming=env.get("SLURMKIT_RESUMING") == "1" or restart > 0,
        results_dir=Path(env.get("SLURMKIT_RESULTS_DIR") or "."),
        job_id=env.get("SLURMKIT_JOB_ID"),
        done_file=env.get("SLURMKIT_DONE_FILE") or None,
        # USR1 that reached the wrapper before the command started (signal_before_end on a job
        # shorter than the warning time, or during a long setup).
        _stop=[f"SIG{env['SLURMKIT_STOP_REQUESTED']}" if env.get("SLURMKIT_STOP_REQUESTED") else None],
    )
    if watch_signals and j.in_job:
        j.watch_signals()
    return j
