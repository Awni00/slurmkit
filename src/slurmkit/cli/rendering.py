"""Shared CLI rendering helpers."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from contextlib import redirect_stdout
from typing import Any, Sequence

import click
import typer

from slurmkit.cli.ui import (
    CollectionAnalyzeReport,
    CollectionShowReport,
    UIResolutionError,
    build_collection_analyze_report_from_data,
    build_collection_list_report,
    build_collection_show_report_from_data,
    create_ui_backend,
    render_collection_list_report,
    render_collection_analyze_report,
    render_collection_show_report,
    resolve_ui_context,
)
from slurmkit.cli.ui.context import UI_MODE_RICH
from slurmkit.cli.runtime import supports_interaction
from slurmkit.workflows.shared import ReviewPlan


def print_review(review: ReviewPlan) -> None:
    typer.echo("")
    typer.echo(review.title)
    typer.echo("-" * 80)
    for line in review.lines:
        typer.echo(line)
    if review.items:
        typer.echo("")
        for item in review.items:
            typer.echo(f"  - {item}")
    typer.echo("-" * 80)


def print_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


def print_warnings(warnings: Sequence[str]) -> None:
    """Print warnings to stderr so they never mix into --json output."""
    for warning in warnings:
        typer.secho(f"Warning: {warning}", err=True, fg="yellow")


def _resolve_collection_show_pager_mode(*, config: Any, report: Any, enable_pager: bool) -> str:
    if not enable_pager:
        return "none"
    jobs_table = getattr(report, "jobs_table", None)
    if jobs_table is None:
        return "none"
    if not supports_interaction():
        return "none"

    pager_mode = str(config.get("ui.collections_show.pager", "less")).strip().lower()
    if pager_mode not in {"less", "none"}:
        pager_mode = "less"
    if pager_mode != "less":
        return "none"
    return pager_mode


def _render_collection_show_to_text(*, ui_context: Any, report: Any) -> str:
    if getattr(ui_context, "effective_mode", "") == UI_MODE_RICH:
        from rich.console import Console

        from slurmkit.cli.ui.rich_backend import RichBackend

        width = max(shutil.get_terminal_size((120, 24)).columns, 80)
        console = Console(record=True, force_terminal=True, width=width)
        backend = RichBackend(console=console)
        render_collection_show_report(report, backend)
        return console.export_text(styles=True)

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        backend = create_ui_backend(ui_context)
        render_collection_show_report(report, backend)
    return buffer.getvalue()


def _project_root(config: Any) -> Any:
    return getattr(config, "project_root", None)


def _as_show_report(report: Any, config: Any) -> CollectionShowReport:
    """Accept a built view model or the workflow's CollectionShowData."""
    if isinstance(report, CollectionShowReport):
        return report
    return build_collection_show_report_from_data(report, project_root=_project_root(config))


def render_collection_show(*, ui: Any = None, config: Any, report: Any, enable_pager: bool = False, args: Any = None) -> None:
    try:
        ui_context = resolve_ui_context(ui if args is None else args, config)
    except UIResolutionError as exc:
        raise RuntimeError(str(exc)) from exc

    report = _as_show_report(report, config)
    pager_mode = _resolve_collection_show_pager_mode(
        config=config,
        report=report,
        enable_pager=enable_pager,
    )
    if pager_mode == "less":
        click.echo_via_pager(
            _render_collection_show_to_text(ui_context=ui_context, report=report),
            color=True,
        )
        return

    backend = create_ui_backend(ui_context)
    render_collection_show_report(report, backend)


def _empty_collections_hint(config: Any) -> list[str]:
    root = _project_root(config)
    if root is not None and not (Path(root) / ".slurmkit").is_dir():
        return [f"No slurmkit project found in {root}. Run `slurmkit init` to set one up."]
    return ["Create one with `slurmkit generate <spec.yaml> --into <name>`."]


def render_collection_list(*, ui: Any = None, config: Any, rows: Sequence[dict[str, Any]], args: Any = None) -> None:
    try:
        ui_context = resolve_ui_context(ui if args is None else args, config)
        backend = create_ui_backend(ui_context)
    except UIResolutionError as exc:
        raise RuntimeError(str(exc)) from exc
    hint = [] if rows else _empty_collections_hint(config)
    report = build_collection_list_report(rows=rows, hint=hint)
    render_collection_list_report(report, backend)


def render_collection_analyze(*, ui: Any = None, config: Any, report: Any, args: Any = None) -> None:
    try:
        ui_context = resolve_ui_context(ui if args is None else args, config)
        backend = create_ui_backend(ui_context)
    except UIResolutionError as exc:
        raise RuntimeError(str(exc)) from exc
    if not isinstance(report, CollectionAnalyzeReport):
        report = build_collection_analyze_report_from_data(report)
    render_collection_analyze_report(report, backend)
