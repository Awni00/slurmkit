import textwrap

import pytest

from slurmkit import Collection, DefinitionError, Resources, Run, grid, load_collection, load_collections
from slurmkit.define import render_flags


def make(**kw):
    kw.setdefault("name", "c")
    kw.setdefault("command", ["python", "train.py"])
    kw.setdefault("runs", [Run("a", {"lr": 0.1})])
    return Collection(**kw)


# --------------------------------------------------------------------------- names


@pytest.mark.parametrize("name", ["a", "lr0.001-bs64", "x_y+z=1", "_hidden-ok", "A" * 120])
def test_valid_names(name):
    Run(name)


@pytest.mark.parametrize("name", ["", ".x", "-x", "a~b", "a/b", "a b", "@x", "A" * 121, "é"])
def test_invalid_names(name):
    with pytest.raises(DefinitionError):
        Run(name)


def test_duplicate_run_ids_rejected():
    with pytest.raises(DefinitionError, match="duplicate run id"):
        make(runs=[Run("a"), Run("a")])


def test_params_must_be_json():
    with pytest.raises(DefinitionError, match="JSON"):
        Run("a", {"x": object()})
    with pytest.raises(DefinitionError, match="JSON"):
        Run("a", {"x": float("nan")})


# --------------------------------------------------------------------------- flags


PARAMS = {"batch_size": 64, "use_amp": True, "fp16": False, "note": None, "layers": [2, 4], "lr": 0.001, "name": "a b"}


def test_flags_kebab():
    assert render_flags(PARAMS) == ["--batch-size", "64", "--use-amp", "--layers", "2", "4", "--lr", "0.001", "--name", "a b"]


def test_flags_as_is():
    assert render_flags(PARAMS, "as_is")[:3] == ["--batch_size", "64", "--use_amp"]


def test_flags_hydra():
    assert render_flags(PARAMS, "hydra") == [
        "batch_size=64", "use_amp=true", "fp16=false", "note=null", "layers=[2,4]", "lr=0.001", "name=a b",
    ]


def test_flags_reject_mappings():
    with pytest.raises(DefinitionError, match="mapping"):
        render_flags({"opt": {"a": 1}})


def test_unknown_flag_style():
    with pytest.raises(DefinitionError, match="flags style"):
        make(flags="snake")


# --------------------------------------------------------------------------- commands


def test_list_command_quotes_for_shell():
    c = make(runs=[Run("a", {"name": "a b", "x": 1})])
    assert c.command_line(c.runs[0]) == "python train.py --name 'a b' --x 1"


def test_format_string_command():
    c = make(command="python train.py --lr {lr} --out results/{collection}/{run}", runs=[Run("r1", {"lr": 0.1})])
    assert c.command_line(c.runs[0]) == "python train.py --lr 0.1 --out results/c/r1"


def test_format_string_missing_placeholder():
    c = make(command="python train.py --lr {learning_rate}")
    with pytest.raises(DefinitionError, match="learning_rate"):
        c.command_line(c.runs[0])


def test_format_string_reserved_param():
    c = make(command="python train.py {run}", runs=[Run("a", {"run": 3})])
    with pytest.raises(DefinitionError, match="clashes"):
        c.command_line(c.runs[0])


def test_callable_command():
    c = make(command=lambda run: ["torchrun", "train.py", f"--seed={run.params['lr']}"])
    assert c.command_line(c.runs[0]) == "torchrun train.py --seed=0.1"
    c = make(command=lambda run: "python a.py && python b.py")
    assert c.command_line(c.runs[0]) == "python a.py && python b.py"


# --------------------------------------------------------------------------- resources and specs


def test_resources_merge_and_args():
    base = Resources(partition="gpu", time="1:00:00", mem="8G", extra=["--qos=normal"])
    merged = base.merged(Resources(mem="64G", gpus="h100:1", extra=["--requeue"]))
    assert merged.sbatch_args() == ["--partition=gpu", "--time=1:00:00", "--mem=64G", "--gpus=h100:1", "--qos=normal", "--requeue"]
    with pytest.raises(DefinitionError):
        Resources(extra="--qos=normal")


