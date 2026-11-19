"""Tests for slurmkit.slurm module."""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from slurmkit.slurm import (
    SlurmUnavailableError,
    classify_state,
    find_job_output,
    get_active_queue_timing,
    get_canonical_sacct_states,
    parse_slurm_duration_to_seconds,
    resolve_job_output_path,
    run_command,
    _expand_slurm_filename_tokens,
)


class TestParseSlurmDurationToSeconds:
    """Tests for parse_slurm_duration_to_seconds function."""

    def test_supported_formats(self):
        assert parse_slurm_duration_to_seconds("05:30") == 330
        assert parse_slurm_duration_to_seconds("01:02:03") == 3723
        assert parse_slurm_duration_to_seconds("2-00:00:00") == 172800

    def test_unknown_or_invalid_returns_none(self):
        assert parse_slurm_duration_to_seconds("") is None
        assert parse_slurm_duration_to_seconds("N/A") is None
        assert parse_slurm_duration_to_seconds("UNKNOWN") is None
        assert parse_slurm_duration_to_seconds("UNLIMITED") is None
        assert parse_slurm_duration_to_seconds("invalid") is None


class TestFindJobOutput:
    """Tests for find_job_output function."""

    def test_find_output_file(self):
        """Test finding an output file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            jobs_dir = Path(tmpdir) / "jobs"
            jobs_dir.mkdir()

            # Create test output file
            output_file = jobs_dir / "train.12345678.out"
            output_file.write_text("test output")

            from slurmkit.slurm import find_job_output
            from unittest.mock import MagicMock

            mock_config = MagicMock()
            mock_config.get_output_patterns.return_value = ["{job_name}.{job_id}.out"]

            results = find_job_output("12345678", jobs_dir, mock_config)
            assert len(results) == 1
            assert results[0].name == "train.12345678.out"

    def test_find_no_match(self):
        """Test finding with no matching files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            jobs_dir = Path(tmpdir) / "jobs"
            jobs_dir.mkdir()

            from slurmkit.slurm import find_job_output
            from unittest.mock import MagicMock

            mock_config = MagicMock()
            mock_config.get_output_patterns.return_value = ["{job_name}.{job_id}.out"]

            results = find_job_output("99999999", jobs_dir, mock_config)
            assert len(results) == 0


class TestResolveJobOutputPath:
    def test_resolves_sbatch_output_directive_with_job_id(self, tmp_path):
        logs_dir = tmp_path / "logs"
        script = tmp_path / "job_scripts" / "train.job"
        script.parent.mkdir()
        script.write_text(
            f"#!/bin/bash\n#SBATCH --output={logs_dir}/train.%j.out\n",
            encoding="utf-8",
        )

        output_path = resolve_job_output_path(script, "12345", job_name="train")

        assert output_path == logs_dir / "train.12345.out"

    def test_resolves_array_output_directive_tokens(self, tmp_path):
        script = tmp_path / "array.job"
        script.write_text("#!/bin/bash\n#SBATCH -o logs/%x.%A_%a.out\n", encoding="utf-8")

        config = SimpleNamespace(project_root=tmp_path, get_output_patterns=lambda: [], get_path=lambda _k: None)
        output_path = resolve_job_output_path(script, "12345_7", job_name="sweep", config=config)

        # Relative --output paths resolve against the project root (the submit cwd).
        assert output_path == tmp_path / "logs" / "sweep.12345_7.out"

    def test_falls_back_to_existing_output_file(self, tmp_path):
        jobs_dir = tmp_path / ".jobs"
        output_file = jobs_dir / "exp1" / "logs" / "train.9001.out"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("done\n", encoding="utf-8")
        script = jobs_dir / "exp1" / "job_scripts" / "train.job"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/bash\n", encoding="utf-8")

        output_path = resolve_job_output_path(script, "9001", jobs_dir=jobs_dir)

        assert output_path == output_file


def test_get_active_queue_timing_parses_running_job(monkeypatch):
    from slurmkit import slurm

    fake_output = "1527605|RUNNING|2026-04-16T06:37:43|1-00:00:00|11:09:03\n"
    monkeypatch.setattr(
        slurm,
        "run_command",
        lambda _cmd: SimpleNamespace(stdout=fake_output),
    )

    timing = get_active_queue_timing(job_ids=["1527605"])
    assert timing["1527605"]["state_raw"] == "RUNNING"
    assert timing["1527605"]["estimated_start_at"] == "2026-04-16T06:37:43"
    assert timing["1527605"]["time_limit_seconds"] == 86400
    assert timing["1527605"]["time_left_seconds"] == 40143


