"""``slurmkit run``: run one run in the foreground with the same wrapper, for debugging.

Nothing is recorded in the collection's state: the wrapper's facts go to a scratch folder, and
by default so do the run's results, so a debug run never looks like (or overwrites) a real one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .define import Collection
from .project import Project
from .protocol import new_token
from .render import Task, render_script, render_tasks

__all__ = ["run_local"]


def run_local(collection: Collection, project: Project, run_id: str, *, real_results: bool = False, keep: bool = False) -> tuple[int, Path]:
    """Run ``run_id`` now, here. Returns (exit status, scratch folder)."""
    run = collection.run(run_id)
    token = new_token()
    scratch = project.root / ".slurmkit" / "tmp" / f"run-{run_id}-{token}"
    state = scratch / "state"
    state.mkdir(parents=True)
    if real_results and collection.results:
        results = str(project.resolve(collection.results_dir(run, 1)))
    else:
        results = str(scratch / "results")
    tasks_file = scratch / "tasks.sh"
    tasks_file.write_text(render_tasks([Task(0, run.id, 1, collection.command_line(run), "/dev/stdout", results)]))
    script = scratch / "job.sh"
    script.write_text(
        render_script(collection, token=token, group=0, sbatch_args=[], state_dir=state.resolve(), tasks_file=tasks_file.resolve(),
                      sbatch_output_dir=scratch.resolve(), project_root=project.root)
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("SLURM_")}
    env.update({"SLURM_ARRAY_JOB_ID": "local", "SLURM_ARRAY_TASK_ID": "0"})
    try:
        status = subprocess.run(["bash", str(script)], env=env).returncode
    except KeyboardInterrupt:
        status = 130
    if not keep and not real_results:
        shutil.rmtree(scratch, ignore_errors=True)
    return status, scratch