def test_spec_hash_tracks_what_matters():
    c = make()
    h = c.spec_hash(c.runs[0])
    assert c.spec_hash(c.runs[0]) == h
    assert make(runs=[Run("a", {"lr": 0.2})]).spec_hash(Run("a", {"lr": 0.2})) != h
    assert make(resources=Resources(mem="1G")).spec_hash(Run("a", {"lr": 0.1})) != h
    assert make(setup=["module load x"]).spec_hash(Run("a", {"lr": 0.1})) != h
    assert make(command=["python", "other.py"]).spec_hash(Run("a", {"lr": 0.1})) != h
    assert make(done="final.json").spec_hash(Run("a", {"lr": 0.1})) != h
    assert make(max_parallel=2).spec_hash(Run("a", {"lr": 0.1})) == h


def test_results_dir():
    c = make(results="results/{collection}/{run}/a{attempt}")
    assert c.results_dir(c.runs[0], 2) == "results/c/a/a2"
    assert c.results_dir(c.runs[0]) == "results/c/a/a{attempt}"
    with pytest.raises(DefinitionError, match="placeholder"):
        make(results="results/{oops}").results_dir(Run("a"))


def test_grid():
    assert list(grid([1, 2], "ab")) == [(1, "a"), (1, "b"), (2, "a"), (2, "b")]
    assert list(grid(lr=[1, 2], seed=range(1))) == [{"lr": 1, "seed": 0}, {"lr": 2, "seed": 0}]
    with pytest.raises(TypeError):
        list(grid([1], lr=[2]))


# --------------------------------------------------------------------------- loading


def test_load_collection_file(tmp_path):
    (tmp_path / ".slurmkit").mkdir()
    (tmp_path / "helpers.py").write_text("SEEDS = [0, 1]\n")
    exp = tmp_path / "experiments" / "sweep"
    exp.mkdir(parents=True)
    (exp / "local_helper.py").write_text("LRS = [0.1]\n")
    f = exp / "collection.py"
    f.write_text(textwrap.dedent("""
        from slurmkit import Collection, Run, grid
        from helpers import SEEDS
        from local_helper import LRS
        COLLECTION = Collection(name="sweep", command=["python", "t.py"],
            runs=[Run(f"lr{lr}-s{s}", {"lr": lr, "seed": s}) for lr, s in grid(LRS, SEEDS)])
    """))
    c = load_collection(f)
    assert c.name == "sweep" and [r.id for r in c.runs] == ["lr0.1-s0", "lr0.1-s1"]
    assert c.source == str(f.resolve())


def test_load_several_collections(tmp_path):
    f = tmp_path / "c.py"
    f.write_text(textwrap.dedent("""
        from slurmkit import Collection, Run
        COLLECTIONS = [Collection(name=n, command=["x"], runs=[Run("a")]) for n in ("one", "two")]
    """))
    assert [c.name for c in load_collections(f)] == ["one", "two"]
    assert load_collection(f, "two").name == "two"
    with pytest.raises(DefinitionError, match="pick one"):
        load_collection(f)


def test_load_errors(tmp_path):
    f = tmp_path / "c.py"
    f.write_text("X = 1\n")
    with pytest.raises(DefinitionError, match="defines no collection"):
        load_collection(f)
    f.write_text("raise RuntimeError('boom')\n")
    with pytest.raises(DefinitionError, match="boom"):
        load_collection(f)
    with pytest.raises(DefinitionError, match="No collection file"):
        load_collection(tmp_path / "missing.py")


