"""What slurmkit needs from a scheduler, and how scheduler states are normalised."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Protocol, Sequence

__all__ = [
    "Backend",
    "BackendError",
    "FINAL_STATES",
    "JobRecord",
    "LIVE_STATES",
    "SubmitLimitError",
    "SubmitRejected",
    "normalize_state",
]

# Job states that end a job (or a restart of it). PREEMPTED and NODE_FAIL are final only when
# the scheduler no longer lists the job as pending or running (it may have been requeued).
FINAL_STATES = frozenset(
    {
        "COMPLETED",
        "FAILED",
        "TIMEOUT",
        "OUT_OF_MEMORY",
        "CANCELLED",
        "PREEMPTED",
        "NODE_FAIL",
        "BOOT_FAIL",
        "DEADLINE",
        "REVOKED",
    }
)
# Job states of a job that has not ended.
LIVE_STATES = frozenset(
    {
        "PENDING",
        "RUNNING",
        "CONFIGURING",
        "COMPLETING",
        "SUSPENDED",
        "REQUEUED",
        "REQUEUE_HOLD",
        "REQUEUE_FED",
        "RESIZING",
        "SIGNALING",
        "STAGE_OUT",
        "STOPPED",
        "RESV_DEL_HOLD",
        "SPECIAL_EXIT",
    }
)
_PENDING_LIKE = frozenset({"PENDING", "REQUEUED", "REQUEUE_HOLD", "REQUEUE_FED", "SUSPENDED", "STOPPED", "RESV_DEL_HOLD", "SPECIAL_EXIT"})


def normalize_state(raw: str) -> str:
    """``"CANCELLED by 21558"`` -> ``"CANCELLED"``; ``"cancelled+"`` -> ``"CANCELLED"``."""
    word = (raw or "").strip().split(" ")[0].rstrip("+").upper()
    return word or "UNKNOWN"


@dataclass(frozen=True)
class JobRecord:
    """The scheduler's view of one job (an array task is ``<array id>_<task>``)."""

    job_id: str
    state: str  # normalised
    raw: str = ""
    restart: int = 0
    exit_code: int | None = None
    start: str | None = None
    end: str | None = None
    live: bool = False  # listed by the queue (pending or running)

    @property
    def final(self) -> bool:
        return not self.live and self.state in FINAL_STATES and bool(self.end)

    @property
    def phase(self) -> str:
        if self.state in _PENDING_LIKE:
            return "pending"
        if self.live or self.state in LIVE_STATES:
            return "running"
        return "final" if self.final else "unknown"


class BackendError(RuntimeError):
    """The scheduler could not be asked (command failed, timed out, or gave unparsable output)."""


class SubmitRejected(BackendError):
    """The scheduler refused a submission (bad arguments, unknown partition...): nothing was submitted."""


class SubmitLimitError(SubmitRejected):
    """The scheduler refused a submission because of a per-user submission limit."""


class Backend(Protocol):
    """A scheduler. Every method raises :class:`BackendError` when it cannot give an answer."""

    name: str

    def submit(self, script: str, *, job_name: str, array: str, args: Sequence[str] = ()) -> str:
        """Submit ``script`` as an array (e.g. ``"0-9%5"``); return the array job id."""

    def query(self, job_ids: Sequence[str], history: Iterable[str] = ()) -> dict[str, JobRecord]:
        """Records for ``job_ids``: from the queue if listed there, else from accounting for ids in ``history``.

        Ids the scheduler knows nothing about are absent from the result.
        """

    def find(self, job_name: str, since: float) -> list[str]:
        """Array job ids of jobs called ``job_name`` submitted after ``since`` (epoch seconds)."""

    def cancel(self, job_ids: Iterable[str]) -> None:
        """Cancel jobs or whole arrays."""
