"""CLI flows for plan / generate / submit with collection.py, YAML de-duplication and export."""

from __future__ import annotations

import csv
import io
import textwrap
from pathlib import Path

import yaml

from slurmkit.cli.main import main
from slurmkit.collections import CollectionManager
from slurmkit.config import get_config


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".slurmkit").mkdir()
    config = tmp_path / ".slurmkit" / "config.yaml"
    config.write_text(yaml.safe_dump({"jobs_dir": ".jobs/"}), encoding="utf-8")
    return config


def _definition(tmp_path: Path, seeds: int = 2) -> Path:
    path = tmp_path / "exp" / "collection.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        textwrap.dedent(
            f"""
            from slurmkit import Collection, Run
            COLLECTION = Collection(
                name="exp/v1",
                command=["python", "train.py"],
                runs=[Run(f"s{{seed}}", {{"seed": seed}}) for seed in range({seeds})],
            )
            """
        ),
        encoding="utf-8",
    )
    return path


def _manager(tmp_path: Path) -> CollectionManager:
    return CollectionManager(config=get_config(project_root=tmp_path, reload=True))


def test_plan_then_submit_collection_py(tmp_path, monkeypatch, capsys):
    config = _project(tmp_path)
    path = _definition(tmp_path)
    submitted = []

    def fake_submit(script, dry_run=False):
        submitted.append(Path(script).name)
        return True, str(500 + len(submitted)), "Submitted batch job"

    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", fake_submit)

    assert main(["--config", str(config), "plan", str(path)]) == 0
    out = capsys.readouterr().out
    assert "2 new" in out and "Next: slurmkit submit" in out
    assert not _manager(tmp_path).exists("exp/v1")  # plan is read-only

    assert main(["--config", str(config), "submit", str(path), "-y"]) == 0
    assert submitted == ["s0.job", "s1.job"]

    # Widen to 3 seeds: only the new run is submitted.
    _definition(tmp_path, seeds=3)
    assert main(["--config", str(config), "submit", str(path), "-y"]) == 0
    assert submitted[-1] == "s2.job" and len(submitted) == 3
    jobs = {job["job_name"]: job["attempts"][0]["job_id"] for job in _manager(tmp_path).load("exp/v1").jobs}
    assert jobs == {"s0": "501", "s1": "502", "s2": "503"}


def test_status_accepts_collection_py_path(tmp_path, capsys):
    config = _project(tmp_path)
    path = _definition(tmp_path)
    assert main(["--config", str(config), "generate", str(path), "-y"]) == 0
    assert main(["--config", str(config), "status", str(path), "--json", "--no-refresh"]) == 0
    assert '"exp/v1"' in capsys.readouterr().out


def test_yaml_generate_twice_does_not_duplicate(tmp_path, capsys):
    config = _project(tmp_path)
    (tmp_path / "t.job.j2").write_text("#!/bin/bash\necho {{ lr }}\n", encoding="utf-8")
    spec = tmp_path / "spec.yaml"
    spec.write_text(
        yaml.safe_dump(
            {
                "name": "y",
                "template": "t.job.j2",
                "job_subdir": "y",
                "parameters": {"mode": "grid", "values": {"lr": [0.1, 0.2]}},
                "job_name_pattern": "lr{{ lr }}",
            }
        ),
        encoding="utf-8",
    )
    assert main(["--config", str(config), "generate", str(spec), "--into", "y", "-y"]) == 0
    assert main(["--config", str(config), "generate", str(spec), "--into", "y", "-y"]) == 0
    assert "already in the collection" in capsys.readouterr().out
    assert len(_manager(tmp_path).load("y").jobs) == 2
    assert main(["--config", str(config), "generate", str(spec), "--into", "y", "-y", "--allow-duplicates"]) == 0
    assert len(_manager(tmp_path).load("y").jobs) == 4

    # Another collection from the same spec would overwrite y's scripts.
    assert main(["--config", str(config), "generate", str(spec), "--into", "z", "-y"]) == 1
    assert "already tracked by 'y'" in capsys.readouterr().err


def test_export_csv_to_stdout(tmp_path, capsys):
    config = _project(tmp_path)
    path = _definition(tmp_path)
    assert main(["--config", str(config), "generate", str(path), "-y"]) == 0
    capsys.readouterr()
    assert main(["--config", str(config), "collections", "export", "exp/v1"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert [row["job_name"] for row in rows] == ["s0", "s1"]
    assert rows[0]["state"] == "not_submitted"
    assert rows[1]["param.seed"] == "1"


def test_resubmit_dry_run_with_regeneration_reports_cleanly(tmp_path, monkeypatch, capsys):
    config = _project(tmp_path)
    path = _definition(tmp_path)
    assert main(["--config", str(config), "generate", str(path), "-y"]) == 0
    manager = _manager(tmp_path)
    with manager.transaction("exp/v1") as tracked:
        for job in tracked.jobs:
            job["attempts"][0].update(job_id="9", state="TIMEOUT", completed_at="2026-01-01T00:00:00")
    monkeypatch.setattr("slurmkit.collections.get_canonical_sacct_states", lambda ids: {})
    capsys.readouterr()
    code = main(["--config", str(config), "resubmit", "exp/v1", "--filter", "timeout", "--extra-params", "resume=true", "--dry-run"])
    captured = capsys.readouterr()
    assert code == 0
    assert "Script not found" not in captured.err
    assert "Extra params: resume=true" in captured.out
    assert "[dry-run] Would resubmit 2 job(s)" in captured.out


def test_submit_picks_collection_with_into(tmp_path, monkeypatch):
    config = _project(tmp_path)
    path = tmp_path / "multi.py"
    path.write_text(
        "from slurmkit import Collection, Run\n"
        "COLLECTIONS = [Collection(name=n, command=['echo'], runs=[Run('a')]) for n in ('one', 'two')]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("slurmkit.workflows.jobs.submit_job", lambda script, dry_run=False: (True, "9", "ok"))
    assert main(["--config", str(config), "submit", str(path), "-y"]) == 2
    assert main(["--config", str(config), "submit", str(path), "--into", "two", "-y"]) == 0
    assert _manager(tmp_path).exists("two") and not _manager(tmp_path).exists("one")
