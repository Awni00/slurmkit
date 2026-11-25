"""Plan and submit: choose runs, claim attempts, render arrays, call sbatch, bind.

``submit`` is incremental and idempotent: it can stop anywhere (Ctrl-C, a submission limit,
a crash) and running it again continues, because every decision is a claim (design, section 6).
"""

from __future__ import annotations

import os
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ._version import __version__
from .backend.base import Backend, BackendError, SubmitLimitError, SubmitRejected
from .define import OVERRIDE_KEYS, Collection, DefinitionError, Resources
from .fold import RunState, Snapshot
from .project import Project
from .protocol import bind_submitted, claim_attempt, group_bind, job_name, new_token, publish_manifest, void_group
from .render import Task, render_script, render_tasks
from .store import Store
from .workspace import relative_source

__all__ = ["Choice", "Plan", "SubmitReport", "done_checker", "plan_new", "plan_resubmit", "submit"]


@dataclass(frozen=True)
class Choice:
    run: str
    attempt: int
    reason: str
    overrides: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
    snapshot: Snapshot
    chosen: list[Choice] = field(default_factory=list)
    skipped: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    changed: list[str] = field(default_factory=list)

    @property
    def collection(self) -> Collection:
        return self.snapshot.collection


# --------------------------------------------------------------------------- planning


def _at_max(collection: Collection, st: RunState) -> bool:
    """Voided attempts (refused by sbatch, or never submitted) do not count."""
    return collection.max_attempts is not None and st.tries >= collection.max_attempts


def _select(snapshot: Snapshot, runs: Iterable[str] | None) -> list[RunState]:
    if runs is None:
        return list(snapshot.runs.values())
    unknown = [r for r in runs if r not in snapshot.runs]
    if unknown:
        raise DefinitionError(f"{snapshot.collection.name} has no run(s) {', '.join(unknown)}")
    return [snapshot.runs[r] for r in runs]


def plan_new(snapshot: Snapshot, *, runs: Iterable[str] | None = None, include_done: bool = False) -> Plan:
    """Runs that were never submitted (or whose every attempt was void)."""
    plan = Plan(snapshot)
    c = snapshot.collection
    for st in _select(snapshot, runs):
        if st.changed:
            plan.changed.append(st.run)
        if st.active:
            plan.skipped["active"].append(st.run)
        elif st.phase == "new":
            if st.done_file and not include_done:
                plan.skipped["done file exists"].append(st.run)
            elif _at_max(c, st):
                plan.skipped["at max_attempts"].append(st.run)
            else:
                plan.chosen.append(Choice(st.run, st.next_attempt, "new"))
        elif st.ok:
            plan.skipped["completed"].append(st.run)
        elif st.failed:
            plan.skipped[f"failed ({st.cause}); use resubmit"].append(st.run)
        else:
            plan.skipped[st.phase].append(st.run)
    return plan


def plan_resubmit(
    snapshot: Snapshot,
    *,
    runs: Iterable[str] | None = None,
    causes: Iterable[str] | None = None,
    failed: bool = False,
    changed: bool = False,
    overrides: Mapping[str, Any] | None = None,
) -> Plan:
    """Runs to submit again: failed with one of ``causes``, any failure (``failed``), changed
    definitions (``changed``), or named ``runs``. Active runs are never chosen.

    Overrides for each run are the collection's ``retry[cause]`` defaults, then ``overrides``.
    """
    overrides = dict(overrides or {})
    unknown = set(overrides) - OVERRIDE_KEYS
    if unknown:
        raise DefinitionError(f"Unknown override(s) {', '.join(sorted(unknown))}; use {', '.join(sorted(OVERRIDE_KEYS))}.")
    causes = set(causes or ())
    named = runs is not None
    plan = Plan(snapshot)
    c = snapshot.collection
    for st in _select(snapshot, runs):
        if st.changed:
            plan.changed.append(st.run)
        if st.active:
            plan.skipped["active"].append(st.run)
            continue
        wanted = named or (failed and st.failed) or (st.failed and st.cause in causes) or (changed and st.changed)
        if not wanted:
            continue
        if _at_max(c, st):
            plan.skipped["at max_attempts"].append(st.run)
            continue
        reason = "changed" if changed and st.changed else (st.cause or st.phase)
        merged = {**(c.retry.get(st.cause, {}) if st.cause else {}), **overrides}
        plan.chosen.append(Choice(st.run, st.next_attempt, f"resubmit: {reason}", merged))
    return plan


# --------------------------------------------------------------------------- submitting


@dataclass
class Group:
    index: int
    sbatch_args: list[str]
    choices: list[Choice]
    array_id: str | None = None
    outcome: str = "pending"  # submitted | lost | voided | rejected | uncertain | stopped | dry-run
    message: str = ""


@dataclass
class SubmitReport:
    token: str
    groups: list[Group] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)  # another submitter claimed these attempts first
    stopped: str | None = None  # why submission stopped early (e.g. a submission limit)
    remaining: int = 0  # runs not submitted because of an early stop

    @property
    def submitted_runs(self) -> int:
        return sum(len(g.choices) for g in self.groups if g.outcome == "submitted")


def done_checker(project: Project, collection: Collection) -> Callable[[str], bool]:
    """Whether a run's done file exists (only for results folders that do not depend on the attempt)."""
    if not collection.done or not collection.results or "{attempt}" in collection.results:
        return lambda run_id: False

    def check(run_id: str) -> bool:
        folder = collection.results_dir(collection.run(run_id))
        return (project.resolve(folder) / collection.done).exists()

    return check


