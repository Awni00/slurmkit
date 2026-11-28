"""End to end: plan -> submit -> real wrapper scripts and Python jobs (local backend) -> refresh.

The local backend behaves like SLURM where it matters: it signals only the batch script on a
cancel, time limit or requeue, and kills it after a grace period.
"""

import json
import re
import sys
import textwrap
import time

import pytest

from slurmkit import Collection, Resources, Run, facts
from slurmkit.backend.base import BackendError, SubmitLimitError
from slurmkit.backend.local import LocalBackend
from slurmkit.project import Project
from slurmkit.protocol import claim_attempt, publish_manifest, job_name, void_group
from slurmkit.render import Task, render_script, render_tasks
from slurmkit.store import Store
from slurmkit.results import LoadedCollection
from slurmkit.submit import plan_new, submit
from slurmkit.tracker import refresh

TRAIN = textwrap.dedent(
    """
    import sys, time
    import slurmkit
    job = slurmkit.job()
    args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    mode, sleep = args.get("--mode", "ok"), float(args.get("--sleep", "0"))
    job.results_dir.mkdir(parents=True, exist_ok=True)
    if job.resuming:
        (job.results_dir / "resumed").write_text(str(job.restart))
    print("train start", job.run, job.attempt, job.restart, flush=True)
    t = time.time()
    while time.time() - t < sleep:
        if job.stop_requested:
            (job.results_dir / "checkpoint").write_text(job.stop_requested)
            print("checkpointed on", job.stop_requested, flush=True)
            sys.exit(0)
        time.sleep(0.02)
    if mode == "fail":
        sys.exit(3)
    if mode == "ok":
        job.log_metrics(acc=0.9)
        job.done(acc=0.9)
    """
)


@pytest.fixture
def proj(tmp_path):
    (tmp_path / ".slurmkit").mkdir()
    (tmp_path / "train.py").write_text(TRAIN)
    return Project.at(tmp_path)


@pytest.fixture
def local():
    backends = []

    def make(**kw):
        b = LocalBackend(**kw)
        backends.append(b)
        return b

    yield make
    for b in backends:
        b.close()


def coll(runs, **kw):
    kw.setdefault("done", "final.json")
    kw.setdefault("metrics", "metrics.json")
    return Collection(name="e2e", command=[sys.executable, "train.py"], runs=runs, **kw)


