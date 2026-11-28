"""Command line (design, section 9): a thin layer over the library. Plain text, ANSI colour on
terminals, ``--json`` on every command; errors are one line (exit 1), usage errors exit 2."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from . import facts, notify
from ._version import __version__
from .backend import default_backend
from .backend.base import Backend, BackendError
from .define import RESOURCE_FIELDS, Collection, DefinitionError
from .finalizer import run_finalizer
from .fold import RunState, Snapshot, status_matches, status_rank
from .project import CONFIG_DIR, CONFIG_FILE, ConfigError, Project, find_root
from .results import read_metrics, rows as result_rows, runtime, to_csv, to_json
from .store import Store, StoreError
from .submit import Plan, SubmitReport, effective_resources, plan_new, plan_runs, select, submit
from .tracker import refresh
from .ui import Style, duration, table
from .workspace import collection_names, relative_source, resolve

__all__ = ["main"]

# Tests replace this to run the commands against a fake or local scheduler.
make_backend: Callable[[], Backend | None] = default_backend

_ERRORS = (DefinitionError, ConfigError, BackendError, StoreError)


class CommandError(Exception):
    """A one-line error for the user."""


# --------------------------------------------------------------------------- helpers


class Out:
    def __init__(self, args: argparse.Namespace):
        self.json = getattr(args, "json", False)
        self.style = Style(sys.stdout, enabled=False if getattr(args, "no_color", False) or self.json else None)
        self.err_style = Style(sys.stderr, enabled=False if getattr(args, "no_color", False) else None)

    def print(self, *parts: Any) -> None:
        if not self.json:
            print(*parts)

    def warn(self, message: str) -> None:
        print(self.err_style(f"warning: {message}", "warn"), file=sys.stderr)

    def emit(self, data: Any) -> None:
        if self.json:
            print(json.dumps(data, indent=1, default=str))


def _project() -> Project:
    return Project.load()


def _fold(project: Project, collection: Collection, out: Out | None, *, write: bool = True) -> tuple[Snapshot, Store]:
    backend = make_backend()
    store = Store(project.collection_state(collection.name))
    snap = refresh(collection, store, backend, write=write and backend is not None)
    if backend is None:
        snap.warnings.append("SLURM commands not found here; showing recorded state only")
    if out is not None:
        for w in snap.warnings:
            out.warn(f"{collection.name}: {w}")
    return snap, store


def _counts(snap: Snapshot) -> dict[str, int]:
    return snap.counts()


def _counts_text(counts: dict[str, int], style: Style) -> str:
    return ", ".join(style(f"{v} {k}", k) for k, v in counts.items())


def _bar(counts: dict[str, int], style: Style, width: int = 20) -> str:
    total = sum(counts.values()) or 1
    ok = counts.get("ok", 0)
    live = sum(counts.get(k, 0) for k in ("running", "finishing", "pending", "submitting"))
    bad = total - ok - live - counts.get("new", 0)
    cells = [("ok", round(width * ok / total)), ("running", round(width * live / total)), ("bad", round(width * bad / total))]
    used = sum(n for _, n in cells)
    text = "".join(style("█" * n, key) for key, n in cells if n) + style("░" * max(0, width - used), "dim")
    return text if style.enabled else ""


def _split(values: Sequence[str] | None) -> list[str] | None:
    if not values:
        return None
    out = []
    for v in values:
        out.extend(x for x in v.split(",") if x)
    return out


def _git_head(root: Path) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _confirm(question: str, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise CommandError(f"{question} Not a terminal: pass --yes to confirm.")
    answer = input(f"{question} [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        raise CommandError("Cancelled.")


# --------------------------------------------------------------------------- init / new


_CONFIG_TEMPLATE = """\
# slurmkit project configuration. Docs: https://github.com/awni00/slurmkit

# Resources every collection starts from (a collection's own resources override these).
[defaults]
{defaults}
# Where facts and logs live (defaults: .slurmkit/state and .slurmkit/logs). On clusters with a
# file-count quota on $HOME, point these at project or scratch space.
[paths]
{paths}
# Submission settings.
# [submit]
# max_array_size = 1000             # the cluster's limit on tasks per array
# finalizer = {{ partition = "day" }} # where the job that sends the final summary runs