def _notify_failures(project: Project) -> bool:
    """Whether jobs send ``job_failed`` themselves (a route wants it and ``notify.from`` is "job")."""
    from . import notify

    return notify.mode(project) == "job" and bool(notify.routes(project, "job_failed"))


def _git(root: Path) -> dict[str, Any] | None:
    try:
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        if commit.returncode != 0:
            return None
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True, timeout=10)
        return {"commit": commit.stdout.strip(), "dirty": bool(status.stdout.strip())}
    except (OSError, subprocess.TimeoutExpired):
        return None


def submit(
    plan: Plan,
    project: Project,
    backend: Backend,
    *,
    dry_run: bool = False,
    now: Callable[[], float] = time.time,
    on_group: Callable[[Group], None] | None = None,
) -> SubmitReport:
    """Submit ``plan.chosen`` as arrays, one ``sbatch`` per group of identical resources."""
    collection = plan.collection
    if not plan.snapshot.scheduler_ok and not dry_run:
        raise BackendError("The scheduler could not be asked about running jobs; not submitting (try again).")
    store = Store(project.collection_state(collection.name))
    token = new_token()
    report = SubmitReport(token)

    # Group by the final sbatch arguments; split groups larger than the cluster allows.
    by_args: dict[tuple[str, ...], list[Choice]] = defaultdict(list)
    for choice in plan.chosen:
        run = collection.run(choice.run)
        resources = project.defaults.merged(collection.resources_for(run)).with_overrides(choice.overrides)
        by_args[tuple(resources.sbatch_args())].append(choice)
    limit = project.max_array_size
    for args, choices in by_args.items():
        for i in range(0, len(choices), limit):
            report.groups.append(Group(len(report.groups), list(args), choices[i:i + limit]))
    if dry_run:
        for g in report.groups:
            g.outcome = "dry-run"
        return report

    git = _git(project.root)
    source = relative_source(project, collection)
    notify_failures = _notify_failures(project)
    scripts = project.scripts_dir / collection.name
    sbatch_out = project.log_dir / collection.name / "_sbatch"
    def one(group: Group) -> None:
        if report.stopped:
            group.outcome = "stopped"
            report.remaining += len(group.choices)
            return
        won: list[tuple[Choice, Task]] = []
        for choice in group.choices:
            run = collection.run(choice.run)
            n = choice.attempt
            command = collection.command_line(run)
            results = collection.results_dir(run, n)
            results_abs = str(project.resolve(results)) if results else None
            log = str(project.log_dir / collection.name / run.id / f"a{n}.log")
            details = {
                "reason": choice.reason,
                "source": source,
                "overrides": dict(choice.overrides),
                "params": run.params,
                "spec_hash": collection.spec_hash(run),
                "command": command,
                "sbatch_args": group.sbatch_args,
                "results": results_abs,
                "log": log,
                "git": git,
                "slurmkit": __version__,
                "cluster": os.environ.get("SLURM_CLUSTER_NAME"),
            }
            if claim_attempt(store, run.id, n, token, group.index, details, now=now()):
                won.append((choice, Task(len(won), run.id, n, command, log, results_abs, bool(choice.overrides.get("resume")))))
            else:
                report.lost.append(run.id)
        group.choices = [c for c, _ in won]
        if not won:
            group.outcome = "lost"
            return
        tasks = [t for _, t in won]
        scripts.mkdir(parents=True, exist_ok=True)
        tasks_file = scripts / f"{token}.g{group.index}.tasks.sh"
        script = scripts / f"{token}.g{group.index}.sh"
        tasks_file.write_text(render_tasks(tasks))
        script.write_text(
            render_script(
                collection, token=token, group=group.index, sbatch_args=group.sbatch_args,
                state_dir=store.folder.resolve(), tasks_file=tasks_file.resolve(),
                sbatch_output_dir=sbatch_out.resolve(), project_root=project.root, notify_failures=notify_failures,
            )
        )
        publish_manifest(
            store, token, group.index, [f"{t.run}~a{t.attempt}" for t in tasks], collection=collection.name,
            details={"script": str(script), "tasks_file": str(tasks_file), "sbatch_args": group.sbatch_args, "source": source}, now=now(),
        )
        sbatch_out.mkdir(parents=True, exist_ok=True)
        if group_bind(store, token, group.index) is not None:
            group.outcome, group.message = "voided", "recovery voided this group before sbatch"
            return
        array = f"0-{len(tasks) - 1}" + (f"%{collection.max_parallel}" if collection.max_parallel else "")
        try:
            array_id = backend.submit(str(script), job_name=job_name(collection.name, token, group.index), array=array)
        except SubmitLimitError as exc:
            void_group(store, token, group.index, f"sbatch refused: {exc}")
            group.outcome, group.message = "stopped", str(exc)
            report.stopped = str(exc)
            report.remaining += len(group.choices)
            return
        except SubmitRejected as exc:
            void_group(store, token, group.index, f"sbatch refused: {exc}")
            group.outcome, group.message = "rejected", str(exc)
            return
        except BackendError as exc:
            # The job may exist (e.g. sbatch timed out); recovery decides by looking it up.
            group.outcome, group.message = "uncertain", str(exc)
            return
        group.array_id = array_id
        outcome = bind_submitted(store, token, group.index, array_id)
        if outcome == "bound":
            group.outcome = "submitted"
        else:
            group.outcome = "voided"
            group.message = f"group was decided ({outcome}) while sbatch ran; cancelling {array_id}"
            try:
                backend.cancel([array_id])
            except BackendError as exc:
                group.message += f" (cancel failed: {exc}; the job will not run its command)"
    for group in report.groups:
        one(group)
        if on_group:
            on_group(group)
    return report
