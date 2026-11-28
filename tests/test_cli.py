"""The command line, end to end against the local backend (real wrapper scripts and jobs)."""

import json
import sys
import textwrap

import pytest

from slurmkit import cli, facts
from slurmkit.backend.local import LocalBackend
from slurmkit.finalizer import finalizer_name, run_finalizer
from slurmkit.project import Project
from slurmkit.store import Store
from slurmkit.tracker import refresh
from slurmkit.workspace import resolve

TRAIN = textwrap.dedent(
    """
    import sys, time
    import slurmkit
    job = slurmkit.job()
    args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    mode, sleep = args.get("--mode", "ok"), float(args.get("--sleep", "0"))
    print("train", job.run, "attempt", job.attempt, flush=True)
    t = time.time()
    while time.time() - t < sleep and not job.stop_requested:
        time.sleep(0.02)
    if mode == "fail":
        print("boom", flush=True)
        sys.exit(3)
    job.log_metrics(acc=0.5 + 0.1 * job.attempt, loss=1.25)
    job.done(acc=0.9)
    """
)

DEFINITION = textwrap.dedent(
    """
    import sys
    from slurmkit import Collection, Run, Resources

    COLLECTION = Collection(
        name="demo",
        command=[sys.executable, "train.py"],
        runs=[Run("a", {"mode": "ok"}), Run("b", {"mode": "fail"}), Run("c", {"mode": "ok", "sleep": SLEEP})],
        done="final.json",
        metrics="metrics.json",
        resources=Resources(mem="1G"),
    )
    """
)


@pytest.fixture
def backend(monkeypatch):
    be = LocalBackend(kill_wait=5)
    monkeypatch.setattr(cli, "make_backend", lambda: be)
    yield be
    be.close()


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "--account", "lab"]) == 0
    (tmp_path / "train.py").write_text(TRAIN)
    (tmp_path / "exp").mkdir()
    (tmp_path / "exp" / "collection.py").write_text(DEFINITION.replace("SLEEP", "0"))
    return tmp_path


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def jrun(capsys, *argv):
    code, out, err = run(capsys, *argv, "--json")
    return code, json.loads(out), err


def test_init_writes_config_and_gitignore(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "--account", "lab", "--partition", "day"]) == 0
    config = (tmp_path / ".slurmkit" / "config.toml").read_text()
    assert 'account = "lab"' in config and 'partition = "day"' in config
    assert "state/" in (tmp_path / ".slurmkit" / ".gitignore").read_text()
    assert Project.at(tmp_path).defaults.partition == "day"
    code, _, err = run(capsys, "init")
    assert code == 1 and "already exists" in err and len(err.strip().splitlines()) == 1
    assert cli.main(["init", "--force"]) == 0


def test_new_writes_a_definition_that_plans(proj, backend, capsys):
    assert cli.main(["new", "exp2"]) == 0
    capsys.readouterr()
    code, data, _ = jrun(capsys, "submit", "exp2/collection.py", "--dry-run")
    assert code == 0 and data[0]["collection"] == "exp2" and len(data[0]["submit"]) == 4
    # Jobs start in the project root, so the command names the script relative to it.
    assert '["python", "exp2/train.py"]' in (proj / "exp2" / "collection.py").read_text()


