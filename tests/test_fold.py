"""Scenario tests for the fold and refresh: one situation each, built with the real protocol steps."""

import pytest

from slurmkit import Collection, Run, facts
from slurmkit.backend import FakeScheduler
from slurmkit.fold import fold
from slurmkit.protocol import bind_from_job, bind_submitted, claim_attempt, job_name, publish_manifest
from slurmkit.store import MemoryStore
from slurmkit.tracker import refresh

T0 = 1_000_000.0


class World:
    def __init__(self, runs=("a", "b"), done=None):
        self.now = T0
        self.store = MemoryStore()
        self.sched = FakeScheduler(clock=lambda: self.now)
        self.coll = Collection(name="c", command=["python", "t.py"], runs=[Run(r, {"x": i}) for i, r in enumerate(runs)], done=done)

    def claim(self, runs, token="tok00001", group=0, n=1):
        for r in runs:
            assert claim_attempt(self.store, r, n, token, group, {"spec_hash": self.coll.spec_hash(self.coll.run(r))}, now=self.now)

    def manifest(self, runs, token="tok00001", group=0, n=1):
        assert publish_manifest(self.store, token, group, [f"{r}~a{n}" for r in runs], collection="c", now=self.now)

    def sbatch(self, runs, token="tok00001", group=0):
        return self.sched.submit("s.sh", job_name=job_name("c", token, group), array=f"0-{len(runs) - 1}")

    def submit(self, runs, token="tok00001", group=0, n=1):
        self.claim(runs, token, group, n)
        self.manifest(runs, token, group, n)
        array = self.sbatch(runs, token, group)
        assert bind_submitted(self.store, token, group, array) == "bound"
        return array

    def snap(self, **kw):
        return refresh(self.coll, self.store, self.sched, now=self.now, **kw)


def test_new_collection():
    w = World()
    s = w.snap()
    assert [st.phase for st in s.runs.values()] == ["new", "new"]
    assert s.runs["a"].next_attempt == 1 and s.scheduler_ok


def test_submitted_then_running_then_completed():
    w = World()
    arr = w.submit(["a", "b"])
    s = w.snap()
    assert s.runs["a"].phase == "pending" and s.runs["a"].job_id == f"{arr}_0" and s.runs["b"].job_id == f"{arr}_1"
    w.sched.start(f"{arr}_0")
    assert w.snap().runs["a"].phase == "running"
    w.sched.finish(f"{arr}_0", "COMPLETED", 0)
    w.sched.finish(f"{arr}_1", "FAILED", 3)
    s = w.snap()
    assert (s.runs["a"].phase, s.runs["a"].cause) == ("final", "ok")
    assert (s.runs["b"].cause, s.runs["b"].exit_code) == ("error", 3)
    # final states were kept as observations
    assert facts.obs("a", 1, 0, "COMPLETED") in w.store.names()


def test_observations_survive_accounting_purge_and_outage():
    w = World()
    arr = w.submit(["a", "b"])
    w.sched.finish(f"{arr}_0", "TIMEOUT", 0)
    w.sched.finish(f"{arr}_1", "OUT_OF_MEMORY", None)
    w.snap()
    w.sched.purge(f"{arr}_0")
    w.sched.purge(f"{arr}_1")
    s = w.snap()
    assert (s.runs["a"].cause, s.runs["b"].cause) == ("timeout", "oom")
    w.sched.fail_queries = True
    s = w.snap()
    assert not s.scheduler_ok and (s.runs["a"].cause, s.runs["b"].cause) == ("timeout", "oom")
    assert any("scheduler unavailable" in m for m in s.warnings)


