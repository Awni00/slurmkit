"""Python-defined collections, idempotent sync, clash guard and export."""

from __future__ import annotations

import csv
import io
import json
import textwrap
from pathlib import Path

import pytest
import yaml

from slurmkit.collections import CollectionManager
from slurmkit.config import get_config
from slurmkit.define import Collection, Run, grid, params_to_flags
from slurmkit.definitions import (
    DefinitionError,
    execute_definition_sync,
    load_definition,
    plan_definition,
    runs_to_submit,
)
from slurmkit.export import collection_rows, format_rows


# --------------------------------------------------------------------------- API


def test_grid_positional_and_keyword():
    assert list(grid([1, 2], "ab")) == [(1, "a"), (1, "b"), (2, "a"), (2, "b")]
    assert list(grid(lr=[0.1], seed=range(2))) == [{"lr": 0.1, "seed": 0}, {"lr": 0.1, "seed": 1}]
    with pytest.raises(TypeError):
        list(grid([1], lr=[2]))


def test_params_to_flags_rules():
    flags = params_to_flags({"batch_size": 32, "use_amp": True, "debug": False, "tag": None, "layers": [1, 2]})
    assert flags == ["--batch-size", "32", "--use-amp", "--layers", "[1,2]"]
    assert params_to_flags({"batch_size": 1}, style="snake") == ["--batch_size", "1"]


def test_run_validation():
    with pytest.raises(ValueError):
        Run("bad id with spaces", {})
    with pytest.raises(TypeError):
        Run("ok", {"x": object()})


def test_collection_validation():
    with pytest.raises(ValueError, match="exactly one"):
        Collection(name="x", runs=[])
    with pytest.raises(ValueError, match="duplicate run id"):
        Collection(name="x", command=["echo"], runs=[Run("a"), Run("a")])
    with pytest.raises(ValueError, match="results="):
        Collection(name="x", command=["echo"], done_when="done.json", runs=[])


def test_command_rendering_and_slurm_merge():
    definition = Collection(
        name="sweep/v1",
        command=["python", "train.py", "--out", "{results_dir}"],
        slurm={"time": "01:00:00", "gres": "gpu:1"},
        resources=lambda run: {"mem": "64G"} if run.params["bs"] > 32 else {},
        results="results/{collection}/{run_id}",
        runs=[Run("a", {"bs": 64, "lr": 0.1}, slurm={"time": "02:00:00"})],
    )
    run = definition.runs[0]
    assert definition.command_for(run) == "python train.py --out results/sweep/v1/a --bs 64 --lr 0.1"
    assert definition.slurm_args(run, {"partition": "gpu", "time": "24:00:00"}) == {
        "partition": "gpu",
        "time": "02:00:00",
        "gres": "gpu:1",
        "mem": "64G",
    }
    shell = Collection(name="s", command="echo {lr} > {results_dir}/x", results="r/{run_id}", runs=[run])
    assert shell.command_for(run) == "echo 0.1 > r/a/x"


# --------------------------------------------------------------------------- project helpers


def _project(tmp_path: Path):
    (tmp_path / ".slurmkit").mkdir()
    (tmp_path / ".slurmkit" / "config.yaml").write_text(
        yaml.safe_dump({"jobs_dir": ".jobs/", "slurm_defaults": {"partition": "gpu"}}), encoding="utf-8"
    )
    config = get_config(project_root=tmp_path, reload=True)
    return config, CollectionManager(config=config)


def _write_definition(tmp_path: Path, lrs=(0.1, 0.2), seeds=2, extra: str = "") -> Path:
    path = tmp_path / "experiments" / "sweep" / "collection.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / "shared.py").write_text("PARTITION = 'gpu'\n", encoding="utf-8")
    path.write_text(
        textwrap.dedent(
            f"""
            from slurmkit import Collection, Run, grid
            from shared import PARTITION   # sibling helper modules are importable

            COLLECTION = Collection(
                name="sweep/v1",
                description="test sweep",
                command=["python", "train.py"],
                slurm={{"partition": PARTITION, "time": "00:10:00"}},
                results="results/{{collection}}/{{run_id}}",
                done_when="final.json",
                metrics="metrics.json",
                runs=[Run(f"lr{{lr}}_s{{s}}", {{"lr": lr, "seed": s}}, tags=("t",)) for lr, s in grid({list(lrs)}, range({seeds}))],
                {extra}
            )
            """
        ),
        encoding="utf-8",
    )
    return path