def test_submit_status_show_results_logs_resubmit(proj, backend, capsys):
    code, data, _ = jrun(capsys, "submit", "exp/collection.py", "--dry-run")
    assert [s["run"] for s in data[0]["submit"]] == ["a", "b", "c"]
    assert data[0]["groups"][0]["sbatch_args"] == ["--account=lab", "--mem=1G"]
    assert not (proj / ".slurmkit" / "state" / "demo").exists()  # a dry run writes nothing

    code, out, _ = run(capsys, "submit", "exp/collection.py")
    assert code == 0 and "submitted array" in out and "submitted 3 run(s)" in out
    backend.wait()

    # By name now: the submission recorded where the definition lives.
    code, data, _ = jrun(capsys, "status", "demo")
    assert data["counts"] == {"ok": 2, "error": 1} and data["failed"] == {"error": ["b"]}
    assert data["source"] == "exp/collection.py"
    code, out, _ = run(capsys, "status")
    assert "demo" in out and "2 ok" in out and "1 error" in out

    code, out, _ = run(capsys, "show", "demo")
    lines = out.splitlines()
    assert lines[0].split()[:6] == ["run", "status", "att", "job", "time", "exit"] and "acc" in lines[0]
    assert any(l.startswith("b ") and "error" in l and l.rstrip().endswith("3") for l in lines)
    code, rows, _ = jrun(capsys, "show", "demo", "--status", "failed")
    assert [r["run"] for r in rows] == ["b"] and rows[0]["exit_code"] == 3

    code, out, _ = run(capsys, "results", "demo")
    header, *body = out.strip().splitlines()
    assert "param.mode" in header and "metric.acc" in header and len(body) == 3
    cols = header.split(",")  # params first, even one only run c has, then metrics
    assert cols.index("param.sleep") < cols.index("metric.acc")
    assert cli.main(["results", "demo", "-o", "out/runs.json"]) == 0
    saved = json.loads((proj / "out" / "runs.json").read_text())
    assert saved[0]["metric.acc"] == pytest.approx(0.6) and "metric.acc" not in saved[1]  # b failed: no metrics

    code, out, _ = run(capsys, "logs", "demo", "b")
    assert "boom" in out and "=== slurmkit exit=3" in out
    code, out, _ = run(capsys, "logs", "demo", "b", "--path")
    assert out.strip().endswith("demo/b/a1.log")

    # Nothing new to submit.
    code, out, _ = run(capsys, "submit", "exp/collection.py")
    assert "nothing to submit" in out and "error; use resubmit" in out
    code, out, _ = run(capsys, "resubmit", "demo", "--status", "failed", "--resume", "--dry-run")
    assert code == 0 and "would resubmit 1" in out and "1 marked resuming" in out and "b" in out.splitlines()[-1]
    # The selectors combine: a and b named, but only b failed.
    code, data, _ = jrun(capsys, "resubmit", "demo", "--runs", "a,b", "--status", "failed", "--dry-run")
    assert [s["run"] for s in data["submit"]] == ["b"]

    code, data, _ = jrun(capsys, "resubmit", "demo", "--status", "error", "--set", "mem=2G", "time=00:10:00")
    assert [(s["run"], s["attempt"], s["resume"]) for s in data["submit"]] == [("b", 2, False)]
    assert data["groups"][0]["sbatch_args"] == ["--account=lab", "--time=00:10:00", "--mem=2G"]
    backend.wait()
    code, data, _ = jrun(capsys, "status", "demo")
    assert data["counts"] == {"ok": 2, "error": 1}  # b fails again (attempt 2)


def test_usage_and_target_errors(proj, backend, capsys):
    code, _, err = run(capsys, "status", "nope")
    assert code == 1 and "No collection 'nope'" in err
    code, _, err = run(capsys, "resubmit", "exp/collection.py")
    assert code == 1 and "Say what to resubmit" in err
    code, _, err = run(capsys, "resubmit", "exp/collection.py", "--status", "failed", "--set", "colour=red")
    assert code == 1 and "unknown key 'colour'" in err
    code, _, err = run(capsys, "resubmit", "exp/collection.py", "--status", "failed", "--set", "mem=x2")
    assert code == 1 and "absolute" in err and "scaled" in err
    code, _, err = run(capsys, "resubmit", "exp/collection.py", "--status", "faild")
    assert code == 1 and "Unknown status(es) faild" in err
    code, _, err = run(capsys, "show", "exp/collection.py", "--runs", "zz")
    assert code == 1 and "no run(s) zz" in err
    with pytest.raises(SystemExit) as exc:
        cli.main(["show"])
    assert exc.value.code == 2


def test_cancel_needs_yes_without_a_terminal(proj, backend, capsys):
    (proj / "exp" / "collection.py").write_text(DEFINITION.replace("SLEEP", "30"))
    assert cli.main(["submit", "exp/collection.py", "--runs", "c"]) == 0
    capsys.readouterr()
    arr = next(iter(backend.arrays))
    backend.wait_for(f"{arr}_0", "RUNNING")
    code, _, err = run(capsys, "cancel", "demo")
    assert code == 1 and "--yes" in err
    code, data, _ = jrun(capsys, "cancel", "demo", "--yes")
    assert data["cancelled"] == [f"{arr}_0"]
    backend.wait()
    code, data, _ = jrun(capsys, "status", "demo")
    assert data["counts"] == {"new": 2, "cancelled": 1}


