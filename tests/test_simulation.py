"""Randomised interleavings of submitters, recovery, jobs and the scheduler.

Each seed runs several submitters that plan from their own (possibly stale) view, a recoverer
that refreshes at random times (sometimes while the scheduler is unreachable), and a cluster
that starts, finishes, requeues and forgets jobs. Any submitter can crash between any two
protocol steps, and the clock can jump by minutes between steps, so recovery races with slow
submitters. At the end everything quiesces and the invariants of the design are checked.
"""

import random
from collections import defaultdict

import pytest

from slurmkit import Collection, Run, facts
from slurmkit.backend import FakeScheduler
from slurmkit.fold import fold, index_facts
from slurmkit.protocol import (
    bind_from_job,
    bind_submitted,
    claim_attempt,
    group_bind,
    job_name,
    new_token,
    publish_manifest,
)
from slurmkit.store import MemoryStore
from slurmkit.tracker import refresh

N_RUNS = 6


class Sim:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.now = 1_000_000.0
        self.store = MemoryStore()
        self.sched = FakeScheduler(clock=lambda: self.now)
        self.coll = Collection(
            name="sim", command=["true"], runs=[Run(f"r{i}", {"i": i}) for i in range(N_RUNS)],
            done="final.json" if self.rng.random() < 0.5 else None,
        )
        self.executed: dict[tuple[str, int], set[str]] = defaultdict(set)  # (run, attempt) -> array ids that ran it
        self.fenced: list[str] = []
        self.outcomes: dict[str, str] = {}  # job id -> final scheduler state

    # -- actors ------------------------------------------------------------------------

    def submitter(self):
        snap = refresh(self.coll, self.store, self.sched if self.rng.random() < 0.8 else None, now=self.now)
        new = [r for r, st in snap.runs.items() if st.phase == "new"]
        chosen = [r for r in new if self.rng.random() < 0.8]
        groups, i = [], 0
        while i < len(chosen):
            k = self.rng.randint(1, 3)
            groups.append(chosen[i:i + k])
            i += k
        token = new_token()
        for g, members in enumerate(groups):
            won = []
            for r in members:
                yield
                n = snap.runs[r].next_attempt
                if claim_attempt(self.store, r, n, token, g, {"spec_hash": self.coll.spec_hash(self.coll.run(r))}, now=self.now):
                    won.append(f"{r}~a{n}")
            if not won:
                continue
            yield
            publish_manifest(self.store, token, g, won, collection="sim", now=self.now)
            yield
            if group_bind(self.store, token, g) is not None:
                continue  # voided while we were slow
            yield
            array = self.sched.submit("s.sh", job_name=job_name("sim", token, g), array=f"0-{len(won) - 1}")
            yield
            if bind_submitted(self.store, token, g, array) != "bound":
                yield
                self.sched.cancel([array])

    def recoverer_step(self):
        self.sched.fail_queries = self.rng.random() < 0.15
        try:
            refresh(self.coll, self.store, self.sched, now=self.now)
        finally:
            self.sched.fail_queries = False

    def cluster_step(self):
        pending, running = self.sched.pending_tasks(), self.sched.running_tasks()
        roll = self.rng.random()
        if pending and roll < 0.4:
            self._start(self.rng.choice(pending))
        elif running and roll < 0.8:
            self._finish(self.rng.choice(running))
        elif roll < 0.9:
            finished = [t.job_id for a in self.sched.arrays.values() for t in a.tasks if t.state not in ("PENDING", "RUNNING")]
            if finished:
                self.sched.purge(self.rng.choice(finished))

    def _start(self, job_id: str):
        array_id, _, task = job_id.partition("_")
        arr = self.sched.arrays[array_id]
        _, token, g = arr.job_name.rsplit(".", 2)
        group = int(g[1:])
        self.sched.start(job_id)
        if not bind_from_job(self.store, token, group, array_id):
            self.fenced.append(job_id)
            self.sched.finish(job_id, "COMPLETED", 0)  # the wrapper exits without running the command
            return
        run_attempt = self.store.read_json(facts.manifest(token, group))["tasks"][int(task)]
        run, n = run_attempt.split("~a")
        self.executed[(run, int(n))].add(array_id)

    def _finish(self, job_id: str):
        task = self.sched.task(job_id)
        array_id, _, index = job_id.partition("_")
        _, token, g = self.sched.arrays[array_id].job_name.rsplit(".", 2)
        run, n = self.store.read_json(facts.manifest(token, int(g[1:])))["tasks"][int(index)].split("~a")
        state = self.rng.choice(["COMPLETED", "COMPLETED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY", "PREEMPTED", "REQUEUE"])
        signalled = '{"signal": "TERM"}'  # the wrapper forwarded TERM; the command then exited 0
        if state == "REQUEUE":
            if self.rng.random() < 0.7:
                self.store.publish(facts.exit_(run, int(n), task.restart, 0), signalled)
            self.sched.requeue(job_id)
            return
        code = {"COMPLETED": 0, "FAILED": 1}.get(state)
        if code is not None and self.rng.random() < 0.9:
            self.store.publish(facts.exit_(run, int(n), task.restart, code), "{}")
        elif state in ("TIMEOUT", "PREEMPTED") and self.rng.random() < 0.7:
            self.store.publish(facts.exit_(run, int(n), task.restart, 0), signalled)
        if state == "COMPLETED" and self.coll.done and self.rng.random() < 0.7:
            self.store.publish(facts.done(run, int(n), task.restart), "{}")
        self.sched.finish(job_id, state, code)

    # -- driver ------------------------------------------------------------------------

    def run(self):
        submitters = [self.submitter() for _ in range(self.rng.randint(2, 4))]
        started = [False] * len(submitters)
        steps = 0
        while any(s is not None for s in submitters) and steps < 2000:
            steps += 1
            self.now += self.rng.choice([0, 1, 5, 30, 120, 400, 700])
            roll = self.rng.random()
            live = [i for i, s in enumerate(submitters) if s is not None]
            if roll < 0.5 and live:
                i = self.rng.choice(live)
                if started[i] and self.rng.random() < 0.06:
                    submitters[i] = None  # crash
                    continue
                started[i] = True
                try:
                    next(submitters[i])
                except StopIteration:
                    submitters[i] = None
            elif roll < 0.7:
                self.recoverer_step()
            else:
                self.cluster_step()
        # quiesce: recovery past the delay, then let the cluster finish everything
        for _ in range(3):
            self.now += 3600
            refresh(self.coll, self.store, self.sched, now=self.now)
            while self.sched.pending_tasks() or self.sched.running_tasks():
                for job in self.sched.pending_tasks():
                    self._start(job)
                for job in self.sched.running_tasks():
                    self._finish(job)
        self.now += 3600
        return refresh(self.coll, self.store, self.sched, now=self.now)


