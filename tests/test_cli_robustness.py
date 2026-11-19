"""CLI behaviour: one-line errors, validated options, honest dry runs, unattended init."""

from __future__ import annotations

from pathlib import Path

import yaml

from slurmkit.cli.main import main
from slurmkit.collections import Collection, CollectionManager
from slurmkit.config import get_config


def _project(tmp_path: Path) -> Path:
    config_dir = tmp_path / ".slurmkit"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(yaml.safe_dump({"jobs_dir": ".jobs/"}), encoding="utf-8")
    manager = CollectionManager(config=get_config(project_root=tmp_path, reload=True))
    collection = Collection("sweep/baseline")
    script = tmp_path / "a.job"
    script.write_text("#!/bin/bash\n", encoding="utf-8")
    collection.add_job("a", script_path=script)
    manager.save(collection)
    return config_dir / "config.yaml"


def test_unknown_collection_is_one_line_with_suggestion(tmp_path, capsys):
    config = _project(tmp_path)
    code = main(["--config", str(config), "collections", "show", "sweep/baselin", "--no-refresh"])
    err = capsys.readouterr().err
    assert code == 1
    assert "Traceback" not in err
    assert "Did you mean 'sweep/baseline'?" in err


def test_typo_in_submit_filter_is_rejected_before_submitting(tmp_path, capsys, monkeypatch):
    config = _project(tmp_path)
    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", lambda *a, **k: (_ for _ in ()).throw(AssertionError("submitted!")))
    code = main(["--config", str(config), "submit", "sweep/baseline", "--filter", "falied", "-y"])
    err = capsys.readouterr().err
    assert code == 2
    assert "'falied'" in err and "resubmit" in err


def test_invalid_state_and_ui_values_suggest_alternatives(tmp_path, capsys):
    config = _project(tmp_path)
    assert main(["--config", str(config), "collections", "show", "sweep/baseline", "--state", "runing"]) == 2
    assert "Did you mean 'running'?" in capsys.readouterr().err
    assert main(["--config", str(config), "--ui", "fancy", "collections", "list"]) == 2


def test_dry_run_says_would_submit(tmp_path, capsys):
    config = _project(tmp_path)
    code = main(["--config", str(config), "submit", "sweep/baseline", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "[dry-run] Would submit 1 job(s)" in out
    assert "Submitted" not in out


def test_missing_slurm_warns_once_and_shows_saved_state(tmp_path, capsys, monkeypatch):
    config = _project(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))  # no sacct on PATH
    manager = CollectionManager(config=get_config(project_root=tmp_path, reload=True))
    with manager.transaction("sweep/baseline") as collection:
        collection.jobs[0]["attempts"][0]["job_id"] = "42"
        collection.jobs[0]["attempts"][0]["state"] = "RUNNING"
    code = main(["--config", str(config), "--ui", "plain", "status", "sweep/baseline"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err.count("Warning: Could not refresh from SLURM") == 1
    assert "sacct" in captured.err


def test_init_yes_writes_defaults_without_prompting(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code = main(["init", "--yes"])
    assert code == 0
    assert (tmp_path / ".slurmkit" / "config.yaml").exists()
    assert main(["init", "--yes"]) == 2  # refuses to overwrite without --force


def test_delete_requires_confirmation_when_not_interactive(tmp_path, capsys):
    config = _project(tmp_path)
    assert main(["--config", str(config), "collections", "delete", "sweep/baseline"]) == 2
    assert main(["--config", str(config), "collections", "delete", "sweep/baseline", "-y"]) == 0