def test_run_runs_one_run_here_and_records_nothing(proj, capfd):
    assert cli.main(["run", "exp/collection.py", "a"]) == 0
    assert "train a attempt 1" in capfd.readouterr().out
    assert cli.main(["run", "exp/collection.py", "b"]) == 3
    assert not (proj / ".slurmkit" / "state" / "demo").exists()


def write_routes(proj, out, extra=""):
    config = proj / ".slurmkit" / "config.toml"
    config.write_text(config.read_text() + extra + f'\n[[notify.routes]]\ntype = "command"\ncommand = "cat >> {out}"\n')


def test_the_finalizer_sends_one_summary_per_submission(proj, backend, capsys):
    out = proj / "messages.txt"
    write_routes(proj, out)
    code, data, _ = jrun(capsys, "submit", "exp/collection.py")
    token = data[0]["token"]
    assert data[0]["finalizer"] is not None
    backend.wait(60)
    # The finalizer job ran its command; here it has no scheduler to ask, so it sends nothing.
    final_out = list((proj / ".slurmkit" / "logs" / "demo" / "_sbatch").glob("final-*.out"))
    assert final_out and "SLURM commands not found here; summary not sent" in final_out[0].read_text()
    assert not out.exists()
    # What the finalizer does where it can see the scheduler:
    project = Project.at(proj)
    c = resolve(project, "demo")[0]
    assert run_finalizer(project, c, token, backend).startswith("summary of 3 run(s): {'command1': 'sent'}")
    assert run_finalizer(project, c, token, backend) == "summary already sent"
    text = out.read_text()
    assert "slurmkit: demo submission ended, 2 ok, 1 error" in text and "--status error" in text
    code, data, _ = jrun(capsys, "status", "demo")
    assert data["notification_errors"] == 0 and len(data["notifications"]) == 1


def test_the_finalizer_waits_for_final_states(proj, fake, capsys):
    out = _message_route(proj)
    code, data, _ = jrun(capsys, "submit", "exp/collection.py")
    token = data[0]["token"]
    runs = [j for j in fake.pending_tasks() if not j.startswith(str(data[0]["finalizer"]))]
    for j in runs:
        fake.start(j)
    fake.fail_queries = True  # the scheduler does not answer at first
    calls = []

    def later(seconds):  # time passes: the scheduler answers and the jobs end
        calls.append(seconds)
        fake.fail_queries = False
        for j in runs:
            fake.finish(j)

    project = Project.at(proj)
    c = resolve(project, "demo")[0]
    report = run_finalizer(project, c, token, fake, sleep=later)
    assert calls == [30.0] and report.startswith("summary of 3 run(s)")
    assert "demo submission ended, 3 no_result" in out.read_text()  # the fake jobs write no done file