def test_exit_fact_before_accounting_is_finishing():
    w = World()
    arr = w.submit(["a"])
    w.sched.finish(f"{arr}_0", "COMPLETED", 0)
    w.sched.purge(f"{arr}_0")  # accounting has not recorded it yet, and the queue no longer lists it
    w.store.publish_json(facts.exit_("a", 1, 0, 0), {"time": w.now})
    s = w.snap()
    assert s.runs["a"].phase == "finishing" and s.runs["a"].exit_code == 0 and not s.runs["a"].ok
    w.sched.fail_queries = True
    w.now += 3600
    assert w.snap().runs["a"].phase == "finishing"  # no answer from the scheduler: still provisional


@pytest.mark.parametrize("status, body, phase, state", [
    (0, {}, "final", "COMPLETED"),
    (2, {}, "final", "FAILED"),
    (0, {"signal": "TERM"}, "unknown", None),
])
def test_old_exit_report_without_any_scheduler_record(status, body, phase, state):
    w = World(runs=("a",))
    arr = w.submit(["a"])
    w.store.publish_json(facts.exit_("a", 1, 0, status), {"time": w.now, **body})
    w.sched.finish(f"{arr}_0", "COMPLETED" if status == 0 else "FAILED", status)
    w.sched.purge(f"{arr}_0")  # accounting forgot the job before slurmkit saw its end
    w.now += 601
    st = w.snap().runs["a"]
    assert (st.phase, st.state) == (phase, state) and st.note


def test_bound_job_with_no_record_is_unknown():
    w = World()
    arr = w.submit(["a"])
    w.sched.finish(f"{arr}_0", "COMPLETED", 0)
    w.sched.purge(f"{arr}_0")
    assert w.snap().runs["a"].phase == "unknown"


def test_done_file_rules():
    w = World(done="final.json")
    arr = w.submit(["a", "b"])
    w.sched.finish(f"{arr}_0", "COMPLETED", 0)
    w.sched.finish(f"{arr}_1", "COMPLETED", 0)
    w.store.publish(facts.done("a", 1, 0), "{}")
    s = w.snap(done_exists=lambda r: r == "b")
    assert s.runs["a"].cause == "ok"
    assert s.runs["b"].cause == "no_result" and s.runs["b"].done_file  # a file not written by this attempt does not count


def test_setup_failure_cause():
    w = World()
    arr = w.submit(["a"])
    w.store.publish(facts.exit_("a", 1, 0, "setup"), "{}")
    w.sched.finish(f"{arr}_0", "FAILED", 1)
    assert w.snap().runs["a"].cause == "setup"


def test_requeue_restart_is_not_hidden_by_old_observation():
    w = World()
    arr = w.submit(["a"])
    job = f"{arr}_0"
    w.sched.finish(job, "PREEMPTED", 0)
    w.snap()  # publishes obs r0 PREEMPTED
    w.sched.requeue(job)
    s = w.snap()
    assert s.runs["a"].phase == "pending" and s.runs["a"].restart == 1
    w.sched.start(job)
    w.sched.finish(job, "COMPLETED", 0)
    s = w.snap()
    assert (s.runs["a"].cause, s.runs["a"].restart) == ("ok", 1)
    w.sched.purge(job)
    assert w.snap(write=False).runs["a"].cause == "ok"  # highest restart's observation wins


def test_unsubmitted_claims_are_voided_after_the_delay():
    w = World()
    w.claim(["a", "b"])  # submitter died before the manifest
    s = w.snap()
    assert s.runs["a"].phase == "submitting" and s.recovery == []
    w.now += 601
    s = w.snap()
    assert s.runs["a"].phase == "new" and s.runs["a"].next_attempt == 2
    assert w.store.read_json(facts.bind("tok00001", 0))["void"] is True


def test_manifest_without_bind_is_looked_up():
    w = World()
    w.claim(["a"])
    w.manifest(["a"])
    arr = w.sbatch(["a"])  # submitter died after sbatch, before bind
    w.now += 601
    s = w.snap()
    assert s.runs["a"].phase == "pending" and s.runs["a"].job_id == f"{arr}_0"


