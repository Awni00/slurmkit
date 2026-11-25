"""Derive the state of every run from facts and scheduler records.

:func:`fold` is a pure function of its inputs: the definition, a read-only view of the facts
(immutable, so reading them is repeatable), the scheduler's records and the time. It decides nothing by itself; it reports what recovery and which observations a
caller should publish (:attr:`Snapshot.recovery`, :attr:`Snapshot.to_publish`).

Ordering uses attempt and restart numbers only. Time is used for the recovery delay alone.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol

from . import facts
from .backend.base import JobRecord
from .define import Collection

__all__ = [
    "CAUSES",
    "FactView",
    "Recovery",
    "RunState",
    "Snapshot",
    "STATUS_ORDER",
    "fold",
    "status_matches",
    "status_rank",
    "index_facts",
    "jobs_to_query",
]

RECOVERY_DELAY = 600.0  # seconds before an unbound submission group is recovered
CAUSES = ("ok", "no_result", "error", "setup", "timeout", "oom", "preempted", "node_fail", "cancelled")
# The order statuses (active phases, then causes) are listed in everywhere: status, final summaries.
STATUS_ORDER = ("ok", "running", "finishing", "pending", "submitting", "new", "unknown") + CAUSES[1:]


def status_rank(status: str | None) -> int:
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER)


def status_matches(st: "RunState", wanted: Iterable[str]) -> bool:
    """``st.status`` is one of ``wanted``; ``failed`` means any final status but ok, ``active``
    any of submitting, pending, running and finishing."""
    wanted = set(wanted)
    return st.status in wanted or ("failed" in wanted and st.failed) or ("active" in wanted and st.active)

_CAUSE_BY_STATE = {
    "COMPLETED": "ok",
    "FAILED": "error",
    "TIMEOUT": "timeout",
    "DEADLINE": "timeout",
    "OUT_OF_MEMORY": "oom",
    "PREEMPTED": "preempted",
    "NODE_FAIL": "node_fail",
    "BOOT_FAIL": "node_fail",
    "CANCELLED": "cancelled",
    "REVOKED": "cancelled",
}


class FactView(Protocol):
    def names(self) -> list[str]: ...

    def read_json(self, name: str) -> Any: ...


# --------------------------------------------------------------------------- results


@dataclass
class RunState:
    run: str
    phase: str = "new"  # new | submitting | pending | running | finishing | final | unknown
    attempt: int | None = None  # latest attempt that is not void
    attempts: int = 0  # highest attempt number ever claimed (void or not)
    job_id: str | None = None
    restart: int = 0
    state: str | None = None  # scheduler state, normalised
    cause: str | None = None  # for final attempts: one of CAUSES
    exit_code: int | None = None
    signal: str | None = None  # set only when it decides the cause (see _observe); RunView reads it always
    exit_fact: str | None = None  # name of the exit fact of the restart shown
    start: str | None = None
    end: str | None = None
    spec_hash: str | None = None  # of the latest attempt
    changed: bool = False  # the definition changed since the latest attempt was submitted
    intent: Mapping[str, Any] | None = field(default=None, repr=False)
    note: str | None = None

    @property
    def status(self) -> str:
        """One word: the cause of a final attempt (``ok``, ``timeout``, …), else the phase."""
        return (self.cause or "error") if self.phase == "final" else self.phase

    @property
    def next_attempt(self) -> int:
        return self.attempts + 1

    @property
    def active(self) -> bool:
        return self.phase in ("submitting", "pending", "running", "finishing")

    @property
    def ok(self) -> bool:
        return self.phase == "final" and self.cause == "ok"

    @property
    def failed(self) -> bool:
        return self.phase == "final" and self.cause != "ok"


@dataclass(frozen=True)
class Recovery:
    """A submission group that needs its ``bind`` decided."""

    token: str
    group: int
    action: str  # "void": never submitted | "lookup": ask the scheduler by job name
    job_name: str | None = None
    since: float | None = None
    reason: str = ""


@dataclass
class Snapshot:
    collection: Collection
    runs: dict[str, RunState]
    orphans: dict[str, int] = field(default_factory=dict)  # run ids with facts but no definition -> attempts
    orphan_runs: dict[str, RunState] = field(default_factory=dict)  # their states (they may still run)
    recovery: list[Recovery] = field(default_factory=list)
    to_publish: list[tuple[str, dict]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scheduler_ok: bool = True

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = defaultdict(int)
        for st in self.runs.values():
            out[st.status] += 1
        return dict(sorted(out.items(), key=lambda kv: status_rank(kv[0])))


# --------------------------------------------------------------------------- fact index


@dataclass
class _Attempt:
    exits: dict[int, str] = field(default_factory=dict)
    dones: set[int] = field(default_factory=set)
    obs: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    has_intent: bool = False


@dataclass
class FactIndex:
    view: FactView
    attempts: dict[str, dict[int, _Attempt]]
    manifests: set[tuple[str, int]]
    binds: set[tuple[str, int]]
    notifications: dict[str, set[str]]
    _cache: dict[str, Any] = field(default_factory=dict)

    def body(self, name: str) -> Any:
        if name not in self._cache:
            self._cache[name] = self.view.read_json(name)
        return self._cache[name]

    def intent(self, run: str, n: int) -> Mapping[str, Any]:
        return self.body(facts.intent(run, n))

    def manifest(self, token: str, group: int) -> Mapping[str, Any] | None:
        return self.body(facts.manifest(token, group)) if (token, group) in self.manifests else None

    def bind(self, token: str, group: int) -> Mapping[str, Any] | None:
        return self.body(facts.bind(token, group)) if (token, group) in self.binds else None


def index_facts(view: FactView) -> FactIndex:
    attempts: dict[str, dict[int, _Attempt]] = defaultdict(dict)
    manifests: set[tuple[str, int]] = set()
    binds: set[tuple[str, int]] = set()
    notifications: dict[str, set[str]] = defaultdict(set)
    for name in view.names():
        f = facts.parse(name)
        if f is None:
            continue
        if f.kind == "manifest":
            manifests.add((f.token, f.group))
        elif f.kind == "bind":
            binds.add((f.token, f.group))
        elif f.kind == "notify":
            notifications[f.event].add(f.value)
        else:
            a = attempts[f.run].setdefault(f.attempt, _Attempt())
            if f.kind == "intent":
                a.has_intent = True
            elif f.kind == "exit":
                a.exits[f.restart] = f.value
            elif f.kind == "done":
                a.dones.add(f.restart)
            elif f.kind == "obs":
                a.obs[f.restart].add(f.value)
    return FactIndex(view, dict(attempts), manifests, binds, dict(notifications))


# --------------------------------------------------------------------------- the fold


def _resolve(index: FactIndex, run: str, n: int, now: float, delay: float, recovery: dict, warnings: list) -> tuple[str, str | None]:
    """Binding of one attempt: ("void"|"bound"|"submitting"|"broken", job id)."""
    intent = index.intent(run, n)
    token, group = intent.get("token"), intent.get("group")
    if not isinstance(token, str) or not isinstance(group, int):
        warnings.append(f"{run} attempt {n}: intent has no submission group")
        return "broken", None
    key = f"{run}~a{n}"
    bind = index.bind(token, group)
    manifest = index.manifest(token, group)
    if bind is not None:
        if bind.get("void"):
            return "void", None
        tasks = (manifest or {}).get("tasks") or []
        if key not in tasks:
            warnings.append(f"{run} attempt {n}: bound group {token}.g{group} has no task for it")
            return "broken", None
        return "bound", f"{bind['job']}_{tasks.index(key)}"
    if manifest is None:
        created = float(intent.get("created") or 0)
        if now - created > delay:
            recovery.setdefault((token, group), Recovery(token, group, "void", reason="claimed but never submitted"))
        return "submitting", None
    if key not in (manifest.get("tasks") or []):
        warnings.append(f"{run} attempt {n}: claimed but missing from its manifest {token}.g{group}")
        return "void", None
    created = float(manifest.get("created") or 0)
    if now - created > delay:
        recovery.setdefault(
            (token, group),
            Recovery(token, group, "lookup", job_name=manifest.get("job_name"), since=created - 86400, reason="submission not recorded"),
        )
    return "submitting", None


def jobs_to_query(collection: Collection, index: FactIndex, now: float, delay: float = RECOVERY_DELAY) -> tuple[list[str], list[str]]:
    """Job ids of latest attempts, and the subset that needs accounting history (no final observation yet)."""
    ids, history = [], []
    for run in _run_ids(collection, index):
        for n in sorted(index.attempts.get(run, {}), reverse=True):
            if not index.attempts[run][n].has_intent:
                continue
            kind, job_id = _resolve(index, run, n, now, delay, {}, [])
            if kind == "void":
                continue
            if job_id:
                ids.append(job_id)
                if _needs_history(index.attempts[run][n]):
                    history.append(job_id)
            break
    return ids, history


# A stored final state can be superseded only by a later restart of the same job. Accounting is
# asked again when that is possible: the last stored state is one SLURM requeues after, or the
# job reported from a later restart than the stored state.
_REQUEUE_STATES = frozenset({"PREEMPTED", "NODE_FAIL"})


def _needs_history(a: "_Attempt") -> bool:
    if not a.obs:
        return True
    last = max(a.obs)
    if a.obs[last] & _REQUEUE_STATES:
        return True
    return max([*a.exits, *a.dones], default=-1) > last


def fold(
    collection: Collection,
    view: FactView | FactIndex,
    records: Mapping[str, JobRecord] | None,
    now: float,
    *,
    delay: float = RECOVERY_DELAY,
) -> Snapshot:
    """The state of every run. ``records=None`` means the scheduler could not be asked."""
    index = view if isinstance(view, FactIndex) else index_facts(view)
    recovery: dict[tuple[str, int], Recovery] = {}
    to_publish: list[tuple[str, dict]] = []
    warnings: list[str] = []
    states: dict[str, RunState] = {}

    for run_id in _run_ids(collection, index):
        st = RunState(run_id)
        states[run_id] = st
        attempts = index.attempts.get(run_id, {})
        claimed = [n for n, a in attempts.items() if a.has_intent]
        st.attempts = max(claimed, default=0)
        for n in sorted(claimed, reverse=True):
            kind, job_id = _resolve(index, run_id, n, now, delay, recovery, warnings)
            if kind == "void":
                continue
            st.attempt, st.intent = n, index.intent(run_id, n)
            st.spec_hash = st.intent.get("spec_hash")
            if kind == "submitting":
                st.phase = "submitting"
            elif kind == "broken":
                st.phase, st.note = "unknown", "inconsistent facts (see warnings)"
            else:
                st.job_id = job_id
                _observe(collection, st, attempts[n], records.get(job_id) if records is not None else None, to_publish, index,
                         scheduler_answered=records is not None, now=now, delay=delay)
            break
        if st.attempt is not None and run_id in collection and st.spec_hash is not None:
            st.changed = st.spec_hash != collection.spec_hash(collection.run(run_id))

    orphans = {r: max(a for a in index.attempts[r]) for r in index.attempts if r not in collection}
    return Snapshot(
        collection=collection,
        runs={r: states[r] for r in states if r in collection},
        orphans=orphans,
        orphan_runs={r: states[r] for r in states if r not in collection},
        recovery=list(recovery.values()),
        to_publish=to_publish,
        warnings=warnings,
        scheduler_ok=records is not None,
    )


def _observe(
    collection: Collection,
    st: RunState,
    a: _Attempt,
    rec: JobRecord | None,
    to_publish: list,
    index: FactIndex | None = None,
    *,
    scheduler_answered: bool = False,
    now: float = 0.0,
    delay: float = RECOVERY_DELAY,
) -> None:
    n = st.attempt
    if rec is not None and not rec.final:
        # Listed by the queue (or a non-final accounting row, e.g. REQUEUED): the job is alive.
        st.phase = rec.phase if rec.phase in ("pending", "running") else "running"
        st.state, st.restart, st.start = rec.state, rec.restart, rec.start
        return
    if rec is not None:
        st.state, st.restart, st.exit_code, st.start, st.end = rec.state, rec.restart, rec.exit_code, rec.start, rec.end
        if rec.state not in a.obs.get(rec.restart, ()):
            to_publish.append(
                (facts.obs(st.run, n, rec.restart, rec.state), {"state": rec.state, "raw": rec.raw, "exit_code": rec.exit_code, "start": rec.start, "end": rec.end, "job": rec.job_id})
            )
    elif a.obs:
        r = max(a.obs)
        st.state, st.restart = sorted(a.obs[r])[0], r
        if index is not None:
            body = index.body(facts.obs(st.run, n, r, st.state))
            st.exit_code, st.start, st.end = body.get("exit_code"), body.get("start"), body.get("end")
    elif a.exits:
        r = max(a.exits)
        st.restart, st.exit_code = r, _int(a.exits[r])
        body = index.body(facts.exit_(st.run, n, r, a.exits[r])) if index is not None else {}
        old = now - float(body.get("time") or 0) > delay
        if not (scheduler_answered and old):
            st.phase = "finishing"  # the scheduler may not have recorded the end yet
            return
        # The scheduler answered and has no record (accounting forgot the job before we saw it).
        if body.get("signal") or st.exit_code is None:
            st.phase, st.note = "unknown", "no scheduler record; the job was signalled before it exited"
            return
        st.state = "COMPLETED" if st.exit_code == 0 else "FAILED"
        st.note = "inferred from the job's exit report; the scheduler has no record"
    else:
        st.phase = "unknown"
        return
    st.phase = "final"
    if st.exit_code is None and st.restart in a.exits:
        st.exit_code = _int(a.exits[st.restart])
    if st.restart in a.exits:
        st.exit_fact = facts.exit_(st.run, n, st.restart, a.exits[st.restart])
    cause = _CAUSE_BY_STATE.get(st.state, "error")
    if cause == "ok" and collection.done and not a.dones:
        cause = "no_result"
    if cause == "error" and a.exits.get(st.restart) == "setup":
        cause = "setup"
    if cause in ("no_result", "error") and not a.dones and st.exit_fact and index is not None:
        # Stopped early by signal_before_end (USR1: a checkpoint, then exit) without its result.
        # Read only here, so a fold of finished runs does not read every exit fact.
        st.signal = (index.body(st.exit_fact) or {}).get("signal")
        if st.signal == "USR1":
            cause = "timeout"
    st.cause = cause


def _run_ids(collection: Collection, index: FactIndex) -> list[str]:
    ids = [r.id for r in collection.runs]
    known = set(ids)
    return ids + sorted(r for r in index.attempts if r not in known)


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
