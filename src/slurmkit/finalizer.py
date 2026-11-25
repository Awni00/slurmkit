"""The finalizer: a tiny job that runs after a submission's arrays and sends its summary.

``submit`` adds one per submission when a notification route is set
(``--dependency=afterany:<array ids>``, job name ``<collection>.final``). When it runs, it folds
the collection until the submission's runs have all ended (accounting can lag the end of a job
by a few seconds), for at most :data:`WAIT` seconds, then sends the summary of those runs once.
Finalizers are never cancelled (``slurmkit cancel`` leaves them, so the summary still arrives).
"""

from __future__ import annotations

import shlex
import sys
import time
from pathlib import Path
from typing import Sequence

from .backend.base import Backend
from .define import Collection, Resources
from .project import ConfigError, Project

__all__ = ["finalizer_name", "finalizer_resources", "run_finalizer", "submit_finalizer", "wanted"]

WAIT = 600.0  # seconds a finalizer waits for its runs' final states before it sends anyway
POLL = 30.0


def finalizer_name(collection: str) -> str:
    return f"{collection}.final"


def wanted(project: Project) -> bool:
    from . import notify

    setting = (project.config.get("submit") or {}).get("finalizer", True)
    return setting is not False and bool(notify.routes(project))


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


def _script(project: Project, collection: Collection, args: Sequence[str], token: str) -> Path:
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
        f"exec {shlex.quote(sys.executable)} -m slurmkit notify final {shlex.quote(target)} --token {shlex.quote(token)}",
        "",
    ]
    scripts = project.scripts_dir / collection.name
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / f"{token}.final.sh"
    path.write_text("\n".join(lines))
    return path


def submit_finalizer(project: Project, collection: Collection, backend: Backend, array_ids: Sequence[str], token: str) -> str:
    """Submit the finalizer of submission ``token``, waiting for ``array_ids``. Returns its job id."""
    args = finalizer_resources(project, collection).sbatch_args()
    ids = sorted({str(a).split("_")[0] for a in array_ids if a}, key=lambda x: int(x) if x.isdigit() else 0)
    args.append("--dependency=afterany:" + ":".join(ids))
    script = _script(project, collection, args, token)
    return backend.submit(str(script), job_name=finalizer_name(collection.name), array="0-0")


def run_finalizer(project: Project, collection: Collection, token: str, backend: Backend | None, *,
                  wait: float = WAIT, poll: float = POLL, sleep=time.sleep, clock=time.time) -> str:
    """What the finalizer job does. Returns a one-line report (printed to its output file)."""
    from . import notify
    from .store import Store
    from .tracker import refresh

    if backend is None:
        return f"SLURM commands not found here; summary not sent (`slurmkit notify final {collection.name}` sends one)"
    store = Store(project.collection_state(collection.name))
    deadline = clock() + wait
    while True:
        snap = refresh(collection, store, backend)
        mine = [st for st in snap.runs.values() if (st.intent or {}).get("token") == token]
        if snap.scheduler_ok and not any(st.active for st in mine):
            break
        if clock() >= deadline:
            break
        sleep(poll)
    outcome = notify.send_summary(project, snap, store, token)
    if outcome is None:
        return "summary already sent"
    return f"summary of {len(mine)} run(s): {outcome}"