def wait_for_line(path, text, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and text in path.read_text():
            return
        time.sleep(0.02)
    raise TimeoutError(f"{text!r} not in {path}")


def snap(c, proj, backend, **kw):
    return refresh(c, Store(proj.collection_state(c.name)), backend, **kw)


def test_submit_runs_groups_and_records_outcomes(proj, local):
    be = local()
    c = coll([
        Run("ok1", {"mode": "ok"}),
        Run("fail1", {"mode": "fail"}),
        Run("nodone", {"mode": "nodone"}),
        Run("big", {"mode": "ok"}, resources=Resources(mem="2G")),
    ])
    report = submit(plan_new(snap(c, proj, be), proj), proj, be)
    assert [len(g.choices) for g in report.groups] == [3, 1] and all(g.outcome == "submitted" for g in report.groups)
    be.wait()
    s = snap(c, proj, be)
    assert {r: (st.phase, st.cause) for r, st in s.runs.items()} == {
        "ok1": ("final", "ok"), "fail1": ("final", "error"), "nodone": ("final", "no_result"), "big": ("final", "ok"),
    }
    assert s.runs["fail1"].exit_code == 3
    names = Store(proj.collection_state("e2e")).names()
    assert facts.exit_("ok1", 1, 0, 0) in names and facts.done("ok1", 1, 0) in names and facts.exit_("fail1", 1, 0, 3) in names
    log = (proj.log_dir / "e2e" / "ok1" / "a1.log").read_text()
    assert "=== slurmkit e2e run=ok1 attempt=1 restart=0" in log and "train start ok1 1 0" in log and "=== slurmkit exit=0" in log
    metrics = json.loads((proj.root / "results/e2e/ok1/metrics.json").read_text())
    assert metrics["acc"] == 0.9 and metrics["_slurmkit"]["attempt"] == 1
    assert (proj.root / "results/e2e/ok1/final.json").exists()  # job.done() used the collection's done file name
    script = next((proj.scripts_dir / "e2e").glob("*.g1.sh")).read_text()
    assert "#SBATCH --mem=2G" in script and len(script.encode()) < 50_000
    # Submitting again does nothing: every run has an attempt.
    again = plan_new(snap(c, proj, be), proj)
    assert again.chosen == [] and sorted(again.skipped["completed"]) == ["big", "ok1"]


def test_time_limit_forwards_term_and_the_command_checkpoints(proj, local):
    be = local(time_limit=3.0, kill_wait=10)  # long enough for Python to install its handler under load
    c = coll([Run("slow", {"mode": "ok", "sleep": 30})])
    submit(plan_new(snap(c, proj, be), proj), proj, be)
    be.wait(30)
    st = snap(c, proj, be).runs["slow"]
    assert (st.state, st.cause) == ("TIMEOUT", "timeout")
    assert (proj.root / "results/e2e/slow/checkpoint").read_text() == "SIGTERM"
    store = Store(proj.collection_state("e2e"))
    assert json.loads(store.read(facts.exit_("slow", 1, 0, 0)))["signal"] == "TERM"
    assert "received TERM" in (proj.log_dir / "e2e/slow/a1.log").read_text()


def test_without_signal_handling_the_command_is_killed_after_the_grace_period(proj, local):
    (proj.root / "stubborn.py").write_text("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n")
    be = local(time_limit=0.5, kill_wait=1.0)
    c = Collection(name="stub", command=[sys.executable, "stubborn.py"], runs=[Run("s")])
    submit(plan_new(snap(c, proj, be), proj), proj, be)
    be.wait(30)
    assert snap(c, proj, be).runs["s"].cause == "timeout"


def test_cancel_and_requeue(proj, local):
    be = local(kill_wait=10)
    c = coll([Run("cancel_me", {"mode": "ok", "sleep": 30}), Run("requeue_me", {"mode": "ok", "sleep": 3})])
    report = submit(plan_new(snap(c, proj, be), proj), proj, be)
    array = report.groups[0].array_id
    for run in ("cancel_me", "requeue_me"):  # wait until each program runs (and has its signal handler)
        wait_for_line(proj.log_dir / f"e2e/{run}/a1.log", "train start")
    be.cancel([f"{array}_0"])
    be.requeue(f"{array}_1")
    be.wait(60)
    s = snap(c, proj, be)
    assert s.runs["cancel_me"].cause == "cancelled"
    assert (proj.root / "results/e2e/cancel_me/checkpoint").read_text() == "SIGTERM"
    rq = s.runs["requeue_me"]
    assert (rq.cause, rq.restart, rq.attempt) == ("ok", 1, 1)
    assert (proj.root / "results/e2e/requeue_me/resumed").read_text() == "1"
    log = (proj.log_dir / "e2e/requeue_me/a1.log").read_text()
    assert "restart=0" in log and "restart=1" in log  # both runs' output kept


def test_setup_failure(proj, local):
    be = local()
    c = coll([Run("a", {"mode": "ok"})], setup=["true", "false"])
    submit(plan_new(snap(c, proj, be), proj), proj, be)
    be.wait()
    st = snap(c, proj, be).runs["a"]
    assert (st.state, st.cause) == ("FAILED", "setup")
    assert "setup line 2 failed" in (proj.log_dir / "e2e/a/a1.log").read_text()


def test_voided_group_never_runs_its_command(proj, local):
    """A job whose group was voided (e.g. recovery decided while sbatch was slow) fences itself."""
    be = local()
    c = coll([Run("a", {"mode": "ok"})])
    store = Store(proj.collection_state("e2e"))
    claim_attempt(store, "a", 1, "deadbeef", 0, {})
    publish_manifest(store, "deadbeef", 0, ["a~a1"], collection="e2e")
    void_group(store, "deadbeef", 0, "test")
    tasks = proj.scripts_dir / "t.tasks.sh"
    tasks.parent.mkdir(parents=True)
    tasks.write_text(render_tasks([Task(0, "a", 1, f"{sys.executable} train.py --mode ok", str(proj.log_dir / "a.log"), str(proj.root / "res"))]))
    script = proj.scripts_dir / "t.sh"
    script.write_text(render_script(c, token="deadbeef", group=0, sbatch_args=[], state_dir=store.folder.resolve(), tasks_file=tasks,
                                    sbatch_output_dir=proj.log_dir / "_sbatch", project_root=proj.root))
    array = be.submit(str(script), job_name=job_name("e2e", "deadbeef", 0), array="0-0")
    be.wait()
    out = (proj.log_dir / "_sbatch" / f"{array}_0.out").read_text()
    assert "not running" in out and not (proj.root / "res").exists()
    assert not [n for n in store.names() if "~exit~" in n]


def test_resubmit_from_a_script_scales_what_the_last_attempt_had(proj, local):
    be = local()
    c = coll([Run("a", {"mode": "fail"}, resources=Resources(mem="1G", time="00:10:00")), Run("b", {"mode": "ok"})])
    submit(plan_new(snap(c, proj, be), proj), proj, be)
    be.wait()
    loaded = LoadedCollection(proj, snap(c, proj, be), be)
    assert [r.status for r in loaded.runs] == ["error", "ok"]
    more_memory = lambda r: r.resources.scaled(mem=2)  # noqa: E731
    for expected in ("2G", "4G"):  # each retry doubles what the previous attempt had
        failed = [r for r in loaded.runs if r.status == "error"]
        report = loaded.submit(failed, resources=more_memory, resume=True)
        assert report.ok and report.groups[0].sbatch_args == ["--time=00:10:00", f"--mem={expected}"]
        be.wait()
        loaded.refresh()
        a = loaded.run("a")
        assert (a.status, a.resources.mem, a.exit_code) == ("error", expected, 3)
    assert a.attempt == 3 and (proj.root / "results/e2e/a/resumed").exists()  # resume -> SLURMKIT_RESUMING=1
    assert "exit=3" in a.log_tail() and a.log.name == "a3.log"
    intent = Store(proj.collection_state("e2e")).read_json(facts.intent("a", 3))
    assert intent["reason"] == "error" and intent["resources"] == {"time": "00:10:00", "mem": "4G"} and intent["resume"]
    # A dict sets fields over the definition's resources.
    report = loaded.submit(["b"], resources={"partition": "other"}, dry_run=True)
    assert report.groups[0].sbatch_args == ["--partition=other"]
    assert str(report) == "dry-run: 1 run(s) [--partition=other]"


def test_dry_run_writes_nothing(proj, local):
    be = local()
    c = coll([Run("a"), Run("b", resources=Resources(gpus="1"))])
    report = submit(plan_new(snap(c, proj, be), proj), proj, be, dry_run=True)
    assert [g.outcome for g in report.groups] == ["dry-run", "dry-run"]
    assert not proj.collection_state("e2e").exists() and not be.arrays


class LimitedBackend(LocalBackend):
    """Refuses every submission after the first ``allowed``."""

    def __init__(self, allowed, **kw):
        super().__init__(**kw)
        self.allowed = allowed

    def submit(self, script, **kw):
        if self.allowed <= 0:
            raise SubmitLimitError("sbatch: error: Reached jobs per hour limit")
        self.allowed -= 1
        return super().submit(script, **kw)


def test_submission_limit_stops_cleanly_and_submit_continues_later(proj):
    be = LimitedBackend(1)
    try:
        c = coll([Run(f"r{i}", {"mode": "ok"}, resources=Resources(mem=f"{i + 1}G")) for i in range(3)])
        report = submit(plan_new(snap(c, proj, be), proj), proj, be)
        assert [g.outcome for g in report.groups] == ["submitted", "stopped", "stopped"]
        assert report.stopped and "jobs per hour" in report.stopped and report.remaining == 2
        s = snap(c, proj, be)
        assert s.runs["r1"].phase == "new" and s.runs["r1"].next_attempt == 2  # the refused group was voided at once
        assert s.runs["r2"].phase == "new" and s.runs["r2"].next_attempt == 1  # never claimed
        be.allowed = 5
        report = submit(plan_new(s, proj), proj, be)
        assert sorted(ch.run for g in report.groups for ch in g.choices) == ["r1", "r2"]
        be.wait()
        assert all(st.ok for st in snap(c, proj, be).runs.values())
    finally:
        be.close()


def test_submit_refuses_when_the_scheduler_cannot_be_asked(proj, local):
    class Down(LocalBackend):
        def query(self, *a, **k):
            raise BackendError("squeue: timeout")

    c = coll([Run("a", {"mode": "ok", "sleep": 5})])
    up = local()
    submit(plan_new(snap(c, proj, up), proj), proj, up)
    c = coll([Run("a", {"mode": "ok", "sleep": 5}), Run("b")])
    down = Down()
    try:
        s = snap(c, proj, down)
        assert not s.scheduler_ok and any("scheduler unavailable" in w for w in s.warnings)
        with pytest.raises(BackendError, match="not submitting"):
            submit(plan_new(s, proj), proj, down)
    finally:
        down.close()


def test_two_submitters_never_double_submit(proj, local):
    be = local()
    c = coll([Run(f"r{i}", {"mode": "ok"}) for i in range(5)])
    s1, s2 = snap(c, proj, be), snap(c, proj, be)  # both plan from the same view
    r1 = submit(plan_new(s1, proj), proj, be)
    r2 = submit(plan_new(s2, proj), proj, be)
    assert r1.submitted_runs == 5 and r2.submitted_runs == 0 and sorted(r2.lost) == [f"r{i}" for i in range(5)]
    be.wait()
    assert all(st.ok and st.attempt == 1 for st in snap(c, proj, be).runs.values())


def test_run_local_uses_the_wrapper_and_records_nothing(proj, capfd):
    from slurmkit.runner import run_local

    c = coll([Run("a", {"mode": "ok"}), Run("b", {"mode": "fail"})])
    status, scratch = run_local(c, proj, "a")
    out = capfd.readouterr().out
    assert status == 0 and "train start a 1 0" in out and "=== slurmkit exit=0" in out
    assert not scratch.exists() and not proj.collection_state("e2e").exists()
    assert not (proj.root / "results").exists()  # results went to the scratch folder
    status, _ = run_local(c, proj, "b")
    assert status == 3


# --------------------------------------------------------------------------- the wrapper alone


def _wrapper(tmp_path, command, setup=(), signal_before_end=None):
    import os
    import subprocess

    c = Collection(name="c", command=command, runs=[Run("a")], setup=list(setup), signal_before_end=signal_before_end,
                   done="final.json" if signal_before_end else None)
    state = tmp_path / "state"
    state.mkdir()
    tasks = tmp_path / "t.sh"
    tasks.write_text(render_tasks([Task(0, "a", 1, c.command_line(c.runs[0]), str(tmp_path / "a1.log"), str(tmp_path / "res"))]))
    script = tmp_path / "s.sh"
    script.write_text(render_script(c, token="abcd1234", group=0, sbatch_args=[], state_dir=state, tasks_file=tasks,
                                    sbatch_output_dir=tmp_path, project_root=tmp_path))
    env = {**os.environ, "SLURM_ARRAY_JOB_ID": "77", "SLURM_ARRAY_TASK_ID": "0"}
    return subprocess.Popen(["bash", str(script)], env=env, start_new_session=True), state


def _exit_facts(state):
    return sorted(n for n in (p.name for p in state.iterdir()) if "~exit~" in n)


def test_usr1_during_setup_is_passed_to_the_command(tmp_path):
    import os
    import signal

    marker = tmp_path / "got_usr1"
    cmd = f'[ "$SLURMKIT_STOP_REQUESTED" = USR1 ] && touch {marker}; exit 0'
    p, state = _wrapper(tmp_path, cmd, setup=[f"touch {tmp_path}/setup_started; sleep 2"], signal_before_end="10m")
    wait_for_line(tmp_path / "a1.log", "=== slurmkit")
    deadline = time.time() + 10
    while not (tmp_path / "setup_started").exists() and time.time() < deadline:
        time.sleep(0.05)
    os.kill(p.pid, signal.SIGUSR1)
    assert p.wait(20) == 0
    log = (tmp_path / "a1.log").read_text()
    assert "received USR1" in log and "before the command started" in log and marker.exists()
    assert "starting the command with SLURMKIT_STOP_REQUESTED=USR1" in log
    assert _exit_facts(state) == ["a~a1~exit~r0~0"]


def test_term_during_setup_does_not_start_the_command(tmp_path):
    import os
    import signal

    p, state = _wrapper(tmp_path, f"touch {tmp_path}/command_ran", setup=[f"touch {tmp_path}/setup_started; sleep 2"])
    deadline = time.time() + 10
    while not (tmp_path / "setup_started").exists() and time.time() < deadline:
        time.sleep(0.05)
    os.kill(p.pid, signal.SIGTERM)
    assert p.wait(20) == 143
    assert not (tmp_path / "command_ran").exists() and "not starting the command" in (tmp_path / "a1.log").read_text()
    body = json.loads((state / "a~a1~exit~r0~143").read_text())
    assert body["signal"] == "TERM"


def test_a_forwarded_term_stops_a_multi_command_line(tmp_path):
    import os
    import signal

    p, state = _wrapper(tmp_path, f"echo first; sleep 30; touch {tmp_path}/second_ran")
    wait_for_line(tmp_path / "a1.log", "first")
    os.kill(p.pid, signal.SIGTERM)
    status = p.wait(20)
    assert not (tmp_path / "second_ran").exists()
    assert status == 143 and _exit_facts(state) == ["a~a1~exit~r0~143"]


def test_a_broken_command_fails_only_its_own_task(tmp_path):
    import subprocess

    tasks = tmp_path / "t.sh"
    tasks.write_text(render_tasks([Task(0, "a", 1, "echo ok-a", "/x/a.log", None),
                                   Task(1, "b", 1, "echo 'unbalanced", "/x/b.log", None),
                                   Task(2, "c", 1, "case x in x) echo ok-c ;; esac", "/x/c.log", None)]))
    def run(i):
        return subprocess.run(["bash", "-c", f'. {tasks} && sk_task {i} && eval "$SK_COMMAND"'], capture_output=True, text=True)
    assert run(0).stdout == "ok-a\n" and run(2).stdout == "ok-c\n"
    assert run(1).returncode != 0


def test_an_empty_command_is_a_definition_error():
    from slurmkit.define import DefinitionError

    c = Collection(name="c", command="{cmd}", runs=[Run("a", {"cmd": "  "})])
    with pytest.raises(DefinitionError, match="command is empty"):
        c.command_line(c.runs[0])
    with pytest.raises(DefinitionError, match="format string"):
        Collection(name="c", command="echo }", runs=[Run("a")]).command_line(Run("a"))