# --------------------------------------------------------------------------- load / plan / sync


def test_load_definition_errors_are_clear(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(DefinitionError, match="does not define COLLECTION"):
        load_definition(bad)
    broken = tmp_path / "broken.py"
    broken.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    with pytest.raises(DefinitionError, match="boom"):
        load_definition(broken)


def test_sync_writes_scripts_and_is_idempotent(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path)
    definition = load_definition(path, project_root=tmp_path)

    plan = plan_definition(config=config, manager=manager, definition=definition)
    assert [run.id for run in plan.new_runs] == ["lr0.1_s0", "lr0.1_s1", "lr0.2_s0", "lr0.2_s1"]
    execute_definition_sync(config=config, manager=manager, plan=plan)

    tracked = manager.load("sweep/v1")
    assert [job["job_name"] for job in tracked.jobs] == [run.id for run in definition.runs]
    job = tracked.get_job("lr0.1_s0")
    assert job["tags"] == ["t"]
    assert job["results_dir"] == "results/sweep/v1/lr0.1_s0"
    assert tracked.generation["source"] == {"kind": "python", "path": "experiments/sweep/collection.py", "collection": "sweep/v1"}

    script = Path(job["attempts"][0]["script_path"]).read_text()
    assert "#SBATCH --partition=gpu" in script
    assert "#SBATCH --time=00:10:00" in script
    assert "python train.py --lr 0.1 --seed 0" in script
    assert "export SLURMKIT_RESULTS_DIR=results/sweep/v1/lr0.1_s0" in script
    assert ".jobs/sweep/v1/logs/lr0.1_s0.%j.out" in script

    # Second run: nothing new.
    again = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert again.new_runs == [] and len(again.tracked) == 4

    # Widen the grid: only the new runs are added.
    path = _write_definition(tmp_path, lrs=(0.1, 0.2, 0.3))
    widened = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert [run.id for run in widened.new_runs] == ["lr0.3_s0", "lr0.3_s1"]
    execute_definition_sync(config=config, manager=manager, plan=widened)
    assert len(manager.load("sweep/v1").jobs) == 6


def test_done_runs_are_skipped_and_removed_runs_reported(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path)
    done_dir = tmp_path / "results" / "sweep" / "v1" / "lr0.1_s0"
    done_dir.mkdir(parents=True)
    (done_dir / "final.json").write_text("{}", encoding="utf-8")

    plan = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert [run.id for run in plan.done_runs] == ["lr0.1_s0"]
    result = execute_definition_sync(config=config, manager=manager, plan=plan)
    assert result["added"] == 3
    assert runs_to_submit(plan, manager.load("sweep/v1")) == ["lr0.1_s1", "lr0.2_s0", "lr0.2_s1"]

    shrunk = _write_definition(tmp_path, lrs=(0.2,))
    plan = plan_definition(config=config, manager=manager, definition=load_definition(shrunk, project_root=tmp_path))
    assert sorted(plan.removed) == ["lr0.1_s1"]


def test_changed_params_need_update(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=1)
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    path.write_text(path.read_text().replace('{"lr": lr, "seed": s}', '{"lr": lr, "seed": s, "epochs": 5}'))
    plan = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert [run.id for run in plan.changed_runs] == ["lr0.1_s0"]
    execute_definition_sync(config=config, manager=manager, plan=plan, update=True)
    job = manager.load("sweep/v1").get_job("lr0.1_s0")
    assert job["parameters"]["epochs"] == 5
    assert "--epochs 5" in Path(job["attempts"][0]["script_path"]).read_text()


def test_script_clash_with_another_collection_is_refused(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, extra='job_subdir="shared"')
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    other = load_definition(path, project_root=tmp_path)
    plan = plan_definition(config=config, manager=manager, definition=other, name_override="sweep/copy")
    assert plan.clashes
    with pytest.raises(FileExistsError, match="sweep/v1"):
        execute_definition_sync(config=config, manager=manager, plan=plan)
    execute_definition_sync(config=config, manager=manager, plan=plan, force=True)


# --------------------------------------------------------------------------- export


def test_export_rows_include_params_and_metrics(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=2)
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    with manager.transaction("sweep/v1") as tracked:
        attempt = tracked.get_job("lr0.1_s0")["attempts"][0]
        attempt.update(job_id="7", state="COMPLETED", started_at="2026-01-01T10:00:00", completed_at="2026-01-01T10:05:30")
    results = tmp_path / "results" / "sweep" / "v1" / "lr0.1_s0"
    results.mkdir(parents=True)
    (results / "metrics.json").write_text(json.dumps({"val": {"acc": 0.91}, "loss": 0.2}), encoding="utf-8")

    rows = collection_rows(manager.load("sweep/v1"), config=config)
    first = rows[0]
    assert first["state"] == "completed" and first["runtime_s"] == 330
    assert first["metrics"] == {"val.acc": 0.91, "loss": 0.2}
    assert rows[1]["state"] == "not_submitted"

    table = list(csv.DictReader(io.StringIO(format_rows(rows, "csv"))))
    assert table[0]["param.lr"] == "0.1"
    assert table[0]["metric.val.acc"] == "0.91"
    assert table[1]["metric.val.acc"] == ""
    assert json.loads(format_rows(rows, "json"))[0]["params"] == {"lr": 0.1, "seed": 0}


def test_update_never_rewrites_a_submitted_attempt(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=1)
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    with manager.transaction("sweep/v1") as tracked:
        tracked.jobs[0]["attempts"][0].update(job_id="5", state="COMPLETED", completed_at="2026-01-01T00:00:00")
    script = Path(manager.load("sweep/v1").jobs[0]["attempts"][0]["script_path"])
    before = script.read_text()

    path.write_text(path.read_text().replace('{"lr": lr, "seed": s}', '{"lr": lr, "seed": s, "epochs": 5}'))
    plan = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    result = execute_definition_sync(config=config, manager=manager, plan=plan, update=True)

    assert result["already_submitted"] == ["lr0.1_s0"]
    job = manager.load("sweep/v1").jobs[0]
    assert script.read_text() == before                      # the script that ran is untouched
    assert "epochs" not in job["attempts"][0]["parameters"]  # the attempt keeps what it ran with
    assert job["parameters"]["epochs"] == 5                  # the job follows the file for the next attempt
    rows = collection_rows(manager.load("sweep/v1"), config=config)
    assert "epochs" not in rows[0]["params"]                 # export reports what actually ran


def test_export_includes_resubmit_extra_params(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=1)
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    with manager.transaction("sweep/v1") as tracked:
        tracked.jobs[0]["attempts"][0].update(job_id="5", state="OUT_OF_MEMORY")
        tracked.add_resubmission("lr0.1_s0", job_id="6", extra_params={"grad_accum": "4"}, regenerated=False)
    rows = collection_rows(manager.load("sweep/v1"), config=config)
    assert rows[0]["params"]["grad_accum"] == "4"


def test_braces_that_are_not_placeholders_pass_through():
    run = Run("a", {"lr": 0.1})
    shell = Collection(
        name="s",
        command="echo ${HOME} && awk '{print $1}' f && python t.py --cfg '{\"k\": 1}' --lr {lr} --id {run_id}",
        runs=[run],
    )
    assert shell.command_for(run) == (
        "echo ${HOME} && awk '{print $1}' f && python t.py --cfg '{\"k\": 1}' --lr 0.1 --id a"
    )
    listed = Collection(name="s", command=["python", "t.py", '{"a": 1}', "${SCRATCH}/{run_id}"], runs=[run])
    assert listed.command_for(run) == "python t.py '{\"a\": 1}' '${SCRATCH}/a' --lr 0.1"


def test_reserved_param_names_are_rejected():
    with pytest.raises(ValueError, match="reserved"):
        Collection(name="s", command=["x"], runs=[Run("a", {"results_dir": "x"})])


def test_run_id_stays_stable_across_resubmissions(tmp_path):
    from slurmkit.definitions import DefinitionGenerator

    config, _manager = _project(tmp_path)
    definition = load_definition(_write_definition(tmp_path, lrs=(0.1,), seeds=1), project_root=tmp_path)
    generator = DefinitionGenerator(definition, config=config)
    script = generator.render_script({"lr": 0.1, "seed": 0, "resume": "true"}, "lr0.1_s0.resubmit-1")
    assert "export SLURMKIT_RUN_ID=lr0.1_s0\n" in script
    assert "export SLURMKIT_JOB_NAME=lr0.1_s0.resubmit-1\n" in script
    assert "--resume true" in script


def test_plan_reports_render_errors_before_writing(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=1)
    path.write_text(path.read_text().replace(
        'results="results/{collection}/{run_id}"', 'results="results/{collection}/{typo}"'
    ))
    with pytest.raises((DefinitionError, ValueError), match="typo"):
        plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))


