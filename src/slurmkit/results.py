"""A collection's runs as Python objects: read their state, export them, submit new attempts.

::

    import slurmkit

    c = slurmkit.load("lr-sweep-v1")                 # or the definition file's path
    df = c.frame()                                   # one row per run (pandas)

    # Resubmit out-of-memory runs with 1.5x the memory their last attempt had.
    c.submit([r for r in c.runs if r.status == "oom"],
             resources=lambda r: r.resources.scaled(mem=1.5))

Policy (which runs, which resources) lives in such scripts; slurmkit makes the attempts safe:
each is claimed once, recorded, and folded back into ``status``.
"""

from __future__ import annotations

import csv
import io
import json
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Union

from .backend.base import Backend, BackendError
from .define import Collection, DefinitionError, Resources, Run
from .fold import RunState, Snapshot
from .project import Project
from .ui import parse_stamp

__all__ = ["LoadedCollection", "RunView", "load", "rows", "runtime", "to_csv", "to_json"]


def runtime(st: RunState, now: float | None = None) -> float | None:
    start = parse_stamp(st.start)
    if start is None:
        return None
    end = parse_stamp(st.end) if st.phase == "final" else None
    if end is None and st.phase in ("running", "finishing"):
        end = now or time.time()
    return None if end is None else max(0.0, end - start)


def results_folder(project: Project, collection: Collection, st: RunState) -> Path | None:
    """The latest attempt's results folder (as recorded at submission when available)."""
    recorded = (st.intent or {}).get("results")
    if recorded:
        return Path(recorded)
    if st.run not in collection or collection.results is None:
        return None
    return project.resolve(collection.results_dir(collection.run(st.run), st.attempt))


def read_metrics(project: Project, collection: Collection, st: RunState) -> dict[str, Any]:
    if not collection.metrics or st.attempt is None:
        return {}
    folder = results_folder(project, collection, st)
    if folder is None:
        return {}
    try:
        data = json.loads((folder / collection.metrics).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, Mapping):
        return {}
    # The results folder is per run, so it can hold an earlier attempt's file: show only the
    # latest attempt's metrics (files written by slurmkit.job() record their attempt).
    info = data.get("_slurmkit")
    if isinstance(info, Mapping) and info.get("attempt") not in (None, st.attempt):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _flat(value: Any) -> Any:
    return json.dumps(value, sort_keys=True) if isinstance(value, (list, dict, tuple)) else value


BASE_COLUMNS = ("collection", "run", "status", "slurm_state", "exit_code", "attempt", "restart", "job_id",
                "start", "end", "runtime_s", "changed", "results", "log")


def rows(project: Project, snapshot: Snapshot, *, now: float | None = None, metrics: bool = True) -> list[dict[str, Any]]:
    """One dict per run in definition order. Params are ``param.<name>``, metrics ``metric.<name>``."""
    c = snapshot.collection
    out = []
    for run in c.runs:
        st = snapshot.runs[run.id]
        folder = results_folder(project, c, st) if st.attempt is not None else None
        row: dict[str, Any] = {
            "collection": c.name,
            "run": run.id,
            "status": st.status,
            "slurm_state": st.state,
            "exit_code": st.exit_code,
            "attempt": st.attempt,
            "restart": st.restart if st.attempt is not None else None,
            "job_id": st.job_id,
            "start": st.start,
            "end": st.end,
            "runtime_s": None if (rt := runtime(st, now)) is None else round(rt, 1),
            "changed": st.changed,
            "results": str(folder) if folder else None,
            "log": (st.intent or {}).get("log"),
        }
        for k, v in run.params.items():
            row[f"param.{k}"] = _flat(v)
        if metrics:
            for k, v in read_metrics(project, c, st).items():
                row[f"metric.{k}"] = _flat(v)
        out.append(row)
    return out


def _columns(table: Iterable[Mapping[str, Any]]) -> list[str]:
    """Every key, first seen first, with all ``param.*`` before all ``metric.*`` (runs differ in both)."""
    cols: list[str] = list(BASE_COLUMNS)
    seen: set[str] = set(cols)
    for row in table:
        for k in row:
            if k not in seen:
                seen.add(k)
                cols.append(k)
    group = lambda k: 2 if k.startswith("metric.") else 1 if k.startswith("param.") else 0  # noqa: E731
    return sorted(cols, key=group)