def test_get_active_queue_timing_parses_pending_job(monkeypatch):
    from slurmkit import slurm

    fake_output = "1600000|PENDING|2026-04-17T12:00:00|1-00:00:00|1-00:00:00\n"
    monkeypatch.setattr(
        slurm,
        "run_command",
        lambda _cmd: SimpleNamespace(stdout=fake_output),
    )

    timing = get_active_queue_timing(job_ids=["1600000"])
    assert timing["1600000"]["state_raw"] == "PENDING"
    assert timing["1600000"]["estimated_start_at"] == "2026-04-17T12:00:00"
    assert timing["1600000"]["time_limit_seconds"] == 86400
    assert timing["1600000"]["time_left_seconds"] == 86400


def test_get_active_queue_timing_pending_without_backfill_returns_nones(monkeypatch):
    from slurmkit import slurm

    fake_output = "1600001|PENDING|N/A|UNLIMITED|UNLIMITED\n"
    monkeypatch.setattr(
        slurm,
        "run_command",
        lambda _cmd: SimpleNamespace(stdout=fake_output),
    )

    timing = get_active_queue_timing(job_ids=["1600001"])
    assert timing["1600001"]["state_raw"] == "PENDING"
    assert timing["1600001"]["estimated_start_at"] is None
    assert timing["1600001"]["time_limit_seconds"] is None
    assert timing["1600001"]["time_left_seconds"] is None


def test_get_active_queue_timing_parses_mixed_batch(monkeypatch):
    from slurmkit import slurm

    fake_output = (
        "1527606|RUNNING|2026-04-16T09:00:00|12:00:00|05:30:00\n"
        "1600000|PENDING|2026-04-17T12:00:00|1-00:00:00|1-00:00:00\n"
    )
    monkeypatch.setattr(
        slurm,
        "run_command",
        lambda _cmd: SimpleNamespace(stdout=fake_output),
    )

    timing = get_active_queue_timing(job_ids=["1527606", "1600000"])
    assert set(timing) == {"1527606", "1600000"}
    assert timing["1527606"]["state_raw"] == "RUNNING"
    assert timing["1600000"]["state_raw"] == "PENDING"


def test_get_active_queue_timing_uses_pending_and_running_states_filter(monkeypatch):
    from slurmkit import slurm

    captured_cmd = None

    def fake_run_command(cmd):
        nonlocal captured_cmd
        captured_cmd = cmd
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(slurm, "run_command", fake_run_command)

    get_active_queue_timing(job_ids=["1527605"])

    assert captured_cmd is not None
    assert "--states=PENDING,RUNNING" in captured_cmd
    assert "--start" not in captured_cmd


def _mock_sacct_rows(monkeypatch, output: str) -> None:
    from slurmkit import slurm

    monkeypatch.setattr(
        slurm,
        "run_command",
        lambda _cmd: SimpleNamespace(stdout=output),
    )


def test_canonical_state_prefers_batch_completed_zero_exit(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "123|PREEMPTED|0:0|0:0|Preempted by scheduler|2026-04-05T10:00:00|2026-04-05T10:12:00\n"
            "123.batch|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:11:00\n"
            "123.extern|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:11:30\n"
        ),
    )

    result = get_canonical_sacct_states(["123"])
    assert result["123"]["state"] == "COMPLETED"
    assert result["123"]["end"] == "2026-04-05T10:11:00"
    assert result["123"]["raw_state"]["resolution"]["rule"] == "batch_completed_exit_zero"


def test_canonical_state_completed_nonzero_exit_is_failed(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "200|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "200.batch|COMPLETED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
        ),
    )

    result = get_canonical_sacct_states(["200"])
    assert result["200"]["state"] == "FAILED"
    assert result["200"]["raw_state"]["resolution"]["rule"] == "batch_completed_nonzero_exit"


def test_canonical_state_live_rows_take_precedence(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "300|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "300.batch|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "300.extern|RUNNING|0:0|0:0||2026-04-05T10:00:00|Unknown\n"
        ),
    )

    result = get_canonical_sacct_states(["300"])
    assert result["300"]["state"] == "RUNNING"
    assert result["300"]["raw_state"]["resolution"]["rule"] == "live_state_present"