def test_load_a_single_module_level_collection(tmp_path):
    f = tmp_path / "c.py"
    body = "from slurmkit import Collection, Run\n" \
           "sweep = Collection(name='s', command=['true'], runs=[Run('a', {})])\n"
    f.write_text(body + "alias = sweep\n_private = Collection(name='p', command=['true'], runs=[Run('a', {})])\n")
    assert load_collection(f).name == "s"  # one object (two names); underscore names ignored
    f.write_text(body + "other = Collection(name='o', command=['true'], runs=[Run('a', {})])\n")
    with pytest.raises(DefinitionError, match=r"several Collection variables \(sweep, other\); list .* COLLECTIONS"):
        load_collection(f)


def test_resources_scaled_and_replaced():
    r = Resources(partition="day", mem="4G", time="01:00:00", extra=["--requeue"])
    assert r.scaled(mem=1.5).mem == "6G" and r.scaled(mem=1.5).time == "01:00:00"
    assert r.scaled(mem=1.5).scaled(mem=1.5).mem == "9G"  # compounds from what it is given
    assert r.scaled(time=2.5).time == "02:30:00" and r.scaled(mem=0.3).mem == "1229M"
    assert r.replace(partition="xl", constraint="xeon").partition == "xl"
    assert Resources.from_dict(r.to_dict()) == r
    with pytest.raises(DefinitionError, match="not set"):
        Resources().scaled(mem=2)
    with pytest.raises(DefinitionError, match="positive"):
        r.scaled(time=0)
    with pytest.raises(DefinitionError, match="Unknown resource field"):
        r.replace(memory="8G")


def test_signal_before_end_needs_done_and_done_needs_results():
    with pytest.raises(DefinitionError, match="signal_before_end needs done"):
        make(signal_before_end="5m")
    with pytest.raises(DefinitionError, match="needs results"):
        make(done="final.json", results=None)
    assert make(signal_before_end="5m", done="final.json").signal_before_end == "5m"


def test_job_files_may_live_in_a_subfolder(tmp_path, monkeypatch):
    import json
    import slurmkit

    monkeypatch.setenv("SLURMKIT_RUN", "a")
    monkeypatch.setenv("SLURMKIT_RESULTS_DIR", str(tmp_path))
    monkeypatch.setenv("SLURMKIT_DONE_FILE", "out/final.json")
    path = slurmkit.job(watch_signals=False).done(acc=1)
    assert path == tmp_path / "out" / "final.json" and json.loads(path.read_text())["acc"] == 1


def test_a_stop_requested_before_the_command_started(monkeypatch, tmp_path):
    import slurmkit

    monkeypatch.setenv("SLURMKIT_RUN", "a")
    monkeypatch.setenv("SLURMKIT_RESULTS_DIR", str(tmp_path))
    assert slurmkit.job(watch_signals=False).stop_requested is None
    monkeypatch.setenv("SLURMKIT_STOP_REQUESTED", "USR1")
    assert slurmkit.job(watch_signals=False).stop_requested == "SIGUSR1"


def test_metrics_of_an_earlier_attempt_are_not_shown(tmp_path):
    import json
    from slurmkit.fold import RunState
    from slurmkit.project import Project
    from slurmkit.results import read_metrics

    (tmp_path / ".slurmkit").mkdir()
    project = Project.at(tmp_path)
    c = Collection(name="c", command=["true"], runs=[Run("a")], metrics="metrics.json")
    folder = tmp_path / "res"
    folder.mkdir()
    (folder / "metrics.json").write_text(json.dumps({"acc": 0.9, "_slurmkit": {"attempt": 1}}))
    st = lambda n: RunState("a", attempt=n, intent={"results": str(folder)})  # noqa: E731
    assert read_metrics(project, c, st(1)) == {"acc": 0.9}
    assert read_metrics(project, c, st(2)) == {}  # attempt 2 timed out before writing its own
    (folder / "metrics.json").write_text(json.dumps({"acc": 0.5}))  # not written by slurmkit.job()
    assert read_metrics(project, c, st(2)) == {"acc": 0.5}