@pytest.mark.parametrize("seed", range(400))
def test_invariants(seed):
    sim = Sim(seed)
    snap = sim.run()
    store, index = sim.store, index_facts(sim.store)

    # 1. Attempt numbers are 1..k without gaps (claims are exclusive and always max + 1).
    for run, attempts in index.attempts.items():
        claimed = sorted(n for n, a in attempts.items() if a.has_intent)
        assert claimed == list(range(1, len(claimed) + 1)), (run, claimed)

    # 2. Every submission group is decided after quiescence.
    groups = {(index.intent(r, n)["token"], index.intent(r, n)["group"]) for r, a in index.attempts.items() for n in a if a[n].has_intent}
    assert all((t, g) in index.binds for t, g in groups), "undecided group"

    # 3. A command only ever ran for the group's bound array; a void group never ran anything.
    for (run, n), arrays in sim.executed.items():
        intent = index.intent(run, n)
        bind = index.bind(intent["token"], intent["group"])
        assert not bind.get("void"), (run, n, bind)
        assert arrays == {bind["job"]}, (run, n, arrays, bind)

    # 4. At most one attempt of each run ever ran (planning only picks runs with no live attempt).
    ran = defaultdict(set)
    for run, n in sim.executed:
        ran[run].add(n)
    assert all(len(v) == 1 for v in ran.values()), dict(ran)

    # 5. Final state agrees with what happened, with and without the scheduler.
    #    A run is "unknown" only when accounting forgot its job before any refresh saw the end
    #    and the job left no exit report; offline, a run without a kept observation may only
    #    show its job's exit report ("finishing").
    offline = fold(sim.coll, store, None, sim.now)
    for run, st in snap.runs.items():
        assert st.phase in ("new", "final", "unknown"), (run, st)
        if st.phase == "new":
            assert run not in ran
            continue
        assert ran[run] == {st.attempt}
        task = sim.sched.task(st.job_id)
        attempt = index.attempts[run][st.attempt]
        if st.phase == "unknown":
            assert task.purged and not attempt.obs.get(task.restart), (run, st, task)
            continue
        assert (st.state, st.restart) == (task.state, task.restart), (run, st, task)
        if task.state == "COMPLETED" and sim.coll.done:
            assert st.cause == ("ok" if attempt.dones else "no_result"), (run, st)
        off = offline.runs[run]
        if attempt.obs:
            assert (off.phase, off.state, off.cause) == (st.phase, st.state, st.cause), (run, off, st)
        else:
            assert st.note and "inferred" in st.note and off.phase == "finishing", (run, st, off)


def test_simulation_exercises_the_hard_cases():
    """Guard against a vacuous simulation: the races the invariants are about must occur."""
    seen = defaultdict(int)
    for seed in range(150):
        sim = Sim(seed)
        snap = sim.run()
        index = index_facts(sim.store)
        for token, group in index.binds:
            body = index.bind(token, group)
            seen["void" if body.get("void") else "bound by " + body["by"]] += 1
            if body.get("void") and body["why"] == "not found in the scheduler":
                seen["voided after manifest"] += 1
        seen["fenced"] += len(sim.fenced)
        seen["requeued"] += sum(st.restart > 0 for st in snap.runs.values())
        seen["inferred"] += sum(bool(st.note and "inferred" in st.note) for st in snap.runs.values())
    for case in ("bound by submit", "bound by job", "bound by recover", "voided after manifest", "fenced", "requeued", "inferred"):
        assert seen[case] > 0, (case, dict(seen))
