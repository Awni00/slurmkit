"""Regression tests for locking, provenance, time handling and submission durability."""

from __future__ import annotations

import multiprocessing
import threading
from datetime import datetime, timedelta

import pytest
import yaml

from slurmkit.collections import Collection, CollectionManager
from slurmkit.config import find_project_root, get_config
from slurmkit.utils.time import format_duration, humanize_delta, parse_ts, seconds_between
from slurmkit.workflows.jobs import execute_submit_collection, plan_submit_collection


# --------------------------------------------------------------------------- time


def test_naive_timestamps_are_local_time():
    """sacct reports naive local times; they must not be read as UTC."""
    started = (datetime.now() - timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%S")
    elapsed = seconds_between(started)
    assert elapsed is not None and 0 <= elapsed < 60


def test_parse_ts_handles_offsets_and_unknown_values():
    assert parse_ts("2026-11-18T10:00:00-05:00").utcoffset() == timedelta(hours=-5)
    assert parse_ts("2026-11-18T15:00:00Z").utcoffset() == timedelta(0)
    assert parse_ts("Unknown") is None
    assert parse_ts("") is None
    assert parse_ts(None) is None


def test_format_helpers():
    assert format_duration(4) == "4s"
    assert format_duration(185) == "3m 05s"
    assert format_duration(7440) == "2h 04m"
    assert humanize_delta(datetime.now().astimezone()) == "just now"
    assert humanize_delta(datetime.now() - timedelta(hours=3)) == "3h ago"


# --------------------------------------------------------------------------- locking


def _manager(tmp_path):
    config = get_config(project_root=tmp_path, reload=True)
    return CollectionManager(config=config)


def test_lock_is_reentrant_so_save_inside_lock_does_not_deadlock(tmp_path):
    """This used to hang forever in `notify collection-final`."""
    manager = _manager(tmp_path)
    manager.save(Collection("exp"))
    finished = threading.Event()

    def _run():
        with manager.lock("exp"):
            collection = manager.load("exp")
            collection.add_job("a")
            manager.save(collection)
        finished.set()

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert finished.is_set(), "save() inside lock() deadlocked"
    assert [job["job_name"] for job in manager.load("exp").jobs] == ["a"]


def test_transaction_saves_only_on_change(tmp_path):
    manager = _manager(tmp_path)
    manager.save(Collection("exp"))
    path = manager.get_collection_path("exp")
    before = path.stat().st_mtime_ns

    with manager.transaction("exp"):
        pass
    assert path.stat().st_mtime_ns == before

    with manager.transaction("exp") as collection:
        collection.add_job("a")
    assert len(manager.load("exp").jobs) == 1


def _add_jobs(project_root: str, prefix: str, count: int) -> None:
    config = get_config(project_root=project_root, reload=True)
    manager = CollectionManager(config=config)
    for index in range(count):
        with manager.transaction("shared") as collection:
            collection.add_job(f"{prefix}-{index}")


def test_concurrent_writers_do_not_lose_updates(tmp_path):
    manager = _manager(tmp_path)
    manager.save(Collection("shared"))
    ctx = multiprocessing.get_context("spawn")
    workers = [ctx.Process(target=_add_jobs, args=(str(tmp_path), name, 15)) for name in ("a", "b")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
    assert all(worker.exitcode == 0 for worker in workers)
    assert len(manager.load("shared").jobs) == 30


# --------------------------------------------------------------------------- provenance


def test_loading_does_not_stamp_current_host_or_git(tmp_path):
    manager = _manager(tmp_path)
    path = manager.get_collection_path("old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "name": "old",
                "cluster": None,
                "jobs": [
                    {
                        "job_name": "a",
                        "attempts": [{"kind": "primary", "job_id": "1", "hostname": None, "custom_note": "keep me"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    collection = manager.load("old")
    attempt = collection.jobs[0]["attempts"][0]
    assert collection.cluster is None
    assert attempt["hostname"] is None
    assert attempt["git_commit_id"] is None
    assert attempt["custom_note"] == "keep me"

    manager.save(collection)
    assert manager.load("old").jobs[0]["attempts"][0]["custom_note"] == "keep me"


def test_refresh_skips_attempts_from_other_clusters(monkeypatch, tmp_path):
    _manager(tmp_path)
    collection = Collection("x")
    collection.add_job("here", job_id="10", state="RUNNING")
    collection.add_job("there", job_id="10", state="RUNNING")
    collection.jobs[0]["attempts"][0]["cluster"] = "grace"
    collection.jobs[1]["attempts"][0]["cluster"] = "misha"
    queried = []

    def fake_states(job_ids):
        queried.extend(job_ids)
        return {"10": {"state": "COMPLETED", "start": None, "end": "2026-01-01T00:00:00", "raw_state": None}}

    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: "grace")
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", fake_states)

    collection.refresh_states()

    assert queried == ["10"]
    assert collection.jobs[0]["attempts"][0]["state"] == "COMPLETED"
    assert collection.jobs[1]["attempts"][0]["state"] == "RUNNING"


def test_project_root_is_found_from_a_subdirectory(tmp_path):
    (tmp_path / ".slurmkit").mkdir()
    nested = tmp_path / "experiments" / "lr"
    nested.mkdir(parents=True)
    assert find_project_root(nested) == tmp_path.resolve()


# --------------------------------------------------------------------------- submission durability


def test_interrupted_submit_keeps_job_ids_already_submitted(monkeypatch, tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    for name in ("a", "b", "c"):
        script = tmp_path / f"{name}.job"
        script.write_text("#!/bin/bash\n", encoding="utf-8")
        collection.add_job(name, script_path=script)
    manager.save(collection)

    calls = {"n": 0}

    def fake_submit(path, dry_run=False):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return True, str(100 + calls["n"]), "Submitted"

    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", fake_submit)
    plan = plan_submit_collection(collection=manager.load("exp"), filter_name="unsubmitted")
    with pytest.raises(KeyboardInterrupt):
        execute_submit_collection(manager=manager, plan=plan, delay=0, dry_run=False)

    saved = {job["job_name"]: job["attempts"][0]["job_id"] for job in manager.load("exp").jobs}
    assert saved == {"a": "101", "b": "102", "c": None}


def test_submitting_an_already_submitted_job_adds_an_attempt(monkeypatch, tmp_path):
    manager = _manager(tmp_path)
    script = tmp_path / "a.job"
    script.write_text("#!/bin/bash\n", encoding="utf-8")
    collection = Collection("exp")
    collection.add_job("a", script_path=script, job_id="100", state="FAILED")
    manager.save(collection)
    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", lambda path, dry_run=False: (True, "200", "ok"))

    plan = plan_submit_collection(collection=manager.load("exp"), filter_name="all")
    execute_submit_collection(manager=manager, plan=plan, delay=0, dry_run=False)

    attempts = manager.load("exp").jobs[0]["attempts"]
    assert [attempt["job_id"] for attempt in attempts] == ["100", "200"]
    assert attempts[0]["state"] == "FAILED"


def test_done_file_never_overrides_a_state_slurm_reported(monkeypatch, tmp_path):
    _manager(tmp_path)
    (tmp_path / "res").mkdir()
    (tmp_path / "res" / "done.json").write_text("{}", encoding="utf-8")
    collection = Collection("x")
    timed_out = collection.add_job("timed_out", job_id="1", state="TIMEOUT", completed_at="2026-01-01T00:00:00")
    purged = collection.add_job("purged", job_id="2", state="RUNNING", submitted_at="2026-01-01T00:00:00")
    for job in (timed_out, purged):
        job["done_path"] = "res/done.json"
    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: None)
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", lambda ids: {})  # sacct forgot job 2

    collection.refresh_states()

    assert collection.get_job("timed_out")["attempts"][0]["state"] == "TIMEOUT"
    assert collection.get_job("purged")["attempts"][0]["state"] == "COMPLETED"


def test_failing_sacct_raises_instead_of_looking_like_no_record(monkeypatch):
    from types import SimpleNamespace

    from slurmkit.slurm import SlurmCommandError, get_canonical_sacct_states

    monkeypatch.setattr(
        "slurmkit.slurm.run_command",
        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="sacct: error: Problem talking to the database"),
    )
    with pytest.raises(SlurmCommandError, match="Problem talking to the database"):
        get_canonical_sacct_states(["1"])


def test_stale_done_marker_written_before_submission_is_ignored(monkeypatch, tmp_path):
    import os

    _manager(tmp_path)
    marker = tmp_path / "res" / "done.json"
    marker.parent.mkdir()
    marker.write_text("{}", encoding="utf-8")
    os.utime(marker, (1_000_000_000, 1_000_000_000))  # written long before the job was submitted
    collection = Collection("x")
    job = collection.add_job("old_marker", job_id="3", state="RUNNING", submitted_at="2026-01-01T00:00:00")
    job["done_path"] = "res/done.json"
    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: None)
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", lambda ids: {})

    collection.refresh_states()

    assert job["attempts"][0]["state"] == "RUNNING"


def test_requeueable_and_provisional_states_are_queried_again(monkeypatch, tmp_path):
    _manager(tmp_path)
    collection = Collection("x")
    from slurmkit.utils.time import now_iso

    preempted = collection.add_job("preempted", job_id="1", state="PREEMPTED", completed_at=now_iso())
    preempted["attempts"][0]["raw_state"] = {"resolution": {"rule": "batch_cancelled_parent_preempted"}}
    settled = collection.add_job("settled", job_id="2", state="COMPLETED", completed_at="2026-01-01T00:00:00")
    settled["attempts"][0]["raw_state"] = {"resolution": {"rule": "batch_completed_exit_zero"}}
    trapped = collection.add_job("trapped", job_id="3", state="FAILED", completed_at="2026-01-01T00:00:00")
    trapped["attempts"][0]["raw_state"] = {"resolution": {"rule": "trigger_exit_code"}}
    queried = []

    def fake(ids):
        queried.append(sorted(ids))
        return {
            "1": {"state": "COMPLETED", "start": None, "end": "2026-01-02T00:00:00", "raw_state": {"resolution": {"rule": "x"}}},
            "3": {"state": "TIMEOUT", "start": None, "end": "2026-01-01T00:00:00", "raw_state": {"resolution": {"rule": "y"}}},
        }

    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: None)
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", fake)
    collection.refresh_states()

    assert queried == [["1", "3"]]  # the settled job is not asked about again
    assert preempted["attempts"][0]["state"] == "COMPLETED"  # requeued and finished
    assert trapped["attempts"][0]["state"] == "TIMEOUT"  # sacct refines the trap's FAILED


def _submit_then_die(project_root: str) -> None:
    import os
    import signal

    import slurmkit.workflows.jobs as jobs

    config = get_config(project_root=project_root, reload=True)
    manager = CollectionManager(config=config)
    calls = {"n": 0}

    def fake_submit(path, dry_run=False):
        calls["n"] += 1
        if calls["n"] == 3:
            os.kill(os.getpid(), signal.SIGKILL)  # no finally, no flush
        return True, str(700 + calls["n"]), "Submitted"

    jobs.submit_job = fake_submit
    plan = plan_submit_collection(collection=manager.load("exp"), filter_name="unsubmitted")
    execute_submit_collection(manager=manager, plan=plan, delay=0, dry_run=False)


def test_job_ids_survive_sigkill_during_submit(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    for name in ("a", "b", "c"):
        script = tmp_path / f"{name}.job"
        script.write_text("#!/bin/bash\n", encoding="utf-8")
        collection.add_job(name, script_path=script)
    manager.save(collection)

    worker = multiprocessing.get_context("spawn").Process(target=_submit_then_die, args=(str(tmp_path),))
    worker.start()
    worker.join(timeout=60)
    assert worker.exitcode == -9

    # A later read replays the journal; the next write saves it and removes the journal.
    assert {job["job_name"]: job["attempts"][0]["job_id"] for job in manager.load("exp").jobs} == {
        "a": "701", "b": "702", "c": None,
    }
    with manager.transaction("exp"):
        pass
    assert manager._journal_glob("exp") == []
    assert not any(manager.journal_dir.rglob("*.jsonl"))
    assert manager.load("exp").get_job("b")["attempts"][0]["state"] == "PENDING"



def _refresh_with(monkeypatch, collection, answers):
    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: None)
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", lambda ids: answers)
    collection.refresh_states()


def test_requeued_job_after_its_trap_ran_follows_sacct_again(monkeypatch, tmp_path):
    """Preempted with requeue: the trap recorded FAILED, then SLURM ran the job again."""
    _manager(tmp_path)
    collection = Collection("x")
    job = collection.add_job("a", job_id="1", state="FAILED", started_at="2026-11-19T10:00:00", completed_at="2026-11-19T11:00:00")
    attempt = job["attempts"][0]
    attempt["raw_state"] = {"resolution": {"rule": "trigger_exit_code"}}

    # Same run still finishing: sacct lags behind the trap -> keep the trap's outcome.
    _refresh_with(monkeypatch, collection, {"1": {"state": "RUNNING", "start": "2026-11-19T10:00:00", "end": None, "raw_state": {"resolution": {"rule": "live"}}}})
    assert attempt["state"] == "FAILED"

    # Requeued: pending again -> follow sacct, and the old end time goes away.
    _refresh_with(monkeypatch, collection, {"1": {"state": "PENDING", "start": None, "end": None, "raw_state": {"resolution": {"rule": "queue"}}}})
    assert attempt["state"] == "PENDING" and attempt["completed_at"] is None


def test_requeued_run_that_started_after_the_trap_is_running(monkeypatch, tmp_path):
    _manager(tmp_path)
    collection = Collection("x")
    job = collection.add_job("a", job_id="1", state="FAILED", started_at="2026-11-19T10:00:00", completed_at="2026-11-19T11:00:00")
    attempt = job["attempts"][0]
    attempt["raw_state"] = {"resolution": {"rule": "trigger_exit_code"}}
    _refresh_with(monkeypatch, collection, {"1": {"state": "RUNNING", "start": "2026-11-19T11:05:00", "end": None, "raw_state": {"resolution": {"rule": "live"}}}})
    assert attempt["state"] == "RUNNING" and attempt["completed_at"] is None


def test_second_trap_after_requeue_replaces_the_first(tmp_path):
    from slurmkit.notifications import NotificationService

    collection = Collection("x")
    job = collection.add_job("a", job_id="1", state="FAILED", completed_at="2026-11-19T11:00:00")
    job["attempts"][0]["raw_state"] = {"resolution": {"rule": "trigger_exit_code"}}
    assert NotificationService.apply_trigger_state(collection, "1", 0)
    assert job["attempts"][0]["state"] == "COMPLETED"

    confirmed = collection.add_job("b", job_id="2", state="TIMEOUT", completed_at="2026-11-19T11:00:00")
    confirmed["attempts"][0]["raw_state"] = {"resolution": {"rule": "batch_cancelled_parent_timeout"}}
    assert not NotificationService.apply_trigger_state(collection, "2", 0)
    assert confirmed["attempts"][0]["state"] == "TIMEOUT"


def test_old_preempted_jobs_eventually_settle(monkeypatch, tmp_path):
    _manager(tmp_path)
    collection = Collection("x")
    job = collection.add_job("a", job_id="1", state="PREEMPTED", completed_at="2026-01-01T00:00:00")
    job["attempts"][0]["raw_state"] = {"resolution": {"rule": "batch_cancelled_parent_preempted"}}
    queried = []
    monkeypatch.setattr("slurmkit.collections.current_cluster_name", lambda: None)
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", lambda ids: queried.append(ids) or {})
    collection.refresh_states()
    assert queried == []
