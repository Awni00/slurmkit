"""Scheduler backends."""

from .base import (
    FINAL_STATES,
    LIVE_STATES,
    Backend,
    BackendError,
    JobRecord,
    SubmitLimitError,
    SubmitRejected,
    normalize_state,
)
from .slurm import SlurmBackend
from .fake import FakeScheduler


def default_backend() -> "Backend | None":
    """SLURM when its commands are on PATH, else ``None`` (state is then folded from facts alone)."""
    import shutil

    return SlurmBackend() if shutil.which("squeue") else None


__all__ = [
    "Backend",
    "BackendError",
    "FINAL_STATES",
    "FakeScheduler",
    "default_backend",
    "JobRecord",
    "LIVE_STATES",
    "SlurmBackend",
    "SubmitLimitError",
    "SubmitRejected",
    "normalize_state",
]
