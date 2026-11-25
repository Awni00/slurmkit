"""The finalizer: a tiny job that runs after a submission's arrays and sends the ``final`` summary.

``submit`` adds one per call (``--dependency=afterany:<array ids>``, job name
``<collection>.final``) when a route wants ``final`` and notifications are sent from jobs.
When it runs, it folds the collection:

- every latest attempt ended: claim ``@notify~final~<epoch>`` and send the summary (once);
- some are still active (an earlier or later submission): exit, unless no other finalizer of
  this collection is pending, in which case submit a new one that waits for the active arrays.

Finalizers are never cancelled (``slurmkit cancel`` leaves them, so the summary still arrives).
"""

from __future__ import annotations

import os
import shlex
import sys
import time
from pathlib import Path
from typing import Sequence

from .backend.base import Backend, BackendError
from .define import Collection, Resources
from .fold import Snapshot
from .project import ConfigError, Project

__all__ = ["finalizer_name", "finalizer_resources", "run_finalizer", "submit_finalizer", "wanted"]


def finalizer_name(collection: str) -> str:
    return f"{collection}.final"


def wanted(project: Project) -> bool:
    from . import notify

    setting = (project.config.get("submit") or {}).get("finalizer", True)
    return setting is not False and notify.mode(project) == "job" and bool(notify.routes(project, "final"))


def finalizer_resources(project: Project, collection: Collection) -> Resources:
    """1 CPU, 1 GB, 15 minutes, with the account (and QOS) of the collection; the partition from
    ``[submit.finalizer]``, else the project's ``[defaults]``, else the cluster default."""
    setting = (project.config.get("submit") or {}).get("finalizer", True)
    table = dict(setting) if isinstance(setting, dict) else {}
    merged = project.defaults.merged(collection.resources)
    base = Resources(account=merged.account, qos=merged.qos, partition=project.defaults.partition,
                     cpus=1, mem="1G", time="00:15:00")
    try:
        override = Resources(**{k: (tuple(v) if k == "extra" else v) for k, v in table.items()})
    except TypeError as exc:
        raise ConfigError(f"[submit.finalizer]: {exc}") from None
    return base.merged(override)


def _script(project: Project, collection: Collection, args: Sequence[str]) -> Path:
    out_dir = (project.log_dir / collection.name / "_sbatch").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = f"{Path(collection.source).resolve()}:{collection.name}" if collection.source else collection.name
    lines = [
        "#!/bin/bash",
        f"# slurmkit finalizer for collection {collection.name}. Generated; do not edit.",
        f"#SBATCH --output={out_dir}/final-%A.out",
        "#SBATCH --open-mode=append",
        *[f"#SBATCH {a}" for a in args],
        "",
        f"cd {shlex.quote(str(project.root))} || exit 1",
        f"exec {shlex.quote(sys.executable)} -m slurmkit notify final {shlex.quote(target)} --finalizer",
        "",
    ]
    scripts = project.scripts_dir / collection.name
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / f"final-{int(time.time() * 1000)}-{os.getpid()}.sh"
    path.write_text("\n".join(lines))
    return path


def submit_finalizer(project: Project, collection: Collection, backend: Backend, array_ids: Sequence[str], *, begin_later: bool = False) -> str:
    """Submit a finalizer that waits for ``array_ids`` (and/or 10 minutes). Returns its job id."""
    args = finalizer_resources(project, collection).sbatch_args()
    ids = sorted({str(a).split("_")[0] for a in array_ids if a}, key=lambda x: int(x) if x.isdigit() else 0)
    if ids:
        args.append("--dependency=afterany:" + ":".join(ids))
    if begin_later or not ids:
        args.append("--begin=now+600")
    script = _script(project, collection, args)
    return backend.submit(str(script), job_name=finalizer_name(collection.name), array="0-0")


def _other_finalizer_pending(collection: Collection, backend: Backend, me: str | None) -> bool:
    ids = [i for i in backend.find(finalizer_name(collection.name), time.time() - 30 * 86400) if i != me]
    if not ids:
        return False
    records = backend.query([f"{i}_0" for i in ids], [])
    return any(r.live and r.state == "PENDING" for r in records.values())


def run_finalizer(project: Project, snapshot: Snapshot, backend: Backend | None) -> str:
    """What the finalizer job does. Returns a one-line report (printed to its output file)."""
    from . import notify
    from .store import Store

    store = Store(project.collection_state(snapshot.collection.name))
    if notify.finished(snapshot):
        result, outcome = notify.send_final(project, snapshot, store)
        return f"final summary: {result}" + (f" {outcome}" if outcome else "")
    active = [st for st in snapshot.runs.values() if st.attempt is not None and st.active]
    if not snapshot.scheduler_ok:
        return _again(project, snapshot, backend, [], "the scheduler did not answer")
    return _again(project, snapshot, backend, active, f"{len(active)} runs still active")


def _again(project: Project, snapshot: Snapshot, backend: Backend | None, active: list, why: str) -> str:
    """Leave the summary to a later finalizer: one waiting on ``active``, or one in 10 minutes."""
    if backend is None:
        return f"{why}; no scheduler to resubmit the finalizer"
    me = os.environ.get("SLURM_ARRAY_JOB_ID") or os.environ.get("SLURM_JOB_ID")
    try:
        if _other_finalizer_pending(snapshot.collection, backend, me):
            return f"{why}; another finalizer is waiting"
        ids = [st.job_id for st in active if st.job_id]
        job = submit_finalizer(project, snapshot.collection, backend, ids, begin_later=any(st.job_id is None for st in active))
    except BackendError as exc:
        return f"{why}; could not submit a new finalizer: {exc}"
    return f"{why}; submitted finalizer {job}"