def test_canonical_state_queue_rows_take_precedence_when_no_live(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "400|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "400.batch|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "400.extern|PENDING|0:0|0:0|Priority|Unknown|Unknown\n"
        ),
    )

    result = get_canonical_sacct_states(["400"])
    assert result["400"]["state"] == "PENDING"
    assert result["400"]["raw_state"]["resolution"]["rule"] == "queue_state_present"


def test_canonical_state_cancelled_preemption_and_timeout_reason(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "500|PREEMPTED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:05:00\n"
            "500.batch|CANCELLED|0:0|0:0|QOS preempted|2026-04-05T10:00:00|2026-04-05T10:05:00\n"
            "501|CANCELLED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:06:00\n"
            "501.batch|CANCELLED|0:0|0:0|TIME LIMIT reached|2026-04-05T10:00:00|2026-04-05T10:06:00\n"
        ),
    )

    result = get_canonical_sacct_states(["500", "501"])
    assert result["500"]["state"] == "PREEMPTED"
    assert result["500"]["raw_state"]["resolution"]["rule"] == "batch_cancelled_parent_preempted"
    assert result["501"]["state"] == "TIMEOUT"
    assert result["501"]["raw_state"]["resolution"]["rule"] == "batch_cancelled_timeout"


def test_canonical_state_parent_fallback_without_batch(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        "600|COMPLETED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:07:00\n",
    )

    result = get_canonical_sacct_states(["600"])
    assert result["600"]["state"] == "FAILED"
    assert result["600"]["raw_state"]["resolution"]["rule"] == "parent_completed_nonzero_exit"


def test_canonical_state_normalizes_state_tokens(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "700|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "700.batch|COMPLETED+|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "701|FAILED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
            "701.batch|CANCELLED by 1234|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:01:00\n"
        ),
    )

    result = get_canonical_sacct_states(["700", "701"])
    assert result["700"]["raw_state"]["rows"]["batch"]["state_base"] == "COMPLETED"
    assert result["700"]["state"] == "COMPLETED"
    assert result["701"]["raw_state"]["rows"]["batch"]["state_base"] == "CANCELLED"
    assert result["701"]["state"] == "CANCELLED"


def test_canonical_state_prefers_latest_duplicate_batch_row(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "800|PREEMPTED|0:0|0:0|preempted|2026-04-05T10:00:00|2026-04-05T10:03:00\n"
            "800.batch|COMPLETED|1:0|1:0||2026-04-05T10:00:00|2026-04-05T10:02:00\n"
            "800.batch|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:04:00\n"
        ),
    )

    result = get_canonical_sacct_states(["800"])
    assert result["800"]["state"] == "COMPLETED"
    assert result["800"]["end"] == "2026-04-05T10:04:00"


def test_canonical_state_uses_derived_exit_code_when_exit_code_missing(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        (
            "900|FAILED|Unknown|Unknown||2026-04-05T10:00:00|2026-04-05T10:03:00\n"
            "900.batch|COMPLETED|Unknown|1:0||2026-04-05T10:00:00|2026-04-05T10:03:00\n"
        ),
    )

    result = get_canonical_sacct_states(["900"])
    assert result["900"]["state"] == "FAILED"
    assert result["900"]["raw_state"]["resolution"]["rule"] == "batch_completed_nonzero_exit"


def test_canonical_state_resolves_when_parent_row_missing(monkeypatch):
    _mock_sacct_rows(
        monkeypatch,
        "910.batch|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:02:00\n",
    )

    result = get_canonical_sacct_states(["910"])
    assert result["910"]["state"] == "COMPLETED"
    assert result["910"]["raw_state"]["rows"]["parent"] is None


