"""SlurmBackend against stand-in sbatch/squeue/sacct/scancel scripts (output formats from Misha)."""

import os
import stat
import textwrap

import pytest

from slurmkit.backend.base import BackendError, SubmitLimitError, SubmitRejected
from slurmkit.backend.slurm import SlurmBackend, classify_sbatch_error, expand_array_id, parse_sacct, parse_squeue

SACCT = textwrap.dedent(
    """\
    3900043_1|FAILED|3:0|2026-11-19T18:47:17|2026-11-19T18:47:20|0
    3900050|TIMEOUT|0:0|2026-11-19T18:47:17|2026-11-19T18:48:22|0
    3900050.batch|CANCELLED|0:15|2026-11-19T18:47:17|2026-11-19T18:48:22|
    3900052|CANCELLED by 21558|0:0|2026-11-19T18:47:17|2026-11-19T18:48:08|0
    3900053|OUT_OF_MEMORY|0:125|2026-11-19T18:47:17|2026-11-19T18:47:17|0
    3900049|COMPLETED|0:0|2026-11-19T18:50:27|2026-11-19T18:51:57|1
    """
)


def test_parse_sacct_job_rows_only():
    recs = parse_sacct(SACCT)
    assert set(recs) == {"3900043_1", "3900050", "3900052", "3900053", "3900049"}
    assert (recs["3900043_1"].state, recs["3900043_1"].exit_code, recs["3900043_1"].final) == ("FAILED", 3, True)
    assert recs["3900050"].state == "TIMEOUT"  # the job row, not the CANCELLED batch step
    assert (recs["3900052"].state, recs["3900052"].raw) == ("CANCELLED", "CANCELLED by 21558")
    assert (recs["3900053"].state, recs["3900053"].exit_code) == ("OUT_OF_MEMORY", None)
    assert recs["3900049"].restart == 1


def test_parse_squeue():
    recs = parse_squeue("123_0|RUNNING|2026-11-19T18:47:17|None\n123_1|PENDING|N/A|Priority\n")
    assert recs["123_0"].phase == "running" and recs["123_1"].phase == "pending" and recs["123_1"].start is None
    assert all(r.live and not r.final for r in recs.values())


@pytest.fixture
def fake_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def tool(name, body):
        p = bin_dir / name
        p.write_text("#!/bin/bash\n" + textwrap.dedent(body))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return tool


def test_submit_parses_id_and_classifies_errors(fake_path, tmp_path):
    fake_path("sbatch", 'echo "$@" > "$(dirname "$0")/args"; echo "4242;misha"\n')
    b = SlurmBackend(user="me")
    assert b.submit("job.sh", job_name="c.tok.g0", array="0-9%5") == "4242"
    args = (tmp_path / "bin" / "args").read_text().split()
    assert args == ["--parsable", "--job-name=c.tok.g0", "--array=0-9%5", "job.sh"]
    fake_path("sbatch", 'echo "sbatch: error: Reached jobs per hour limit" >&2; exit 1\n')
    with pytest.raises(SubmitLimitError):
        b.submit("job.sh", job_name="x", array="0-0")
    fake_path("sbatch", 'echo "sbatch: error: invalid partition specified: gpuu" >&2; exit 1\n')
    with pytest.raises(SubmitRejected) as exc:
        b.submit("job.sh", job_name="x", array="0-0")
    assert not isinstance(exc.value, SubmitLimitError)


def test_query_merges_queue_and_accounting(fake_path):
    fake_path("squeue", 'echo "10_0|RUNNING|2026-11-19T10:00:00|None"; echo "99_0|PENDING|N/A|Priority"\n')
    fake_path("sacct", 'echo "10_1|COMPLETED|0:0|2026-11-19T10:00:00|2026-11-19T10:05:00|0"\n')
    recs = SlurmBackend(user="me").query(["10_0", "10_1", "10_2"], history=["10_1", "10_2"])
    assert set(recs) == {"10_0", "10_1"}
    assert recs["10_0"].live and recs["10_1"].final


def test_find_unions_queue_and_accounting(fake_path):
    fake_path("squeue", 'echo 77\n')
    fake_path("sacct", 'echo "55_0"; echo "55_1"; echo "66"\n')
    assert SlurmBackend(user="me").find("c.tok.g0", 0) == ["55", "66", "77"]


def test_errors_become_backend_errors(fake_path):
    fake_path("squeue", 'echo "slurm_load_jobs error: Socket timed out" >&2; exit 1\n')
    with pytest.raises(BackendError, match="Socket timed out"):
        SlurmBackend(user="me").query(["1_0"])


@pytest.mark.parametrize("row, ids", [
    ("123_[1-3%2]", ["123_1", "123_2", "123_3"]),
    ("123_[4,6-7]", ["123_4", "123_6", "123_7"]),
    ("123_[0-6:3]", ["123_0", "123_3", "123_6"]),
    ("123_5", ["123_5"]),
    ("123", ["123"]),
])
def test_expand_array_id(row, ids):
    assert expand_array_id(row) == ids


def test_never_started_tasks_of_a_cancelled_array_get_records(fake_path, tmp_path):
    # sacct prints the never-started tasks of an array as one row; the query asks for the array too.
    fake_path("squeue", "true\n")
    fake_path("sacct", 'echo "$@" > "$(dirname "$0")/args"\n'
                       'echo "123_0|COMPLETED|0:0|2026-11-20T10:00:00|2026-11-20T10:01:00|0"\n'
                       'echo "123_[1-9%2]|CANCELLED by 1000|0:0|None|2026-11-20T10:02:00|0"\n')
    ids = [f"123_{i}" for i in range(10)]
    recs = SlurmBackend(user="me").query(ids, history=ids)
    assert sorted(recs) == sorted(ids)
    assert recs["123_4"].state == "CANCELLED" and recs["123_4"].final and recs["123_4"].start is None
    asked = (tmp_path / "bin" / "args").read_text().split()
    assert asked[asked.index("-j") + 1].split(",")[:2] == ["123", "123_0"]


@pytest.mark.parametrize("message, kind", [
    ("sbatch: error: Batch job submission failed: Socket timed out on send/recv operation", BackendError),
    ("sbatch: error: Batch job submission failed: Zero Bytes were transmitted or received", BackendError),
    ("sbatch: error: Batch job submission failed: Unable to contact slurm controller (connect failure)", BackendError),
    ("sbatch: error: Reached jobs per hour limit", SubmitLimitError),
    ("sbatch: error: QOSMaxSubmitJobPerUserLimit", SubmitLimitError),
    ("sbatch: error: Batch job submission failed: Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)", SubmitRejected),
    ("sbatch: error: Batch job submission failed: Invalid account or account/partition combination specified", SubmitRejected),
])
def test_sbatch_errors_are_classified(message, kind):
    err = classify_sbatch_error(message, 1)
    assert type(err) is kind
    if kind is BackendError:
        assert "may exist" in str(err)
    if "policy" in message:
        assert "queued jobs" in str(err)
