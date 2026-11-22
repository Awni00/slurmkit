"""One row per run: params, state, cause, timing and metrics, as CSV, JSON or a pandas DataFrame.

::

    import slurmkit
    df = slurmkit.load("lr-sweep-v1").frame()        # or a path to the definition file
"""

from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .backend.base import Backend
from .define import Collection
from .fold import RunState, Snapshot
from .project import Project
from .ui import parse_stamp

__all__ = ["Results", "load", "rows", "runtime", "to_csv", "to_json"]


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
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _flat(value: Any) -> Any:
    return json.dumps(value, sort_keys=True) if isinstance(value, (list, dict, tuple)) else value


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
            "status": st.cause if st.phase == "final" else st.phase,
            "phase": st.phase,
            "state": st.state,
            "cause": st.cause,
            "attempt": st.attempt,
            "restart": st.restart if st.attempt is not None else None,
            "job_id": st.job_id,
            "exit_code": st.exit_code,
            "start": st.start,
            "end": st.end,
            "runtime_s": None if (rt := runtime(st, now)) is None else round(rt, 1),
            "changed": st.changed,
            "results": str(folder) if folder else None,
            "tags": ",".join(run.tags),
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
    cols: list[str] = []
    seen: set[str] = set()
    for row in table:
        for k in row:
            if k not in seen:
                seen.add(k)
                cols.append(k)
    group = lambda k: 2 if k.startswith("metric.") else 1 if k.startswith("param.") else 0  # noqa: E731
    return sorted(cols, key=group)


def to_csv(table: list[Mapping[str, Any]], delimiter: str = ",") -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_columns(table), delimiter=delimiter, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in table:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue()


def to_json(table: list[Mapping[str, Any]]) -> str:
    return json.dumps(table, indent=1, default=str)


@dataclass
class Results:
    project: Project
    snapshot: Snapshot

    @property
    def collection(self) -> Collection:
        return self.snapshot.collection

    def rows(self, *, metrics: bool = True) -> list[dict[str, Any]]:
        return rows(self.project, self.snapshot, metrics=metrics)

    def frame(self, *, metrics: bool = True):
        """A pandas DataFrame indexed by run id (``pip install pandas``)."""
        try:
            import pandas as pd
        except ImportError:  # pragma: no cover - depends on the environment
            raise ImportError("Results.frame() needs pandas: pip install pandas (or slurmkit[pandas]).") from None
        table = self.rows(metrics=metrics)
        return pd.DataFrame(table, columns=_columns(table)).set_index("run")


def load(target: str, *, project: Project | None = None, backend: Backend | None | str = "auto", write: bool = True) -> Results:
    """Fold a collection (by name or definition path) and return its :class:`Results`.

    ``backend="auto"`` asks SLURM when its commands are available; ``None`` uses the facts alone.
    """
    from .backend import default_backend
    from .submit import done_checker
    from .store import Store
    from .tracker import refresh
    from .workspace import resolve

    project = project or Project.load()
    collection = resolve(project, target)[0]
    if backend == "auto":
        backend = default_backend()
    snap = refresh(collection, Store(project.collection_state(collection.name)), backend,
                   done_exists=done_checker(project, collection), write=write and backend is not None)
    return Results(project, snap)