def test_timeout_parent_wins_over_cancelled_batch(monkeypatch):
    """Real sacct output for a job killed at its time limit."""
    _mock_sacct_rows(
        monkeypatch,
        (
            "950|TIMEOUT|0:0|0:0|TimeLimit|2026-04-05T10:00:00|2026-04-05T14:00:01\n"
            "950.batch|CANCELLED|0:15|0:0||2026-04-05T10:00:00|2026-04-05T14:00:02\n"
            "950.extern|COMPLETED|0:0|0:0||2026-04-05T10:00:00|2026-04-05T14:00:01\n"
            "951|NODE_FAIL|0:0|0:0||2026-04-05T10:00:00|2026-04-05T10:30:00\n"
            "951.batch|CANCELLED|0:15|0:0||2026-04-05T10:00:00|2026-04-05T10:30:00\n"
            "952|OUT_OF_MEMORY|0:125|0:0||2026-04-05T10:00:00|2026-04-05T10:30:00\n"
            "952.batch|CANCELLED|0:9|0:0||2026-04-05T10:00:00|2026-04-05T10:30:00\n"
        ),
    )

    result = get_canonical_sacct_states(["950", "951", "952"])
    assert result["950"]["state"] == "TIMEOUT"
    assert result["950"]["raw_state"]["resolution"]["rule"] == "batch_cancelled_parent_timeout"
    assert result["951"]["state"] == "NODE_FAIL"
    assert result["952"]["state"] == "OUT_OF_MEMORY"
    assert "all_rows" not in result["950"]["raw_state"]


def test_classify_state_maps_raw_tokens():
    assert classify_state("COMPLETED") == "completed"
    assert classify_state("CANCELLED by 1234") == "failed"
    assert classify_state("TIMEOUT") == "failed"
    assert classify_state("DEADLINE") == "failed"
    assert classify_state("COMPLETING") == "running"
    assert classify_state("REQUEUED") == "pending"
    assert classify_state(None) == "unknown"
    assert classify_state("") == "unknown"
    assert classify_state("SOMETHING_NEW") == "unknown"


def test_run_command_missing_binary_raises():
    with pytest.raises(SlurmUnavailableError):
        run_command(["slurmkit-definitely-not-a-binary"])


def test_find_job_output_matches_whole_job_id_only(tmp_path):
    jobs_dir = tmp_path / "jobs"
    (jobs_dir / "logs").mkdir(parents=True)
    (jobs_dir / "logs" / "train.41234.out").write_text("other job")
    (jobs_dir / "logs" / "train.1234.out").write_text("this job")
    (jobs_dir / "logs" / "eval.12345.out").write_text("other job")
    config = SimpleNamespace(
        get_output_patterns=lambda: ["{job_name}.{job_id}.out", "slurm-{job_id}.out"],
        get_path=lambda _key: jobs_dir,
    )

    matches = find_job_output("1234", jobs_dir, config)

    assert [path.name for path in matches] == ["train.1234.out"]


def test_expand_tokens_supports_padding_and_unknown_tokens():
    assert _expand_slurm_filename_tokens("x.%8j.out", job_id="1234", job_name="x") == "x.00001234.out"
    assert _expand_slurm_filename_tokens("%x_%A_%a.out", job_id="77_3", job_name="sweep") == "sweep_77_3.out"
    assert _expand_slurm_filename_tokens("%N.%j.out", job_id="5", job_name="x") is None
    assert _expand_slurm_filename_tokens("100%%.%j", job_id="5", job_name="x") == "100%.5"


def test_submit_creates_missing_log_directories(monkeypatch, tmp_path):
    from slurmkit import slurm

    script = tmp_path / "job.job"
    script.write_text(
        "#!/bin/bash\n#SBATCH --output=logs/run/%x.%j.out\n#SBATCH -e /abs_placeholder/%j.err\n",
        encoding="utf-8",
    )
    script.write_text(script.read_text().replace("/abs_placeholder", str(tmp_path / "errs")), encoding="utf-8")
    monkeypatch.setattr(slurm, "run_command", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="Submitted batch job 42", stderr=""))

    ok, job_id, _ = slurm.submit_job(script, cwd=tmp_path)

    assert ok and job_id == "42"
    assert (tmp_path / "logs" / "run").is_dir()
    assert (tmp_path / "errs").is_dir()


def test_log_dirs_respect_chdir_and_job_name_token(monkeypatch, tmp_path):
    from slurmkit import slurm

    workdir = tmp_path / "work"
    script = tmp_path / "job.job"
    script.write_text(
        f"#!/bin/bash\n#SBATCH --job-name=train\n#SBATCH --chdir={workdir}\n"
        "#SBATCH --output=logs/%x/%j.out\n#SBATCH --error=per_job/%j/err.txt\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(slurm, "run_command", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="Submitted batch job 7", stderr=""))
    slurm.submit_job(script, cwd=tmp_path)
    assert (workdir / "logs" / "train").is_dir()
    assert not (workdir / "per_job").exists()  # depends on the job id: cannot be created ahead
