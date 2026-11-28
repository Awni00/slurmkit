"""``slurmkit doctor``: check this cluster and project against slurmkit's assumptions (design, section 11).

Login-node checks run directly. ``--job`` also submits one tiny run through the real pipeline
(wrapper, facts written from a compute node, accounting) and waits for it.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .project import ConfigError, Project, find_root
from .workspace import DOCTOR_COLLECTION

__all__ = ["Check", "run_doctor"]


@dataclass
class Check:
    name: str
    level: str  # ok | warn | fail | info
    detail: str


def _run(cmd: list[str], timeout: float = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, f"{cmd[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]} timed out after {timeout:.0f}s"
    return proc.returncode, (proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)).strip()


def _slurm_config() -> dict[str, str]:
    code, text = _run(["scontrol", "show", "config"])
    if code != 0:
        return {}
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def _checks(project: Project | None) -> list[Check]:
    from . import notify
    from .store import Store, StoreError

    checks: list[Check] = []
    add = lambda *a: checks.append(Check(*a))  # noqa: E731

    v = sys.version_info
    add("python", "ok" if v >= (3, 10) else "fail", f"{sys.executable} ({v.major}.{v.minor}.{v.micro})")

    if project is None:
        add("project", "warn", "not inside a slurmkit project (run `slurmkit init`); project checks skipped")
    else:
        add("project", "ok", str(project.root))
        try:
            project.defaults
            project.max_array_size
            add("config", "ok", "valid")
        except ConfigError as exc:
            add("config", "fail", str(exc))

    tools = {t: shutil.which(t) for t in ("sbatch", "squeue", "sacct", "scancel", "scontrol")}
    missing = [t for t, p in tools.items() if not p]
    add("slurm commands", "fail" if missing else "ok", f"missing: {', '.join(missing)}" if missing else "sbatch, squeue, sacct, scancel, scontrol")
    if not missing:
        t0 = time.time()
        code, text = _run(["squeue", "-h", "-u", os.environ.get("USER", ""), "-o", "%i"])
        add("squeue", "ok" if code == 0 else "fail", f"answered in {time.time() - t0:.1f}s" if code == 0 else text)
        t0 = time.time()
        code, text = _run(["sacct", "-n", "-X", "-S", "now-1hours", "-o", "JobID"])
        add("sacct (accounting)", "ok" if code == 0 else "fail",
            f"answered in {time.time() - t0:.1f}s" if code == 0 else f"{text} (slurmkit needs accounting for final states)")
        conf = _slurm_config()
        if conf:
            version = conf.get("SLURM_VERSION", "?")
            add("slurm", "info", f"version {version}, cluster {conf.get('ClusterName', '?')}, KillWait {conf.get('KillWait', '?')}")
            max_array = conf.get("MaxArraySize")
            sched = conf.get("SchedulerParameters", "")
            submit_plugins = conf.get("JobSubmitPlugins", "")
            m = re.search(r"max_array_tasks=(\d+)", sched)
            limit = int(m.group(1)) if m else (int(max_array) - 1 if max_array and max_array.isdigit() else None)
            if limit and project is not None:
                ok = project.max_array_size <= limit
                add("array size", "ok" if ok else "warn",
                    f"slurmkit splits arrays at {project.max_array_size}; the cluster allows {limit}"
                    + ("" if ok else " (set [submit] max_array_size)"))
            m = re.search(r"max_script_size=(\d+)", sched)
            if m:
                add("script size", "info", f"batch scripts are capped at {m.group(1)} bytes (slurmkit keeps per-task details in a separate file)")
            m = re.search(r"jobs_per_user_per_hour=(\d+)", sched)
            if m or "throttle" in submit_plugins:
                add("submission rate", "info", f"{m.group(1) if m else '?'} submissions per hour (an array counts as one with job_submit/throttle); "
                    "`submit` stops cleanly at the limit and continues when rerun")

    if project is not None:
        for label, folder in (("state folder", project.state_dir), ("log folder", project.log_dir)):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                probe = folder / f".doctor-{secrets.token_hex(4)}"
                probe.write_text("x")
                skew = probe.stat().st_mtime - time.time()
                probe.unlink()
                level = "ok" if abs(skew) < 60 else "warn"
                add(label, level, f"{folder} (writable; file clock {skew:+.1f}s from this node)")
            except OSError as exc:
                add(label, "fail", f"{folder}: {exc}")
        try:
            store = Store(project.state_dir / f".doctor-{secrets.token_hex(4)}")
            t0 = time.time()
            first = store.publish("x", "1")
            second = store.publish("x", "2")
            elapsed = (time.time() - t0) / 2
            shutil.rmtree(store.folder, ignore_errors=True)
            add("claims (hard links)", "ok" if first and not second else "fail",
                f"exclusive; {elapsed * 1000:.1f} ms per publish" if first and not second else "a second claim on the same name succeeded")
        except (StoreError, OSError) as exc:
            add("claims (hard links)", "fail", str(exc))
        if project.under_home():
            add("home quota", "warn", "state or logs are under $HOME; on clusters with a file-count quota there, set [paths]")
        try:
            found = notify.routes(project)
            unset = [r.name for r in found if r.url_env and not os.environ.get(r.url_env)]
            if not found:
                add("notifications", "info", f"no routes (add [[notify.routes]] to {notify.user_config_path()})")
            else:
                add("notifications", "warn" if unset else "ok",
                    f"{len(found)} route(s); each submission's finalizer job sends its summary"
                    + (f"; environment variable not set for: {', '.join(unset)}" if unset else "")
                    + " (`slurmkit notify test` sends a test message)")
        except ConfigError as exc:
            add("notifications", "fail", str(exc))
    return checks


def _job_check(project: Project, timeout: int, backend=None, poll: float = 5) -> list[Check]:
    """Submit one tiny run through the real pipeline and check what it recorded (on SLURM unless ``backend`` is given)."""
    from . import facts
    from .backend.slurm import SlurmBackend
    from .define import Collection, Resources, Run
    from .store import Store
    from .submit import plan_new, submit
    from .tracker import refresh

    run_id = f"check-{time.strftime('%Y%m%d-%H%M%S')}"
    c = Collection(
        name=DOCTOR_COLLECTION,
        command="hostname; echo slurmkit-doctor-ok",
        runs=[Run(run_id)],
        resources=Resources(time="00:05:00", mem="500M", cpus=1, gpus=None),
        results=None,
    )
    backend = backend or SlurmBackend()
    store = Store(project.collection_state(c.name))
    t0 = time.time()
    snap = refresh(c, store, backend)
    report = submit(plan_new(snap, project, runs=[run_id]), project, backend)
    group = report.groups[0] if report.groups else None
    if group is None or group.outcome != "submitted":
        return [Check("test job", "fail", f"submission failed: {group.outcome if group else 'nothing submitted'} {group.message if group else ''}")]
    checks = [Check("test job", "info", f"submitted array {group.array_id}; waiting up to {timeout}s")]
    st = None
    while time.time() - t0 < timeout:
        time.sleep(poll)
        st = refresh(c, store, backend).runs[run_id]
        if st.phase == "final":
            break
    if st is None or st.phase != "final":
        checks.append(Check("test job", "warn", f"not finished after {timeout}s (state {st.phase if st else '?'}); check `squeue`"))
        return checks
    exit_name = next((n for n in store.names() if n.startswith(f"{run_id}~a1~exit~")), None)
    body = store.read_json(exit_name) if exit_name else {}
    host = body.get("host") if isinstance(body, dict) else None
    login = socket.gethostname().split(".")[0]
    ok = st.cause == "ok" and exit_name is not None
    checks.append(Check("test job", "ok" if ok else "fail",
                        f"{st.state} ({st.cause}) in {time.time() - t0:.0f}s; exit recorded from {host or '?'}"
                        + (" (a compute node)" if host and host != login else "")
                        + ("" if exit_name else "; the job wrote no exit fact (is the state folder visible from compute nodes?)")))
    log = project.log_dir / c.name / run_id / "a1.log"
    if log.exists() and "slurmkit-doctor-ok" in log.read_text(errors="replace"):
        checks.append(Check("job log", "ok", str(log)))
    else:
        checks.append(Check("job log", "warn", f"expected output missing from {log}"))
    return checks


def run_doctor(*, job: bool = False, timeout: int = 600, out: Any = None) -> list[Check]:
    root = find_root()
    project = None
    if root is not None:
        try:
            project = Project.at(root)
        except ConfigError as exc:
            checks = [Check("config", "fail", str(exc))]
            _print(checks, out)
            return checks
    checks = _checks(project)
    _print(checks, out)
    if job:
        if project is None or any(ch.level == "fail" for ch in checks):
            extra = [Check("test job", "warn", "skipped (fix the failures above first)")]
        else:
            extra = _job_check(project, timeout)
        _print(extra, out)
        checks += extra
    return checks


def _print(checks: list[Check], out: Any) -> None:
    if out is None or getattr(out, "json", False):
        return
    marks = {"ok": ("ok", "ok"), "warn": ("!!", "warn"), "fail": ("XX", "bad"), "info": ("--", "dim")}
    for ch in checks:
        mark, colour = marks[ch.level]
        out.print(f"{out.style(mark, colour)} {ch.name}: {ch.detail}")