# Notifications: each submission's summary, sent when its jobs end. Personal routes (webhook
# URLs are secrets) belong in ~/.config/slurmkit/config.toml; routes here add to those.
# [[notify.routes]]
# type = "slack"                    # slack | discord | webhook | command
# url_env = "SLACK_WEBHOOK_URL"     # or url = "https://hooks.slack.com/services/..."
"""

_GITIGNORE = "state/\nlogs/\nscripts/\ntmp/\n"


def _toml_value(value: str) -> str:
    return json.dumps(value)


def cmd_init(args: argparse.Namespace, out: Out) -> int:
    root = Path(args.path or ".").resolve()
    config = root / CONFIG_DIR / CONFIG_FILE
    if config.exists() and not args.force:
        raise CommandError(f"{config} already exists (use --force to overwrite).")
    account, partition, state_dir, log_dir = args.account, args.partition, args.state_dir, args.log_dir
    defaults = "".join(f"{k} = {_toml_value(v)}\n" for k, v in (("account", account), ("partition", partition)) if v)
    defaults = defaults or '# account = "my-lab"\n# partition = "day"\n'
    paths = "".join(f"{k} = {_toml_value(v)}\n" for k, v in (("state_dir", state_dir), ("log_dir", log_dir)) if v)
    paths = paths or '# state_dir = "/path/to/project-space/slurmkit/state"\n# log_dir = "/path/to/project-space/slurmkit/logs"\n'
    (root / CONFIG_DIR).mkdir(parents=True, exist_ok=True)
    config.write_text(_CONFIG_TEMPLATE.format(defaults=defaults, paths=paths))
    ignore = root / CONFIG_DIR / ".gitignore"
    if not ignore.exists():
        ignore.write_text(_GITIGNORE)
    project = Project.at(root)
    warnings = []
    if project.under_home():
        warnings.append("state or logs are under $HOME; on clusters with a file-count quota there, set [paths] in "
                        f"{config.relative_to(root)} to project or scratch space")
    for w in warnings:
        out.warn(w)
    out.print(f"Created {config}")
    out.print("Next: slurmkit new experiments/first/collection.py")
    out.emit({"config": str(config), "warnings": warnings})
    return 0


_NEW_TEMPLATE = '''\
"""{name}: describe the sweep here."""

from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="{name}",
    # Jobs start in the project root. Params are appended as flags:
    #   python {script} --lr 0.001 --seed 0
    command=["python", "{script}"],
    resources=Resources(time="01:00:00", mem="8G", cpus=4),
    setup=[
        # "module load miniconda",
        # "conda activate myenv",
    ],
    results="results/{{collection}}/{{run}}",   # SLURMKIT_RESULTS_DIR in the job
    done="final.json",                          # written by slurmkit.job().done(...)
    metrics="metrics.json",                     # written by slurmkit.job().log_metrics(...)
    runs=[
        Run(f"lr{{p['lr']:g}}-s{{p['seed']}}", p)
        for p in grid(lr=[1e-3, 1e-2], seed=range(2))
    ],
)
'''


def cmd_new(args: argparse.Namespace, out: Out) -> int:
    path = Path(args.path)
    if path.suffix != ".py":
        path = path / "collection.py"
    if path.exists() and not args.force:
        raise CommandError(f"{path} already exists (use --force to overwrite).")
    name = args.name or (path.parent.name if path.stem == "collection" else path.stem)
    name = "".join(ch if ch.isalnum() or ch in "._+=-" else "-" for ch in name) or "my-sweep"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Jobs cd to the project root, so the command names train.py relative to it.
    root = find_root(path.parent) or Path.cwd()
    folder = path.parent.resolve()
    script = (folder / "train.py").relative_to(root).as_posix() if folder.is_relative_to(root) else str(folder / "train.py")
    path.write_text(_NEW_TEMPLATE.format(name=name, script=script))
    out.print(f"Wrote {path}")
    out.print(f"Next: edit it, then slurmkit submit {path} --dry-run")
    out.emit({"path": str(path), "name": name})
    return 0


# --------------------------------------------------------------------------- plan / submit / resubmit


def _check_file_name(collection: Collection, out: Out) -> None:
    """A definition file named like a standard-library module (``collections.py``, ``json.py``)
    breaks ``python`` started in its folder: the file shadows the module."""
    stem = Path(collection.source).stem if collection.source else None
    if stem and stem in getattr(sys, "stdlib_module_names", ()):
        out.warn(f"{collection.source}: the name {stem}.py shadows Python's {stem} module for programs started in that folder; rename it")


def _plan_data(plan: Plan, report: SubmitReport) -> dict[str, Any]:
    return {
        "collection": plan.collection.name,
        "submit": [{"run": c.run, "attempt": c.attempt, "reason": c.reason, "resume": c.resume} for c in plan.chosen],
        "skipped": {k: v for k, v in plan.skipped.items() if v},
        "changed": plan.changed,
        "groups": [{"sbatch_args": g.sbatch_args, "runs": [c.run for c in g.choices]} for g in report.groups],
    }


def _print_plan(plan: Plan, report: SubmitReport, out: Out, verb: str) -> None:
    s = out.style
    c = plan.collection
    out.print(s(c.name, "bold") + f"  ({len(c.runs)} runs)")
    if plan.chosen:
        reasons: dict[str, int] = {}
        for ch in plan.chosen:
            reasons[ch.reason] = reasons.get(ch.reason, 0) + 1
        detail = ", ".join(f"{n} {r}" for r, n in reasons.items())
        out.print(f"  {verb} {s(len(plan.chosen), 'bold')}  ({detail}) in {len(report.groups)} array(s):")
        for g in report.groups:
            names = [ch.run for ch in g.choices]
            shown = ", ".join(names[:4]) + (f", … ({len(names)})" if len(names) > 4 else "")
            out.print(f"    {' '.join(g.sbatch_args) or '(cluster defaults)'}  ×{len(names)}  {s(shown, 'dim')}")
        resuming = [ch.run for ch in plan.chosen if ch.resume]
        if resuming:
            shown = ", ".join(resuming[:5]) + (f", … ({len(resuming)})" if len(resuming) > 5 else "")
            out.print(f"  {len(resuming)} marked resuming (slurmkit.job().resuming is true): {s(shown, 'dim')}")
    else:
        out.print(f"  nothing to {verb.split()[0]}")
    for reason, names in plan.skipped.items():
        if names:
            shown = ", ".join(names[:5]) + (f", … ({len(names)})" if len(names) > 5 else "")
            out.print(s(f"  skip {len(names)} {reason}: {shown}", "dim"))
    if plan.changed:
        shown = ", ".join(plan.changed[:5]) + (f", … ({len(plan.changed)})" if len(plan.changed) > 5 else "")
        out.print(s(f"  {len(plan.changed)} changed since their last submission: {shown}", "warn"))
        out.print(s(f"    to rerun them: slurmkit resubmit {c.name} --changed", "dim"))


def _do_submit(project: Project, plan: Plan, out: Out, dry_run: bool, verb: str) -> dict[str, Any]:
    backend = make_backend()
    if backend is None and not dry_run:
        raise CommandError("SLURM commands (sbatch, squeue) were not found; run this on a cluster login node.")
    s = out.style

    def on_group(g):
        names = [ch.run for ch in g.choices]
        colour = {"submitted": "ok", "dry-run": "dim"}.get(g.outcome, "bad")
        what = f"array {g.array_id}" if g.array_id else g.outcome
        out.print(f"  {s(g.outcome, colour)} {what}: {len(names)} run(s)" + (f" - {g.message}" if g.message else ""))

    report = submit(plan, project, backend, dry_run=dry_run, on_group=None if dry_run else on_group)
    data = _plan_data(plan, report)
    data["groups"] = [{"sbatch_args": g.sbatch_args, "runs": [c.run for c in g.choices], "outcome": g.outcome,
                       "array_id": g.array_id, "message": g.message} for g in report.groups]
    data.update(token=report.token, lost=report.lost, stopped=report.stopped, remaining=report.remaining, finalizer=report.finalizer)
    if report.lost:
        out.warn(f"{len(report.lost)} run(s) were claimed by another submit at the same time: {', '.join(report.lost[:5])}")
    if report.finalizer:
        out.print(s(f"  finalizer {report.finalizer} will send the summary when these jobs end", "dim"))
    if report.finalizer_error:
        out.warn(f"could not submit the finalizer ({report.finalizer_error}); `slurmkit notify final {plan.collection.name}` sends a summary by hand")
    if report.stopped:
        out.print(s(f"  stopped: {report.stopped}", "warn"))
        out.print(f"  {report.remaining} run(s) left; run `slurmkit {verb}` again later to continue.")
    if not dry_run and report.groups:
        out.print(f"  {verb}ted {report.submitted_runs} run(s)" if verb == "submit" else f"  resubmitted {report.submitted_runs} run(s)")
    return data


def _exit_code(datas: list[dict[str, Any]]) -> int:
    bad = any(g.get("outcome") in ("rejected", "uncertain") for d in datas for g in d.get("groups", []))
    stopped = any(d.get("stopped") for d in datas)
    return 1 if bad or stopped else 0


def cmd_submit(args: argparse.Namespace, out: Out) -> int:
    project = _project()
    datas = []
    for c in resolve(project, args.target, many=True):
        _check_file_name(c, out)
        snap, _ = _fold(project, c, out, write=not args.dry_run)  # a dry run records nothing
        plan = plan_new(snap, project, runs=_split(args.runs))
        report = submit(plan, project, make_backend(), dry_run=True) if plan.chosen else SubmitReport("")
        _print_plan(plan, report, out, "submit" if not args.dry_run else "would submit")
        if plan.chosen:
            datas.append(_do_submit(project, plan, out, args.dry_run, "submit"))
        else:
            datas.append(_plan_data(plan, report))
    out.emit(datas)
    return _exit_code(datas)


_INT_FIELDS = ("cpus", "nodes", "ntasks")


def _parse_set(pairs: Sequence[str] | None) -> dict[str, Any]:
    """``--set mem=64G time=08:00:00``: absolute resource values."""
    changes: dict[str, Any] = {}
    for pair in pairs or ():
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise CommandError(f"--set expects KEY=VALUE, got {pair!r}")
        if key not in RESOURCE_FIELDS - {"extra"}:
            raise CommandError(f"--set: unknown key {key!r}; use {', '.join(sorted(RESOURCE_FIELDS - {'extra'}))}")
        if key in ("mem", "time") and value[:1] in ("x", "*") and value[1:2].isdigit():
            raise CommandError(f"--set {pair}: values are absolute. To scale what each run's last attempt had, "
                               "use the Python API: c.submit(runs, resources=lambda r: r.resources.scaled(mem=1.5))")
        if key in _INT_FIELDS:
            if not value.isdigit():
                raise CommandError(f"--set {key} expects a whole number, got {value!r}")
            changes[key] = int(value)
        else:
            changes[key] = value
    return changes


def cmd_resubmit(args: argparse.Namespace, out: Out) -> int:
    runs, statuses = _split(args.runs), _split(args.status)
    if not (runs or statuses or args.changed):
        raise CommandError("Say what to resubmit: --runs a,b | --status timeout,oom (or failed) | --changed; they combine.")
    changes = _parse_set(args.set)
    project = _project()
    c = resolve(project, args.target)[0]
    snap, _ = _fold(project, c, out, write=not args.dry_run)  # a dry run records nothing
    chosen = select(snap, runs=runs, statuses=statuses, changed=args.changed)
    resources = {r: effective_resources(project, c, r).replace(**changes) for r in chosen}
    plan = plan_runs(snap, project, chosen, resources=resources, resume=args.resume)
    report = submit(plan, project, make_backend(), dry_run=True) if plan.chosen else SubmitReport("")
    _print_plan(plan, report, out, "resubmit" if not args.dry_run else "would resubmit")
    data = _do_submit(project, plan, out, args.dry_run, "resubmit") if plan.chosen else _plan_data(plan, report)
    out.emit(data)
    return _exit_code([data])


def cmd_run(args: argparse.Namespace, out: Out) -> int:
    from .runner import run_local

    project = _project()
    c = resolve(project, args.target)[0]
    if args.run not in c:
        raise CommandError(f"{c.name} has no run {args.run!r}")
    status, scratch = run_local(c, project, args.run, real_results=args.real_results, keep=args.keep)
    if args.keep:
        out.print(out.style(f"scratch folder: {scratch}", "dim"))
    out.emit({"run": args.run, "status": status, "scratch": str(scratch)})
    return status


# --------------------------------------------------------------------------- status / show / logs / results


def _status_line(name: str, snap: Snapshot | None, style: Style, error: str | None = None) -> list[str]:
    if snap is None:
        return [name, "", style(error or "?", "warn"), ""]
    counts = _counts(snap)
    return [name, str(len(snap.runs)), _counts_text(counts, style), _bar(counts, style)]


def _summary(project: Project, snap: Snapshot, store: Store) -> dict[str, Any]:
    c = snap.collection
    counts = _counts(snap)
    failed: dict[str, list[str]] = {}
    for st in snap.runs.values():
        if st.failed:
            failed.setdefault(st.status, []).append(st.run)
    failed = dict(sorted(failed.items(), key=lambda kv: status_rank(kv[0])))
    active = [st for st in snap.runs.values() if st.active]
    commits = {((st.intent or {}).get("git") or {}).get("commit") for st in active} - {None}
    head = _git_head(project.root) if commits else None
    sent = notify.sent_notifications(store)
    return {
        "collection": c.name,
        "source": relative_source(project, c),
        "runs": len(snap.runs),
        "counts": counts,
        "failed": failed,
        "changed": [st.run for st in snap.runs.values() if st.changed],
        "orphans": sorted(snap.orphans),
        "code_changed": bool(head and commits and commits != {head}),
        "notifications": sent[-5:],
        "notification_errors": sum(1 for b in sent for v in (b.get("outcome") or {}).values() if str(v).startswith("error")),
        "warnings": snap.warnings,
    }


def cmd_status(args: argparse.Namespace, out: Out) -> int:
    project = _project()
    s = out.style
    if not args.target:
        names = collection_names(project)
        if not names:
            out.print("No collections submitted yet. Start with: slurmkit new PATH, then slurmkit submit PATH")
            out.emit([])
            return 0
        lines, data = [], []
        for name in names:
            try:
                c = resolve(project, name)[0]
                snap, _ = _fold(project, c, None)
                lines.append(_status_line(name, snap, s))
                data.append({"collection": name, "runs": len(snap.runs), "counts": _counts(snap), "warnings": snap.warnings})
            except _ERRORS as exc:
                lines.append(_status_line(name, None, s, str(exc)))
                data.append({"collection": name, "error": str(exc)})
        out.print(table(lines, ["collection", "runs", "status", ""], s))
        out.emit(data)
        return 0
    project_data = []
    for c in resolve(project, args.target, many=True):
        snap, store = _fold(project, c, out)
        info = _summary(project, snap, store)
        project_data.append(info)
        out.print(s(c.name, "bold") + (s(f"  ({info['source']})", "dim") if info["source"] else ""))
        out.print(f"  {info['runs']} runs: {_counts_text(info['counts'], s)}  {_bar(info['counts'], s)}".rstrip())
        for cause, names in info["failed"].items():
            shown = ", ".join(names[:5]) + (f", … ({len(names)})" if len(names) > 5 else "")
            out.print(f"  {s(cause, cause)}: {shown}")
        if info["failed"]:
            out.print(s(f"  resubmit: slurmkit resubmit {c.name} --status {','.join(info['failed'])}", "dim"))
        if info["changed"]:
            out.print(s(f"  {len(info['changed'])} run(s) changed since submission (slurmkit resubmit {c.name} --changed)", "warn"))
        if info["orphans"]:
            out.print(s(f"  {len(info['orphans'])} run(s) with state are no longer in the definition: {', '.join(info['orphans'][:5])}", "dim"))
        if info["code_changed"]:
            out.print(s("  the code changed since active runs were submitted; jobs that have not started will run the current tree", "warn"))
        if info["notification_errors"]:
            out.print(s(f"  {info['notification_errors']} notification(s) failed to send (slurmkit notify routes)", "warn"))
    out.emit(project_data if len(project_data) > 1 else project_data[0])
    return 0


def _attempt_text(st: RunState) -> str:
    if st.attempt is None:
        return ""
    return f"{st.attempt}" + (f".r{st.restart}" if st.restart else "")


def _fmt_metric(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v) if not isinstance(v, (dict, list)) else json.dumps(v)


def cmd_show(args: argparse.Namespace, out: Out) -> int:
    project = _project()
    c = resolve(project, args.target)[0]
    snap, _ = _fold(project, c, out)
    keep = set(select(snap, runs=_split(args.runs), statuses=_split(args.status)))
    now = time.time()
    states = [snap.runs[r.id] for r in c.runs if r.id in keep]
    if out.json:
        keep = {st.run for st in states}
        out.emit([row for row in result_rows(project, snap, now=now) if row["run"] in keep])
        return 0
    metrics = {st.run: read_metrics(project, c, st) for st in states}
    metric_keys: list[str] = []
    for m in metrics.values():
        for k, v in m.items():
            if k not in metric_keys and not isinstance(v, (dict, list)):
                metric_keys.append(k)
    metric_keys = metric_keys[: args.metrics]
    param_keys = list(dict.fromkeys(k for r in c.runs if r.id in {st.run for st in states} for k in r.params)) if args.params else []
    s = out.style
    rows = []
    for st in states:
        status = st.status
        row = [st.run + ("*" if st.changed else ""), s(status, status), _attempt_text(st), st.job_id or "",
               duration(runtime(st, now)), "" if st.exit_code in (None,) else str(st.exit_code)]
        row += [_fmt_metric(c.run(st.run).params.get(k, "")) for k in param_keys]
        row += [_fmt_metric(metrics[st.run].get(k, "")) for k in metric_keys]
        rows.append(row)
    headers = ["run", "status", "att", "job", "time", "exit"] + param_keys + metric_keys
    out.print(table(rows, headers, s))
    if any(st.changed for st in states):
        out.print(s("* changed since its last submission", "dim"))
    return 0


def cmd_logs(args: argparse.Namespace, out: Out) -> int:
    project = _project()
    c = resolve(project, args.target)[0]
    store = Store(project.collection_state(c.name))
    snap, _ = _fold(project, c, None, write=False)
    if args.run not in snap.runs:
        raise CommandError(f"{c.name} has no run {args.run!r}")
    st = snap.runs[args.run]
    n = args.attempt or st.attempt or st.attempts
    if not n:
        raise CommandError(f"{args.run} has not been submitted")
    name = facts.intent(args.run, n)
    if not store.exists(name):
        raise CommandError(f"{args.run} has no attempt {n}")
    intent = store.read_json(name)
    log = intent.get("log") or str(project.log_dir / c.name / args.run / f"a{n}.log")
    job = st.job_id if n == st.attempt else None
    sbatch_out = project.log_dir / c.name / "_sbatch" / f"{job}.out" if job else None
    if args.path:
        print(log)
        return 0
    data = {"run": args.run, "attempt": n, "log": log, "scheduler_output": str(sbatch_out) if sbatch_out else None}
    if out.json:
        out.emit(data)
        return 0
    path = Path(log)
    if not path.exists():
        out.print(out.style(f"(no log yet at {log})", "dim"))
    else:
        lines = path.read_text(errors="replace").splitlines()
        if args.tail:
            lines = lines[-args.tail:]
        print("\n".join(lines))
    if sbatch_out and sbatch_out.exists() and sbatch_out.stat().st_size:
        print(out.style(f"--- scheduler messages ({sbatch_out})", "dim"))
        print(sbatch_out.read_text(errors="replace").rstrip())
    return 0


def cmd_results(args: argparse.Namespace, out: Out) -> int:
    project = _project()
    c = resolve(project, args.target)[0]
    snap, _ = _fold(project, c, None)
    table_rows = result_rows(project, snap, metrics=not args.no_metrics)
    fmt = "json" if out.json else (args.format or ("json" if args.output and args.output.endswith(".json") else "csv"))
    text = to_json(table_rows) if fmt == "json" else to_csv(table_rows)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text if text.endswith("\n") else text + "\n")
        print(f"Wrote {len(table_rows)} rows to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


# --------------------------------------------------------------------------- cancel


def cmd_cancel(args: argparse.Namespace, out: Out) -> int:
    from .protocol import group_bind, void_group

    project = _project()
    c = resolve(project, args.target)[0]
    snap, store = _fold(project, c, out)
    if not snap.scheduler_ok:
        raise CommandError("SLURM could not be asked which jobs are running; nothing was cancelled. Try again.")
    every = {**snap.runs, **snap.orphan_runs}  # runs removed from the definition may still run
    selected = set(_split(args.runs) or every)
    unknown = selected - set(every)
    if unknown:
        raise CommandError(f"{c.name} has no run(s) {', '.join(sorted(unknown))}")
    active = [st for st in every.values() if st.run in selected and st.active]
    if not active:
        out.print("Nothing to cancel: no selected run is queued or running.")
        out.emit({"cancelled": [], "voided": []})
        return 0
    _confirm(f"Cancel {len(active)} run(s) of {c.name}?", args.yes)
    jobs = [st.job_id for st in active if st.job_id]
    # Runs still being submitted (no job bound yet): void their whole group, if every run in it is selected.
    groups: dict[tuple[str, int], list[str]] = {}
    for st in every.values():
        intent = st.intent or {}
        if st.phase == "submitting" and intent.get("token") is not None:
            groups.setdefault((intent["token"], intent["group"]), []).append(st.run)
    voided, kept = [], []
    for (token, group), runs in groups.items():
        if not any(r in selected for r in runs):
            continue
        if all(r in selected for r in runs) and void_group(store, token, group, "cancelled by slurmkit cancel"):
            voided.extend(runs)
            continue
        bind = group_bind(store, token, group)
        if bind and bind.get("job") and not bind.get("void"):
            # The group was bound (sbatch finished) since we looked: cancel its tasks by job id.
            tasks = (store.read_json(facts.manifest(token, group)) or {}).get("tasks") or []
            for r in runs:
                key = f"{r}~a{every[r].attempt}"
                if r in selected and key in tasks:
                    jobs.append(f"{bind['job']}_{tasks.index(key)}")
        else:
            kept.extend(r for r in runs if r in selected)
    if jobs:
        make_backend().cancel(jobs)
    out.print(f"Cancelled {len(jobs)} job(s)" + (f"; voided {len(voided)} run(s) still being submitted" if voided else ""))
    if kept:
        out.warn(f"{len(kept)} run(s) are being submitted together with unselected runs and were not cancelled: {', '.join(kept[:5])}")
    out.emit({"cancelled": jobs, "voided": voided, "not_cancelled": kept})
    return 0


# --------------------------------------------------------------------------- notify


def cmd_notify(args: argparse.Namespace, out: Out) -> int:
    action = args.action
    if action == "routes":
        project = Project.load() if find_root() else None
        found = notify.routes(project)
        if not found:
            out.print(f"No notification routes. Add [[notify.routes]] to {notify.user_config_path()} (personal) or .slurmkit/config.toml.")
        for r in found:
            out.print(f"  {r.describe()}  {out.style('from ' + r.origin, 'dim')}")
        out.emit({"routes": [{"name": r.name, "type": r.type, "origin": r.origin} for r in found]})
        return 0
    if action == "test":
        project = Project.load() if find_root() else None
        outcome = notify.send_test(project, args.route)
        if not outcome:
            raise CommandError("No notification routes configured (see `slurmkit notify routes`).")
        for name, result in outcome.items():
            out.print(f"  {name}: {out.style(result, 'ok' if result == 'sent' else 'bad')}")
        out.emit(outcome)
        return 0 if all(v == "sent" for v in outcome.values()) else 1
    if action == "final":
        if not args.target:
            raise CommandError("notify final needs a collection (NAME or PATH)")
        project = _project()
        c = resolve(project, args.target)[0]
        if args.token:  # the finalizer job
            report = run_finalizer(project, c, args.token, make_backend())
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} slurmkit finalizer {c.name}: {report}")
            return 0
        snap, store = _fold(project, c, out)
        outcome = notify.send_summary(project, snap, store)
        if not outcome:
            raise CommandError("No notification routes configured (see `slurmkit notify routes`).")
        for name, result in outcome.items():
            out.print(f"  {name}: {out.style(result, 'ok' if result == 'sent' else 'bad')}")
        out.emit(outcome)
        return 0 if all(v == "sent" for v in outcome.values()) else 1
    raise CommandError(f"unknown notify action {action!r}")


# --------------------------------------------------------------------------- doctor


def cmd_doctor(args: argparse.Namespace, out: Out) -> int:
    from .doctor import run_doctor

    results = run_doctor(job=args.job, timeout=args.timeout, out=out)
    out.emit([r.__dict__ for r in results])
    return 1 if any(r.level == "fail" for r in results) else 0


# --------------------------------------------------------------------------- parser


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument("--no-color", action="store_true", help="no ANSI colours")

    p = argparse.ArgumentParser(prog="slurmkit", description="Define, submit and track experiment sweeps on SLURM clusters.")
    p.add_argument("--version", action="version", version=f"slurmkit {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, parents=[common], help=help_text, description=help_text)
        sp.set_defaults(func=func)
        return sp

    target_help = "collection name, or its definition file (PATH or PATH:NAME)"

    sp = add("init", cmd_init, "create .slurmkit/config.toml in this folder")
    sp.add_argument("path", nargs="?", help="project folder (default: here)")
    sp.add_argument("--account", help="SLURM account for every job")
    sp.add_argument("--partition", help="default partition")
    sp.add_argument("--state-dir", help="where facts live (default .slurmkit/state)")
    sp.add_argument("--log-dir", help="where logs live (default .slurmkit/logs)")
    sp.add_argument("--force", action="store_true", help="overwrite an existing config")

    sp = add("new", cmd_new, "write a starter collection definition")
    sp.add_argument("path", help="file (…/collection.py) or folder")
    sp.add_argument("--name", help="collection name (default: the folder name)")
    sp.add_argument("--force", action="store_true", help="overwrite an existing file")

    sp = add("submit", cmd_submit, "submit runs that were never submitted; safe to rerun")
    sp.add_argument("target", help="definition file (or collection name)")
    sp.add_argument("--runs", nargs="+", help="only these runs (comma or space separated)")
    sp.add_argument("--dry-run", action="store_true", help="show the arrays, submit nothing, record nothing")

    sp = add("resubmit", cmd_resubmit, "submit new attempts of selected runs (the selectors combine); "
             "for anything smarter, script it with slurmkit.load(...).submit(...)")
    sp.add_argument("target", help=target_help)
    sp.add_argument("--runs", nargs="+", help="these runs")
    sp.add_argument("--status", nargs="+", help="runs with these statuses: timeout, oom, error, no_result, setup, "
                    "cancelled, preempted, node_fail, ok, or failed (any of them but ok)")
    sp.add_argument("--changed", action="store_true", help="runs whose definition changed since their last submission")
    sp.add_argument("--set", nargs="+", metavar="KEY=VALUE", help="resources for the new attempts, e.g. mem=64G time=08:00:00")
    sp.add_argument("--resume", action="store_true", help="mark the new attempts as resuming (slurmkit.job().resuming)")
    sp.add_argument("--dry-run", action="store_true", help="show the arrays, submit nothing, record nothing")

    sp = add("run", cmd_run, "run one run here, in the foreground, with the job wrapper (records nothing)")
    sp.add_argument("target", help=target_help)
    sp.add_argument("run", help="the run's id")
    sp.add_argument("--real-results", action="store_true", help="write to the run's real results folder")
    sp.add_argument("--keep", action="store_true", help="keep the scratch folder")

    sp = add("status", cmd_status, "one line per collection, or a summary of one")
    sp.add_argument("target", nargs="?", help=target_help)

    sp = add("show", cmd_show, "one row per run: status, attempt, job, runtime, metrics")
    sp.add_argument("target", help=target_help)
    sp.add_argument("--status", nargs="+", help="only these statuses (ok, failed, active, running, timeout, …)")
    sp.add_argument("--runs", nargs="+", help="only these runs")
    sp.add_argument("--params", action="store_true", help="add a column per param")
    sp.add_argument("--metrics", type=int, default=4, metavar="N", help="metric columns to show (default 4)")

    sp = add("logs", cmd_logs, "print a run's log (latest attempt)")
    sp.add_argument("target", help=target_help)
    sp.add_argument("run", help="the run's id")
    sp.add_argument("--attempt", type=int, metavar="N", help="this attempt's log (default: the latest)")
    sp.add_argument("-n", "--tail", type=int, metavar="N", help="last N lines")
    sp.add_argument("--path", action="store_true", help="print the log's path only")

    sp = add("results", cmd_results, "one row per run (params, status, metrics) as CSV or JSON")
    sp.add_argument("target", help=target_help)
    sp.add_argument("-o", "--output", help="write to a file (format from its extension)")
    sp.add_argument("--format", choices=["csv", "json"], help="output format (default: from -o's extension, else csv)")
    sp.add_argument("--no-metrics", action="store_true", help="leave out the metric.* columns")

    sp = add("cancel", cmd_cancel, "cancel queued and running runs")
    sp.add_argument("target", help=target_help)
    sp.add_argument("--runs", nargs="+", help="only these runs")
    sp.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    sp = add("notify", cmd_notify, "notification routes: list, test, or send a collection's summary now")
    sp.add_argument("action", choices=["routes", "test", "final"],
                    help="routes: list them; test: send a test message; final: send a collection's summary now")
    sp.add_argument("target", nargs="?", help="for final: " + target_help)
    sp.add_argument("--route", help="for test: only this route")
    sp.add_argument("--token", help=argparse.SUPPRESS)  # the finalizer: its submission

    sp = add("doctor", cmd_doctor, "check this cluster and project against slurmkit's assumptions")
    sp.add_argument("--job", action="store_true", help="also submit a small test job and check what it records")
    sp.add_argument("--timeout", type=int, default=600, help="seconds to wait for the test job (default 600)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    out = Out(args)
    try:
        return args.func(args, out) or 0
    except (CommandError, *_ERRORS) as exc:
        print(out.err_style(f"slurmkit: error: {exc}", "bad"), file=sys.stderr)
        return 1
    except ImportError as exc:
        print(out.err_style(f"slurmkit: error: {exc}", "bad"), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nslurmkit: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