def test_the_finalizer_gives_up_waiting(proj, fake, capsys):
    out = _message_route(proj)
    code, data, _ = jrun(capsys, "submit", "exp/collection.py")
    fake.fail_queries = True
    project = Project.at(proj)
    c = resolve(project, "demo")[0]
    now = [0.0]
    report = run_finalizer(project, c, data[0]["token"], fake, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert report.startswith("summary of 3 run(s)") and now[0] >= 600
    assert "SLURM did not answer" in out.read_text()


def test_notify_routes_and_test(proj, capsys):
    out = proj / "messages.txt"
    write_routes(proj, out)
    code, data, _ = jrun(capsys, "notify", "routes")
    assert data["routes"][0]["type"] == "command"
    code, out_text, _ = run(capsys, "notify", "test")
    assert code == 0 and "sent" in out_text and "test notification" in out.read_text()


def test_doctor_runs_without_slurm(proj, capsys):
    code, data, _ = jrun(capsys, "doctor")
    by_name = {c["name"]: c for c in data}
    assert by_name["project"]["level"] == "ok" and by_name["claims (hard links)"]["level"] == "ok"
    assert by_name["state folder"]["level"] == "ok"
    if by_name["slurm commands"]["level"] == "fail":
        assert code == 1



def test_doctor_test_job_runs_and_is_recorded(proj):
    from slurmkit import doctor

    be = LocalBackend()
    try:
        checks = doctor._job_check(Project.load(), timeout=60, backend=be, poll=0.2)
    finally:
        be.close()
    levels = {(c.name, c.level) for c in checks}
    assert ("test job", "ok") in levels and ("job log", "ok") in levels, checks

def test_definition_file_shadowing_a_stdlib_module_is_flagged(proj, backend, capsys):
    (proj / "exp" / "json.py").write_text((proj / "exp" / "collection.py").read_text())
    code, _, err = run(capsys, "submit", "exp/json.py", "--dry-run")
    assert code == 0 and "shadows Python's json module" in err


def test_load_gives_a_frame(proj, backend):
    pd = pytest.importorskip("pandas")
    assert cli.main(["submit", "exp/collection.py"]) == 0
    backend.wait()
    import slurmkit

    df = slurmkit.load("demo", backend=backend).frame()
    assert list(df.index) == ["a", "b", "c"] and df.loc["a", "metric.acc"] == pytest.approx(0.6) and df.loc["b", "status"] == "error"


@pytest.fixture
def fake(monkeypatch):
    from slurmkit.backend.fake import FakeScheduler
    be = FakeScheduler()
    monkeypatch.setattr(cli, "make_backend", lambda: be)
    return be


def _message_route(proj, extra=""):
    out = proj / "messages.txt"
    cfg = proj / ".slurmkit" / "config.toml"
    cfg.write_text(cfg.read_text() + extra + f'\n[[notify.routes]]\ntype = "command"\ncommand = "cat >> {out}"\n')
    return out


def test_path_name_in_a_folder_with_a_colon(tmp_path, monkeypatch, capsys):
    root = tmp_path / "run:2026"
    root.mkdir()
    monkeypatch.chdir(root)
    assert cli.main(["init"]) == 0
    (root / "c.py").write_text(DEFINITION.replace("SLEEP", "0"))
    assert cli.main(["submit", str(root / "c.py"), "--dry-run"]) == 0
    assert cli.main(["submit", f"{root / 'c.py'}:demo", "--dry-run"]) == 0  # what every finalizer passes


def test_each_definition_imports_its_own_helpers(proj, fake, capsys):
    for name, n in (("one", 1), ("two", 3)):
        d = proj / name
        d.mkdir()
        (d / "common.py").write_text(f"N = {n}\n")
        (d / "c.py").write_text(textwrap.dedent(f"""
            from slurmkit import Collection, Run
            from common import N
            COLLECTION = Collection(name="{name}", command="true", runs=[Run(f"r{{i}}") for i in range(N)])
        """))
        assert cli.main(["submit", f"{name}/c.py"]) == 0
    capsys.readouterr()
    cli.main(["status", "--json"])
    data = {d["collection"]: d for d in json.loads(capsys.readouterr().out)}
    assert data["one"]["runs"] == 1 and data["two"]["runs"] == 3


def test_runs_removed_from_the_definition_are_still_cancelled(proj, fake, capsys):
    assert cli.main(["submit", "exp/collection.py"]) == 0
    for j in fake.pending_tasks():
        fake.start(j)
    fake.finish(fake.running_tasks()[0])  # run a ends; b and c keep running
    # Remove b and c from the definition while they run.
    (proj / "exp" / "collection.py").write_text(DEFINITION.replace("SLEEP", "0").replace(
        ', Run("b", {"mode": "fail"}), Run("c", {"mode": "ok", "sleep": 0})', ""))
    capsys.readouterr()
    code, data, _ = jrun(capsys, "cancel", "demo", "--yes")
    assert code == 0 and len(data["cancelled"]) == 2 and not fake.running_tasks()


def test_cancel_refuses_when_slurm_does_not_answer(proj, fake, capsys):
    assert cli.main(["submit", "exp/collection.py"]) == 0
    fake.fail_queries = True
    code, _, err = run(capsys, "cancel", "demo", "--yes")
    assert code == 1 and "nothing was cancelled" in err


def test_dry_runs_record_nothing_and_doctor_runs_are_not_listed(proj, fake, capsys):
    assert cli.main(["submit", "exp/collection.py"]) == 0
    for j in fake.pending_tasks():
        fake.start(j)
        fake.finish(j, "FAILED", 1)
    state = proj / ".slurmkit" / "state" / "demo"
    before = sorted(p.name for p in state.iterdir())
    assert cli.main(["submit", "exp/collection.py", "--dry-run"]) == 0
    assert cli.main(["resubmit", "demo", "--status", "failed", "--dry-run"]) == 0
    assert sorted(p.name for p in state.iterdir()) == before  # no obs facts, no recovery
    (proj / ".slurmkit" / "state" / "_doctor").mkdir()
    capsys.readouterr()
    code, data, _ = jrun(capsys, "status")
    assert [d["collection"] for d in data] == ["demo"]


def test_a_second_file_cannot_take_a_collection_name(proj, fake, capsys):
    assert cli.main(["submit", "exp/collection.py"]) == 0
    (proj / "exp2").mkdir()
    (proj / "exp2" / "collection.py").write_text((proj / "exp" / "collection.py").read_text())
    capsys.readouterr()
    code, _, err = run(capsys, "submit", "exp2/collection.py", "--dry-run")
    assert code == 1 and "already defined in" in err and "exp/collection.py" in err
    # A move is fine: once the old file is gone, the new one takes over.
    (proj / "exp" / "collection.py").unlink()
    assert cli.main(["submit", "exp2/collection.py", "--dry-run"]) == 0


def test_cancel_finds_a_group_bound_while_it_looked(proj, fake, capsys, monkeypatch):
    from slurmkit import protocol
    from slurmkit.protocol import bind_submitted, claim_attempt, publish_manifest

    project = Project.at(proj)
    store = Store(project.collection_state("demo"))
    for i, r in enumerate("abc"):
        assert claim_attempt(store, r, 1, "tokrace1", 0, {"spec_hash": "x"}, now=1e12)
    assert publish_manifest(store, "tokrace1", 0, ["a~a1", "b~a1", "c~a1"], collection="demo", now=1e12)
    array = fake.submit("s.sh", job_name="demo.tokrace1.g0", array="0-2")

    def bound_first(store, token, group, reason):  # sbatch returned and bound just before the void
        bind_submitted(store, token, group, array)
        return False

    monkeypatch.setattr(protocol, "void_group", bound_first)
    code, data, _ = jrun(capsys, "cancel", "exp/collection.py", "--yes")
    assert sorted(data["cancelled"]) == [f"{array}_{i}" for i in range(3)] and data["not_cancelled"] == []


def test_load_with_no_runs_gives_an_empty_frame(proj, fake):
    pd = pytest.importorskip("pandas")
    (proj / "exp" / "empty.py").write_text("from slurmkit import Collection\nCOLLECTION = Collection(name='empty', command=['true'], runs=[])\n")
    import slurmkit

    df = slurmkit.load("exp/empty.py", backend=fake).frame()
    assert len(df) == 0 and "status" in df.columns


def test_a_log_folder_with_a_space_is_refused(proj, fake, capsys):
    cfg = proj / ".slurmkit" / "config.toml"
    cfg.write_text(cfg.read_text().replace("[paths]\n", f'[paths]\nlog_dir = "{proj}/my logs"\n'))
    code, _, err = run(capsys, "submit", "exp/collection.py")
    assert code == 1 and "contains a space" in err


def test_results_dir_of_a_run_never_submitted(proj, fake):
    (proj / "exp" / "fresh.py").write_text(
        "from slurmkit import Collection, Run\n"
        "COLLECTION = Collection(name='fresh', command=['true'], results='out/{run}/{attempt}', runs=[Run('a')])\n")
    import slurmkit

    r = slurmkit.load("exp/fresh.py", backend=fake).run("a")
    # A script can skip runs whose results already exist: the folder of the next attempt.
    assert r.status == "new" and r.results_dir == proj / "out" / "a" / "1"