def test_runs_that_ran_with_old_params_are_reported_stale_and_resubmittable(tmp_path):
    from slurmkit.workflows.jobs import plan_resubmit_collection

    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=2)
    execute_definition_sync(
        config=config, manager=manager,
        plan=plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path)),
    )
    with manager.transaction("sweep/v1") as tracked:
        for job in tracked.jobs:
            job["attempts"][0].update(job_id="5", state="COMPLETED", completed_at="2026-01-01T00:00:00")
            job["attempts"][0]["raw_state"] = {"resolution": {"rule": "batch_completed_exit_zero"}}

    path.write_text(path.read_text().replace('{"lr": lr, "seed": s}', '{"lr": lr, "seed": s, "epochs": 5}'))
    definition = load_definition(path, project_root=tmp_path)
    execute_definition_sync(
        config=config, manager=manager, update=True,
        plan=plan_definition(config=config, manager=manager, definition=definition),
    )

    plan = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert plan.changed_runs == []
    assert [run.id for run in plan.stale_runs] == ["lr0.1_s0", "lr0.1_s1"]

    resubmit = plan_resubmit_collection(
        config=config, collection=manager.load("sweep/v1"), filter_name="stale", template=None,
        extra_params=None, extra_params_file=None, extra_params_function="get_extra_params",
        select_file=None, select_function="should_resubmit", submission_group=None, regenerate=None,
    )
    assert [item["job_name"] for item in resubmit.items] == ["lr0.1_s0", "lr0.1_s1"]
    assert resubmit.items[0]["effective_params"]["epochs"] == 5


def test_placeholder_edge_cases():
    run = Run("a", {"seed": 3, "lr": 0.1})
    definition = Collection(
        name="s",
        command="echo ${seed} {lr:.3f} {{lr}} {sed} {run_id!r} ${results_dir}",
        runs=[run],
    )
    assert definition.command_for(run) == "echo ${seed} 0.100 {lr} {sed} 'a' ${results_dir}"
    warnings = definition.command_warnings()
    assert len(warnings) == 1 and "{sed}" in warnings[0]


def test_plan_surfaces_command_warnings(tmp_path):
    config, manager = _project(tmp_path)
    path = _write_definition(tmp_path, lrs=(0.1,), seeds=1)
    path.write_text(path.read_text().replace('command=["python", "train.py"]', 'command=["python", "train.py", "--n", "{epocs}"]'))
    plan = plan_definition(config=config, manager=manager, definition=load_definition(path, project_root=tmp_path))
    assert any("{epocs}" in warning for warning in plan.warnings)
