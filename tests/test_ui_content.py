"""Content checks for human-readable collection views (show, status, list, analyze)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from slurmkit.cli.rendering import render_collection_analyze, render_collection_show
from slurmkit.cli.ui.models import TableSection
from slurmkit.cli.ui.plain import PlainBackend
from slurmkit.cli.ui.reports import (
    build_collection_analyze_report,
    build_collection_list_report,
    build_collection_show_report,
    render_collection_list_report,
    render_collection_show_report,
)
from slurmkit.cli.ui.rich_backend import RichBackend
from slurmkit.cli.ui.styles import allocate_bar, status_category
from slurmkit.collections import Collection, CollectionManager
from slurmkit.config import get_config
from slurmkit.workflows.collections import (
    CollectionAnalyzeData,
    CollectionShowData,
    analyze_collection,
    list_collection_summaries,
    show_collection,
)


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class _Collection:
    name = "demo"
    description = ""
    created_at = None
    updated_at = None
    cluster = ""


def _job(name, job_id, state, **extra):
    row = {
        "job_name": name,
        "effective_job_id": job_id,
        "primary_job_id": job_id,
        "effective_state_raw": state,
        "effective_state": status_category(state) if job_id else "unknown",
        "effective_attempt_label": "primary",
        "effective_attempt_index": 0,
        "resubmissions_count": 0,
    }
    row.update(extra)
    return row


def _summary(jobs):
    summary = {"total": len(jobs), "completed": 0, "failed": 0, "running": 0, "pending": 0, "unknown": 0, "not_submitted": 0}
    for job in jobs:
        key = "not_submitted" if not job.get("effective_job_id") else job["effective_state"]
        summary[key] += 1
    return summary


def _show(jobs, **kwargs):
    return build_collection_show_report(
        collection=kwargs.pop("collection", _Collection()),
        jobs=jobs,
        summary=_summary(jobs),
        attempt_mode="latest",
        submission_group=None,
        **kwargs,
    )


def _plain(render, report, *, color=False, capsys):
    render(report, PlainBackend(enable_color=color))
    return capsys.readouterr().out


# --- 1. timezones -----------------------------------------------------------


def test_runtime_of_naive_local_start_is_not_shifted_by_utc_offset():
    started = (datetime.now() - timedelta(seconds=4)).replace(microsecond=0).isoformat()
    report = _show([_job("j", "1", "RUNNING", effective_started_at=started)], jobs_table_columns=["job_name", "runtime"])
    runtime = report.jobs_table.rows[0][1]
    assert re.fullmatch(r"[4-6]s", runtime), runtime


def test_updated_is_relative_and_naive_timestamps_are_local():
    collection = _Collection()
    collection.updated_at = (datetime.now() - timedelta(minutes=2)).replace(microsecond=0).isoformat()
    report = _show([_job("j", "1", "COMPLETED")], collection=collection)
    assert dict(report.metadata)["Updated"] == "2m ago"


def test_collection_summaries_sort_active_first_then_recent():
    rows = list_collection_summaries(
        manager=SimpleNamespace(
            list_collections_with_summary=lambda attempt_mode="latest": [
                {"name": "done_new", "updated_at": "2026-03-24T10:00:00", "completed": 3},
                {"name": "active_old", "updated_at": "2026-03-01T10:00:00", "unknown": 1},
                {"name": "done_old", "updated_at": "2026-03-20T10:00:00", "completed": 3},
            ]
        )
    )
    assert [row["name"] for row in rows] == ["active_old", "done_new", "done_old"]


# --- 2. jobs table ----------------------------------------------------------


def test_jobs_table_hides_empty_columns_and_shows_relative_paths(tmp_path):
    out = tmp_path / ".jobs" / "exp" / "logs" / "a.1.out"
    report = _show(
        [_job("a", "1", "COMPLETED", effective_output_path=str(out)), _job("b", None, None)],
        project_root=tmp_path,
    )
    table = report.jobs_table
    assert table.headers == ["Job Name", "Job ID", "State", "Output"]
    assert table.rows[0][3] == ".jobs/exp/logs/a.1.out"
    assert table.rows[1][1:3] == ["-", "not submitted"]


def test_jobs_table_keeps_resubmission_columns_when_used():
    jobs = [
        _job("a", "2", "FAILED", resubmissions_count=1, effective_attempt_index=1,
             effective_attempt_label="resubmission #1", effective_submission_group="g1"),
        _job("b", "3", "COMPLETED"),
    ]
    headers = _show(jobs).jobs_table.headers
    assert "Resubs" in headers and "Group" in headers
    assert "Attempt" not in headers  # same information as Resubs in latest-attempt mode


@pytest.mark.parametrize("state", ["TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "CANCELLED by 123", "PREEMPTED", "FAILED"])
def test_every_failure_state_is_styled_red(state):
    assert PlainBackend(enable_color=True).style_status(state).startswith("\033[31m")
    assert RichBackend().style_status(state).style == "red"


def test_not_submitted_and_na_are_dim():
    for value in ("not submitted", "N/A", "-"):
        assert status_category(value) in {"not_submitted", "unknown"}
    assert RichBackend().style_status("not submitted").style == "dim"
    assert RichBackend().style_status("N/A").style == "dim"


def test_rich_job_names_never_wrap_and_markup_is_escaped():
    long_name = "demo_algo_a_large_optimized_seed1_with_extra_suffix"
    table = TableSection(
        title="Jobs",
        headers=["Job Name", "Job ID", "State", "Params", "Output"],
        rows=[[long_name, "100036", "TIMEOUT", "[0.1, 0.2]", ".jobs/x/logs/" + "y" * 60 + ".out"]],
        status_columns=(2,),
        path_columns=(4,),
        wrap_columns=(4,),
        optional_columns=(4,),
    )
    console = Console(width=100, record=True, color_system=None)
    RichBackend(console=console).table(table)
    text = console.export_text()
    assert long_name in text  # on one line, not folded
    assert "[0.1, 0.2]" in text
    assert "Hidden to fit: Output" in text


def test_plain_table_never_reformats_values(capsys):
    PlainBackend().table(TableSection(title="", headers=["Value", "N"], rows=[["1e-3", "2"], ["0.10", "10"]]))
    output = capsys.readouterr().out
    assert "1e-3" in output and "0.10" in output


# --- 3. summary block -------------------------------------------------------


def test_summary_line_hides_zero_categories_and_redundant_breakdowns(capsys):
    jobs = [_job(f"c{i}", str(i), "COMPLETED") for i in range(4)]
    jobs += [_job(f"f{i}", str(10 + i), "FAILED") for i in range(4)]
    jobs += [_job(f"t{i}", str(20 + i), "TIMEOUT", resubmissions_count=1, effective_attempt_index=1) for i in range(2)]
    report = _show(jobs, include_jobs_table=False)
    output = _plain(render_collection_show_report, report, capsys=capsys)
    summary_line = output.strip().splitlines()[-1]
    assert summary_line == (
        "[########xxxxxxxxxxxx]  10 jobs   4 completed   6 failed (FAILED 4, TIMEOUT 2)"
        "   +2 resubmissions"
    )
    assert "pending" not in output and "running" not in output
    assert "ETA" not in output  # nothing active, no estimate


def test_status_view_is_short(capsys, tmp_path):
    collection = _Collection()
    collection.description = "A long description"
    collection.updated_at = datetime.now().isoformat()
    report = _show(
        [_job("a", "1", "COMPLETED")],
        collection=collection,
        include_jobs_table=False,
        metadata_links=[("Spec", str(tmp_path / "spec.yaml"))],
        project_root=tmp_path,
    )
    lines = _plain(render_collection_show_report, report, capsys=capsys).strip().splitlines()
    assert len(lines) <= 6, lines


def test_eta_shows_clock_time_and_relative():
    now = datetime(2026, 11, 18, 18, 21).astimezone()
    report = _show(
        [_job("a", "1", "RUNNING")],
        runtime_now=now,
        estimated_completion_at=(now + timedelta(minutes=3)).isoformat(),
        estimable_active_jobs=1,
        active_jobs=1,
    )
    eta = dict(report.metadata)["ETA"]
    assert re.fullmatch(r"18:24 \S+ \(in 3m\)", eta), eta


def test_rich_summary_draws_coloured_bar():
    console = Console(width=120, record=True, force_terminal=True, color_system="standard")
    report = _show([_job("a", "1", "COMPLETED"), _job("b", "2", "FAILED")], include_jobs_table=False)
    RichBackend(console=console).summary(report.summary)
    ansi = console.export_text(styles=True)
    assert "\x1b[32m" in ansi and "\x1b[31m" in ansi  # green + red segments
    assert "2 jobs" in ANSI_RE.sub("", ansi)


def test_bar_allocation_keeps_small_categories_visible():
    cells = dict(allocate_bar([("completed", 98), ("failed", 1), ("running", 1)], 20))
    assert sum(cells.values()) == 20
    assert cells["failed"] == 1 and cells["running"] == 1


# --- 4. collections list ----------------------------------------------------


def test_list_counts_add_up_with_unknown_column_and_single_header(capsys):
    report = build_collection_list_report(
        rows=[
            {"name": "sweep", "total": 10, "completed": 4, "failed": 2, "unknown": 4,
             "updated_at": (datetime.now() - timedelta(minutes=5)).isoformat()},
        ]
    )
    output = _plain(render_collection_list_report, report, capsys=capsys)
    lines = output.splitlines()
    assert lines[0] == "Collections (1)"
    assert output.count("Collections") == 1
    header = lines[2].split()
    assert "Unknown" in header and "Progress" in header
    row = lines[4]
    assert "5m ago" in row
    assert "[####xx????]" in row and "40%" in row
    numbers = [int(token) for token in row.split() if token.isdigit()]
    assert numbers[0] == 10 and sum(numbers[1:]) == 10


# --- 5. analyze -------------------------------------------------------------


def _analysis(params):
    return {
        "summary": {"total_jobs": 0, "counts": {}, "rates": {}},
        "parameters": [{"param": name, "values": []} for name in params],
        "top_risky_values": [],
        "top_stable_values": [],
        "metadata": {"attempt_mode": "latest", "skipped_params": []},
    }


def test_analyze_skips_unique_params_sorts_numbers_and_uses_show_vocabulary():
    jobs = []
    for trial in range(12):
        lr = [1, 2, 10][trial % 3]
        state = "not_submitted" if trial == 11 else ("failed" if lr == 10 else "completed")
        jobs.append({"state": state, "parameters": {"trial": trial, "lr": lr, "const": "x"}})
    report = build_collection_analyze_report(
        collection_name="demo",
        analysis=_analysis(["const", "lr", "trial"]),
        attempt_mode="latest",
        min_support=3,
        top_k=5,
        selected_params=None,
        jobs=jobs,
    )
    assert [table.title for table in report.parameter_tables] == ["Parameter: lr"]
    table = report.parameter_tables[0]
    assert [row[0] for row in table.rows] == ["1", "2", "10"]
    assert table.headers == ["Value", "N", "Completed", "Failed", "Not Submitted", "Fail %", "Complete %"]
    assert "Skipped (unique per job): trial" in report.info_messages
    assert "Skipped (same for every job): const" in report.info_messages
    assert [(item.state, item.count) for item in report.overall.counts] == [
        ("completed", 8), ("failed", 3), ("not_submitted", 1)
    ]


# --- 7. layering + end-to-end -----------------------------------------------


def test_workflows_do_not_import_cli():
    import slurmkit.workflows.collections as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import) slurmkit\.cli", source, flags=re.MULTILINE)


def test_show_and_analyze_end_to_end(tmp_path, monkeypatch, capsys):
    config = get_config(project_root=tmp_path, reload=True)
    manager = CollectionManager(config=config)
    collection = Collection("e2e")
    collection.add_job("job_a", parameters={"seed": 1}, job_id="100", state="COMPLETED",
                       output_path=str(tmp_path / ".jobs" / "logs" / "job_a.100.out"))
    collection.add_job("job_b", parameters={"seed": 2}, job_id="101", state="OUT_OF_MEMORY")
    collection.add_job("job_c", parameters={"seed": 3})
    manager.save(collection)
    monkeypatch.setattr("slurmkit.workflows.collections.get_active_queue_timing", lambda job_ids=None: {})

    rendered = show_collection(
        config=config, manager=manager, name="e2e", refresh=False, json_mode=False, attempt_mode="latest",
    )
    assert isinstance(rendered.report, CollectionShowData)
    render_collection_show(ui="plain", config=config, report=rendered.report)
    output = capsys.readouterr().out
    assert "3 jobs   1 completed   1 failed (OUT_OF_MEMORY 1)   1 not submitted" in output
    assert ".jobs/logs/job_a.100.out" in output
    assert str(tmp_path) not in output

    analyzed = analyze_collection(
        manager=manager, name="e2e", refresh=False, json_mode=True, attempt_mode="latest",
        min_support=1, params=None, submission_group=None, top_k=3,
    )
    assert isinstance(analyzed.report, CollectionAnalyzeData)
    assert set(analyzed.payload["summary"]["counts"]) == {"completed", "failed", "running", "pending", "unknown"}
    render_collection_analyze(ui="plain", config=config, report=analyzed.report)
    output = capsys.readouterr().out
    assert "Skipped (unique per job): seed" in output