def to_csv(table: list[Mapping[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_columns(table), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in table:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue()


def to_json(table: list[Mapping[str, Any]]) -> str:
    return json.dumps(table, indent=1, default=str)


# --------------------------------------------------------------------------- the handle


class RunView:
    """One run as its latest attempt left it. Read-only; build new attempts with
    :meth:`LoadedCollection.submit`."""

    def __init__(self, owner: "LoadedCollection", st: RunState):
        self._owner = owner
        self._st = st

    # identity and definition
    @property
    def id(self) -> str:
        return self._st.run

    @property
    def definition(self) -> Run:
        return self._owner.collection.run(self.id)

    @property
    def params(self) -> Mapping[str, Any]:
        return self.definition.params

    # outcome of the latest attempt
    @property
    def status(self) -> str:
        """``ok``, ``timeout``, ``oom``, ``error``, … for a final attempt; else ``new``,
        ``submitting``, ``pending``, ``running``, ``finishing`` or ``unknown``."""
        return self._st.status

    @property
    def slurm_state(self) -> str | None:
        return self._st.state

    @property
    def exit_code(self) -> int | None:
        return self._st.exit_code

    @property
    def signal(self) -> str | None:
        """TERM, USR1 or INT if the job wrapper received one before the command ended."""
        if self._st.signal is not None or not self._st.exit_fact:
            return self._st.signal
        try:
            body = self._owner.store.read_json(self._st.exit_fact)
        except (OSError, ValueError):
            return None
        return body.get("signal") if isinstance(body, Mapping) else None

    @property
    def attempt(self) -> int | None:
        return self._st.attempt

    @property
    def restart(self) -> int:
        return self._st.restart

    @property
    def job_id(self) -> str | None:
        return self._st.job_id

    @property
    def changed(self) -> bool:
        """The definition changed since the latest attempt was submitted."""
        return self._st.changed

    @property
    def active(self) -> bool:
        return self._st.active

    @property
    def ok(self) -> bool:
        return self._st.ok

    @property
    def failed(self) -> bool:
        return self._st.failed

    @property
    def runtime(self) -> float | None:
        """Seconds the latest attempt ran (so far, if it is running)."""
        return runtime(self._st)

    # what the latest attempt ran with, and what it left
    @property
    def resources(self) -> Resources:
        """The resources the latest attempt was submitted with (the definition's if none was)."""
        recorded = (self._st.intent or {}).get("resources")
        if isinstance(recorded, Mapping):
            return Resources.from_dict(recorded)
        from .submit import effective_resources

        return effective_resources(self._owner.project, self._owner.collection, self.id)

    @property
    def log(self) -> Path | None:
        recorded = (self._st.intent or {}).get("log")
        return Path(recorded) if recorded else None

    @property
    def results_dir(self) -> Path | None:
        """The latest attempt's results folder; for a run never submitted, the one its next attempt
        will use (so a script can skip runs whose results already exist)."""
        st, c = self._st, self._owner.collection
        if st.attempt is None:
            if st.run not in c or c.results is None:
                return None
            return self._owner.project.resolve(c.results_dir(c.run(st.run), st.next_attempt))
        return results_folder(self._owner.project, c, st)

    @property
    def metrics(self) -> dict[str, Any]:
        return read_metrics(self._owner.project, self._owner.collection, self._st)

    def log_tail(self, lines: int = 50) -> str:
        """The last ``lines`` lines of the latest attempt's log ('' if there is none yet)."""
        if self.log is None or not self.log.exists():
            return ""
        with open(self.log, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200 * lines))
            text = f.read().decode(errors="replace")
        return "\n".join(text.splitlines()[-lines:])

    def __repr__(self) -> str:
        where = f" job {self.job_id}" if self.job_id else ""
        return f"<RunView {self.id}: {self.status}, attempt {self.attempt}{where}>"


ResourceChange = Union[None, Resources, Mapping[str, Any], Callable[[RunView], Union[None, Resources, Mapping[str, Any]]]]


class LoadedCollection:
    """A collection's definition and the state of its runs, folded when it was loaded."""

    def __init__(self, project: Project, snapshot: Snapshot, backend: Backend | None):
        self.project = project
        self.snapshot = snapshot
        self.backend = backend

    @property
    def collection(self) -> Collection:
        return self.snapshot.collection

    @property
    def name(self) -> str:
        return self.collection.name

    @property
    def store(self):
        from .store import Store

        return Store(self.project.collection_state(self.name))

    @property
    def runs(self) -> list[RunView]:
        """Every run of the definition, in definition order."""
        return [RunView(self, self.snapshot.runs[r.id]) for r in self.collection.runs]

    def run(self, run_id: str) -> RunView:
        if run_id not in self.snapshot.runs:
            raise KeyError(f"{self.name} has no run {run_id!r}")
        return RunView(self, self.snapshot.runs[run_id])

    def counts(self) -> dict[str, int]:
        return self.snapshot.counts()

    def refresh(self) -> "LoadedCollection":
        """Fold the state again (after jobs moved on, or after :meth:`submit`)."""
        from .store import Store
        from .tracker import refresh

        self.snapshot = refresh(self.collection, Store(self.project.collection_state(self.name)), self.backend,
                                write=self.backend is not None)
        return self

    def submit(self, runs: Iterable[RunView | str], *, resources: ResourceChange = None, resume: bool = False,
               dry_run: bool = False):
        """Submit a new attempt of each of ``runs`` (run views or ids) in as few arrays as possible.

        ``resources``: ``None`` uses the definition's; a :class:`Resources` is used as given (e.g.
        ``r.resources.scaled(mem=1.5)``); a dict sets fields over the definition's
        (``{"partition": "bigmem"}``); a function of the run returns one of these.
        ``resume`` sets ``slurmkit.job().resuming`` in the new attempts.
        Active runs are skipped (see the report). Returns a :class:`~slurmkit.submit.SubmitReport`.
        """
        from .submit import SubmitReport, effective_resources, plan_runs, submit

        ids = [r.id if isinstance(r, RunView) else str(r) for r in runs]
        if not ids:
            return SubmitReport("")
        chosen: dict[str, Resources] = {}
        for run_id in ids:
            view = self.run(run_id)
            value = resources(view) if callable(resources) else resources
            base = effective_resources(self.project, self.collection, run_id)
            if value is None:
                chosen[run_id] = base
            elif isinstance(value, Resources):
                chosen[run_id] = value
            elif isinstance(value, Mapping):
                chosen[run_id] = base.replace(**dict(value))
            else:
                raise DefinitionError(f"{run_id}: resources must be None, a Resources, a dict or a function returning one.")
        plan = plan_runs(self.snapshot, self.project, ids, resources=chosen, resume=resume)
        if self.backend is None and not dry_run:
            raise BackendError("SLURM commands (sbatch, squeue) were not found; submit from a cluster login node.")
        report = submit(plan, self.project, self.backend, dry_run=dry_run)
        if not dry_run:
            self.refresh()
        return report

    def rows(self, *, metrics: bool = True) -> list[dict[str, Any]]:
        return rows(self.project, self.snapshot, metrics=metrics)

    def frame(self, *, metrics: bool = True):
        """A pandas DataFrame indexed by run id (``pip install pandas``)."""
        try:
            import pandas as pd
        except ImportError:  # pragma: no cover - depends on the environment
            raise ImportError("frame() needs pandas: pip install pandas (or slurmkit[pandas]).") from None
        table = self.rows(metrics=metrics)
        return pd.DataFrame(table, columns=_columns(table)).set_index("run")

    def __repr__(self) -> str:
        counts = ", ".join(f"{v} {k}" for k, v in self.counts().items())
        return f"<LoadedCollection {self.name}: {len(self.collection.runs)} runs ({counts})>"


def load(target: str, *, project: Project | None = None, backend: Backend | None | str = "auto", write: bool = True) -> LoadedCollection:
    """A collection (by name or definition path) with the current state of its runs.

    ``backend="auto"`` asks SLURM when its commands are available; ``None`` uses the facts alone.
    """
    from .backend import default_backend
    from .store import Store
    from .tracker import refresh
    from .workspace import resolve

    project = project or Project.load()
    collection = resolve(project, target)[0]
    if backend == "auto":
        backend = default_backend()
    snap = refresh(collection, Store(project.collection_state(collection.name)), backend,
                   write=write and backend is not None)
    return LoadedCollection(project, snap, backend)
