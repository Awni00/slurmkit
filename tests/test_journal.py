"""Submission journal: isolation, cleanup, and never losing an accepted job id."""

from __future__ import annotations

import json
import os

from slurmkit.collections import Collection, CollectionManager, SubmissionJournal
from slurmkit.config import get_config
from slurmkit.workflows.jobs import execute_submit_collection, plan_submit_collection


def _manager(tmp_path):
    return CollectionManager(config=get_config(project_root=tmp_path, reload=True))


def _entry(job_name, job_id):
    return {"kind": "submit", "job_name": job_name, "job_id": job_id, "submitted_at": "2026-01-01T00:00:00+00:00"}


def _write_journal(manager, name, *entries, raw_tail=""):
    directory = manager._journal_dir_for(name)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"otherhost.4242.{len(list(directory.glob('*')))}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries) + raw_tail, encoding="utf-8")
    return path


def test_journals_do_not_leak_between_collections_with_dotted_names(tmp_path):
    manager = _manager(tmp_path)
    for name in ("exp", "exp.v2"):
        collection = Collection(name)
        collection.add_job("a")
        manager.save(collection)
    _write_journal(manager, "exp.v2", _entry("a", "555"))

    assert manager.load("exp").jobs[0]["attempts"][0]["job_id"] is None
    with manager.transaction("exp"):
        pass
    assert manager.load("exp.v2").jobs[0]["attempts"][0]["job_id"] == "555"


def test_stale_journal_is_saved_once_then_removed(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    collection.add_job("a")
    manager.save(collection)
    path = _write_journal(manager, "exp", _entry("a", "777"), raw_tail='{"kind": "subm')  # torn last line

    with manager.transaction("exp"):
        pass
    assert not path.exists()
    assert manager.load("exp").jobs[0]["attempts"][0]["job_id"] == "777"

    saved = manager.get_collection_path("exp").stat().st_mtime_ns
    with manager.transaction("exp"):
        pass
    assert manager.get_collection_path("exp").stat().st_mtime_ns == saved  # no rewrite loop


def test_live_writer_journal_is_replayed_but_kept(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    collection.add_job("a")
    manager.save(collection)
    writer = manager.journal_writer("exp")
    assert writer.append(_entry("a", "11"))

    with manager.transaction("exp"):
        pass
    assert writer.path.exists()  # its writer still holds the lock
    assert manager.load("exp").jobs[0]["attempts"][0]["job_id"] == "11"
    writer.close(remove=True)
    assert not writer.path.exists()


def test_journal_that_grew_after_replay_is_not_removed(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    collection.add_job("a")
    collection.add_job("b")
    manager.save(collection)
    path = _write_journal(manager, "exp", _entry("a", "1"))
    replay = manager._replay_journals(manager.load("exp"))
    with open(path, "a", encoding="utf-8") as handle:  # a late append after the replay
        handle.write(json.dumps(_entry("b", "2")) + "\n")
    os.utime(path, ns=(replay.files[0][2] + 10**9, replay.files[0][2] + 10**9))

    manager._prune_journals(replay)
    assert path.exists()


def test_entries_for_unknown_jobs_are_kept_not_dropped(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    collection.add_job("a")
    manager.save(collection)
    path = _write_journal(manager, "exp", _entry("gone", "9"))
    with manager.transaction("exp"):
        pass
    assert path.exists()


def test_delete_removes_journals_so_a_recreated_collection_is_clean(tmp_path):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    collection.add_job("a")
    manager.save(collection)
    _write_journal(manager, "exp", _entry("a", "777"))

    manager.delete("exp")
    fresh = Collection("exp")
    fresh.add_job("a")
    manager.save(fresh)
    assert manager.load("exp").jobs[0]["attempts"][0]["job_id"] is None


def test_journal_write_failure_still_saves_the_job_id(tmp_path, monkeypatch, capsys):
    manager = _manager(tmp_path)
    collection = Collection("exp")
    script = tmp_path / "a.job"
    script.write_text("#!/bin/bash\n", encoding="utf-8")
    collection.add_job("a", script_path=script)
    manager.save(collection)

    def broken_append(self, entry):
        self.error = "[Errno 122] Disk quota exceeded"
        return False

    monkeypatch.setattr(SubmissionJournal, "append", broken_append)
    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", lambda path, dry_run=False: (True, "901", "ok"))
    plan = plan_submit_collection(collection=manager.load("exp"), filter_name="unsubmitted")
    execute_submit_collection(manager=manager, plan=plan, delay=0, dry_run=False)

    assert manager.load("exp").jobs[0]["attempts"][0]["job_id"] == "901"
    assert "could not write the submission journal" in capsys.readouterr().err
