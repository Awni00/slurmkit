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
from .define import Collection, DefinitionError, Resources
from .fold import STATUS_ORDER, RunState, Snapshot, status_matches
from .project import Project
from .protocol import bind_submitted, claim_attempt, group_bind, job_name, new_token, publish_manifest, void_group
from .render import Task, render_script, render_tasks
from .store import Store
from .workspace import relative_source

__all__ = ["Choice", "Plan", "SubmitReport", "effective_resources", "plan_new", "plan_runs", "select", "submit"]


@dataclass(frozen=True)
class Choice:
    run: str
    attempt: int
    reason: str
    resources: Resources  # what the attempt is submitted with (project defaults, definition, changes)
    resume: bool = False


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


def effective_resources(project: Project, collection: Collection, run_id: str) -> Resources:
    """The project's defaults, then the collection's resources, then the run's."""
    return project.defaults.merged(collection.resources_for(collection.run(run_id)))


def _states(snapshot: Snapshot, runs: Iterable[str] | None) -> list[RunState]:
    if runs is None:
        return list(snapshot.runs.values())
    runs = list(dict.fromkeys(runs))
    unknown = [r for r in runs if r not in snapshot.runs]
    if unknown:
        raise DefinitionError(f"{snapshot.collection.name} has no run(s) {', '.join(unknown)}")
    return [snapshot.runs[r] for r in runs]


def select(snapshot: Snapshot, *, runs: Iterable[str] | None = None, statuses: Iterable[str] | None = None,
           changed: bool = False) -> list[str]:
    """Run ids matching every criterion given: named ``runs``, a status in ``statuses`` (also
    ``failed`` and ``active``), and changed since their last submission (``changed``)."""
    statuses = set(statuses or ())
    unknown = statuses - set(STATUS_ORDER) - {"failed", "active"}
    if unknown:
        raise DefinitionError(f"Unknown status(es) {', '.join(sorted(unknown))}; use {', '.join(STATUS_ORDER)}, failed or active.")
    return [st.run for st in _states(snapshot, runs)
            if (not statuses or status_matches(st, statuses)) and (not changed or st.changed)]


def plan_new(snapshot: Snapshot, project: Project, *, runs: Iterable[str] | None = None) -> Plan:
    """Runs that were never submitted (or whose every attempt was void)."""
    plan = Plan(snapshot)
    c = snapshot.collection
    for st in _states(snapshot, runs):
        if st.changed:
            plan.changed.append(st.run)
        if st.active:
            plan.skipped["active"].append(st.run)
        elif st.phase == "new":
            plan.chosen.append(Choice(st.run, st.next_attempt, "new", effective_resources(project, c, st.run)))
        elif st.ok:
            plan.skipped["completed"].append(st.run)
        elif st.failed:
            plan.skipped[f"{st.status}; use resubmit"].append(st.run)
        else:
            plan.skipped[st.phase].append(st.run)
    return plan


def plan_runs(
    snapshot: Snapshot,
    project: Project,
    runs: Iterable[str],
    *,
    resources: Mapping[str, Resources] | None = None,
    resume: bool = False,
) -> Plan:
    """A new attempt of each of ``runs`` (active runs are skipped), with ``resources[run]`` if
    given, else the definition's resources."""
    plan = Plan(snapshot)
    c = snapshot.collection
    resources = resources or {}
    for st in _states(snapshot, runs):
        if st.changed:
            plan.changed.append(st.run)
        if st.active:
            plan.skipped["active"].append(st.run)
            continue
        reason = "new" if st.phase == "new" else ("changed" if st.changed else st.status)
        res = resources.get(st.run) or effective_resources(project, c, st.run)
        plan.chosen.append(Choice(st.run, st.next_attempt, reason, res, resume))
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
    finalizer: str | None = None  # job id of the job that sends the final summary
    finalizer_error: str | None = None
    skipped: dict[str, list[str]] = field(default_factory=dict)

    @property
    def submitted_runs(self) -> int:
        return sum(len(g.choices) for g in self.groups if g.outcome == "submitted")

    @property
    def ok(self) -> bool:
        """Nothing was refused, uncertain or stopped early."""
        return not self.stopped and not any(g.outcome in ("rejected", "uncertain") for g in self.groups)

    def __str__(self) -> str:
        lines = []
        for g in self.groups:
            what = f"array {g.array_id}" if g.array_id else g.outcome
            lines.append(f"{g.outcome} {what}: {len(g.choices)} run(s) [{' '.join(g.sbatch_args)}]"
                         + (f" - {g.message}" if g.message else ""))
        for reason, names in self.skipped.items():
            lines.append(f"skipped {len(names)} {reason}: {', '.join(names[:5])}" + (" …" if len(names) > 5 else ""))
        if self.stopped:
            lines.append(f"stopped: {self.stopped} ({self.remaining} run(s) left)")
        if self.finalizer:
            lines.append(f"finalizer {self.finalizer} will send the final summary")
        if self.finalizer_error:
            lines.append(f"no finalizer: {self.finalizer_error}")
        return "\n".join(lines) or "nothing to submit"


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
    finalize: bool = True,
    now: Callable[[], float] = time.time,
    on_group: Callable[[Group], None] | None = None,
) -> SubmitReport:
    """Submit ``plan.chosen`` as arrays, one ``sbatch`` per group of identical resources, then (if
    a notification route is set) the finalizer that sends this submission's summary."""
    from .workspace import check_source

    collection = plan.collection
    check_source(project, collection)
    if not plan.snapshot.scheduler_ok and not dry_run:
        raise BackendError("The scheduler could not be asked about running jobs; not submitting (try again).")
    store = Store(project.collection_state(collection.name))
    token = new_token()
    report = SubmitReport(token, skipped={k: v for k, v in plan.skipped.items() if v})

    # Group by the final sbatch arguments; split groups larger than the cluster allows.
    by_args: dict[tuple[str, ...], list[Choice]] = defaultdict(list)
    for choice in plan.chosen:
        by_args[tuple(choice.resources.sbatch_args())].append(choice)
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
    scripts = project.scripts_dir / collection.name
    sbatch_out = project.log_dir / collection.name / "_sbatch"
    if any(ch.isspace() for ch in str(sbatch_out.resolve())):
        # #SBATCH lines are not parsed like shell words, so a space would cut the --output path.
        raise DefinitionError(f"The log folder {project.log_dir} contains a space; set [paths] log_dir to a path without one.")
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
                "resources": choice.resources.to_dict(),
                "resume": choice.resume,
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
                won.append((choice, Task(len(won), run.id, n, command, log, results_abs, choice.resume)))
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
                sbatch_output_dir=sbatch_out.resolve(), project_root=project.root,
            )
        )
        if not publish_manifest(
            store, token, group.index, [f"{t.run}~a{t.attempt}" for t in tasks], collection=collection.name,
            details={"script": str(script), "tasks_file": str(tasks_file), "sbatch_args": group.sbatch_args, "source": source}, now=now(),
        ):
            # The manifest could not be written (or a stale one has this name): recovery voids
            # the claimed attempts later; nothing is submitted.
            group.outcome, group.message = "lost", "could not record the submission group"
            return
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
    submitted = [g.array_id for g in report.groups if g.outcome == "submitted" and g.array_id]
    if finalize and submitted:
        from .finalizer import submit_finalizer, wanted

        if wanted(project):
            try:
                report.finalizer = submit_finalizer(project, collection, backend, submitted, token)
            except BackendError as exc:
                report.finalizer_error = str(exc)
    return report