def test_manifest_never_submitted_is_voided_only_when_scheduler_answers():
    w = World()
    w.claim(["a"])
    w.manifest(["a"])
    w.now += 601
    w.sched.fail_queries = True
    s = w.snap()
    assert s.runs["a"].phase == "submitting" and not w.store.exists(facts.bind("tok00001", 0))
    w.sched.fail_queries = False
    s = w.snap()
    assert s.runs["a"].phase == "new"


def test_slow_sbatch_after_void_is_cancelled_or_fenced():
    w = World()
    w.claim(["a"])
    w.manifest(["a"])
    w.now += 601
    w.snap()  # recovery: not found -> void
    arr = w.sbatch(["a"])  # the slow submitter's sbatch finally returns
    assert bind_submitted(w.store, "tok00001", 0, arr) == "void"
    assert bind_from_job(w.store, "tok00001", 0, arr) is False  # if the cancel failed, the job fences itself


def test_job_binds_itself_before_submitter():
    w = World()
    w.claim(["a"])
    w.manifest(["a"])
    arr = w.sbatch(["a"])
    assert bind_from_job(w.store, "tok00001", 0, arr) is True
    assert bind_submitted(w.store, "tok00001", 0, arr) == "bound"
    assert bind_from_job(w.store, "tok00001", 0, "999") is False  # another array with the same group


def test_void_attempts_are_skipped_and_numbering_continues():
    w = World()
    w.claim(["a"], token="tokvoid1")
    w.now += 601
    w.snap()
    arr = w.submit(["a"], token="tok00002", n=2)
    s = w.snap()
    assert s.runs["a"].attempt == 2 and s.runs["a"].attempts == 2 and s.runs["a"].job_id == f"{arr}_0"
    assert s.runs["a"].tries == 1  # the voided attempt does not count


def test_refused_submissions_do_not_use_up_max_attempts(tmp_path):
    from slurmkit.project import Project
    from slurmkit.store import Store
    from slurmkit.submit import plan_new, submit

    (tmp_path / ".slurmkit").mkdir()
    project = Project.at(tmp_path)
    c = Collection(name="c", command=["true"], runs=[Run("a")], max_attempts=2)
    sched, store = FakeScheduler(), Store(project.collection_state("c"))
    sched.submit_limit = 0  # every sbatch is refused: the group is voided
    for _ in range(3):
        report = submit(plan_new(refresh(c, store, sched)), project, sched)
        assert report.stopped
    st = refresh(c, store, sched).runs["a"]
    assert st.attempts == 3 and st.tries == 0
    sched.submit_limit = None
    plan = plan_new(refresh(c, store, sched))
    assert [ch.run for ch in plan.chosen] == ["a"] and not plan.skipped.get("at max_attempts")


def test_changed_definition_and_orphans():
    w = World()
    w.submit(["a", "b"])
    w.coll = Collection(name="c", command=["python", "t.py"], runs=[Run("a", {"x": 99})])
    s = w.snap()
    assert s.runs["a"].changed and "b" not in s.runs and s.orphans == {"b": 1}


def test_fold_is_deterministic():
    w = World()
    arr = w.submit(["a", "b"])
    w.sched.finish(f"{arr}_0")
    records = w.sched.query([f"{arr}_0", f"{arr}_1"], [f"{arr}_0"])
    s1 = fold(w.coll, w.store, records, w.now)
    s2 = fold(w.coll, w.store, records, w.now)
    assert s1.runs == s2.runs and s1.to_publish == s2.to_publish


@pytest.mark.parametrize("state, cause", [("CANCELLED", "cancelled"), ("NODE_FAIL", "node_fail"), ("BOOT_FAIL", "node_fail"), ("DEADLINE", "timeout"), ("PREEMPTED", "preempted")])
def test_causes(state, cause):
    w = World(runs=("a",))
    arr = w.submit(["a"])
    w.sched.finish(f"{arr}_0", state, None)
    assert w.snap().runs["a"].cause == cause
