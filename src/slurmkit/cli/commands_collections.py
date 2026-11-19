"""Collection namespace commands."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from slurmkit.collections import CollectionManager, refresh_collection

from .helpers import resolve_collection_name
from .prompts import (
    CommandPaletteEntry,
    CommandPaletteSection,
    canceled,
    choose_command,
    prompt_confirm,
)
from .rendering import (
    print_json,
    print_review,
    print_warnings,
    render_collection_analyze,
    render_collection_list,
    render_collection_show,
)
from .runtime import activity, can_prompt, get_state
from .validation import EXPORT_FORMATS, SHOW_STATES, choice
from slurmkit.workflows.collections import (
    analyze_collection,
    delete_collection,
    execute_cancel_collection,
    list_collection_summaries,
    plan_cancel_collection,
    refresh_collections,
    show_collection,
)


collections_app = typer.Typer(help="Manage tracked job collections.")


def _collections_sections() -> list[CommandPaletteSection]:
    return [
        CommandPaletteSection(
            title="Collections",
            commands=[
                CommandPaletteEntry("list", "list", "List tracked collections"),
                CommandPaletteEntry("show", "show", "Show detailed collection status"),
                CommandPaletteEntry("analyze", "analyze", "Analyze outcomes by parameter"),
                CommandPaletteEntry("refresh", "refresh", "Refresh collection states"),
                CommandPaletteEntry("export", "export", "Export params, states and metrics"),
                CommandPaletteEntry("cancel", "cancel", "Cancel active jobs in a collection"),
                CommandPaletteEntry("delete", "delete", "Delete a collection"),
            ],
        )
    ]


def _collections_home_impl(ctx: typer.Context) -> int:
    selected = choose_command(_collections_sections())
    if selected is None:
        canceled()
        return 0  # leaving a menu is not an error

    result = collections_app(
        args=[selected],
        prog_name="slurmkit collections",
        standalone_mode=False,
        obj=ctx.obj,
    )
    return int(result or 0)


def register(app: typer.Typer) -> None:
    app.add_typer(collections_app, name="collections")


@collections_app.callback(invoke_without_command=True)
def collections_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        state = get_state(ctx)
        if can_prompt(state):
            raise typer.Exit(_collections_home_impl(ctx))
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


@collections_app.command("list")
def list_command(
    ctx: typer.Context,
    json_mode: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List tracked collections with job counts (saved states; no SLURM query)."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    rows = list_collection_summaries(manager=manager, attempt_mode="latest")
    if json_mode:
        print_json(rows)
    else:
        render_collection_list(ui=state.ui, config=state.config, rows=rows)
    raise typer.Exit(0)


@collections_app.command("show")
def show_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
    state_filter: str = typer.Option(
        "all",
        "--state",
        callback=choice(SHOW_STATES),
        help="Only show jobs in this state: " + ", ".join(SHOW_STATES) + ".",
    ),
    json_mode: bool = typer.Option(False, "--json", help="Emit JSON output."),
    no_refresh: bool = typer.Option(False, "--no-refresh", help="Show saved states without querying SLURM."),
) -> None:
    """Show a collection's summary and per-job table (refreshes states from SLURM)."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    resolved = resolve_collection_name(
        state,
        manager,
        name,
        prompt_title="Select a collection to show",
        structured_output=json_mode,
    )
    with activity(state, f"Refreshing {resolved} from SLURM..."):
        rendered = show_collection(
            config=state.config,
            manager=manager,
            name=resolved,
            refresh=not no_refresh,
            state_filter=state_filter,
            json_mode=json_mode,
            attempt_mode="latest",
            include_jobs_table=True,
            include_jobs_in_payload=True,
            jobs_table_columns=state.config.get("ui.columns.collections_show"),
        )
    print_warnings(rendered.warnings)
    if json_mode:
        print_json(rendered.payload)
    else:
        render_collection_show(
            ui=state.ui,
            config=state.config,
            report=rendered.report,
            enable_pager=True,
        )
    raise typer.Exit(0)


@collections_app.command("analyze")
def analyze_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
    min_support: int = typer.Option(3, "--min-support", help="Minimum sample size for high-confidence highlights."),
    param: Optional[list[str]] = typer.Option(None, "--param", help="Limit analysis to one or more parameter names."),
    top_k: int = typer.Option(10, "--top-k", help="Number of risky/stable values to show."),
    json_mode: bool = typer.Option(False, "--json", help="Emit JSON output."),
    no_refresh: bool = typer.Option(False, "--no-refresh", help="Use saved states without querying SLURM."),
) -> None:
    """Break down success and failure rates by parameter value."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    resolved = resolve_collection_name(
        state,
        manager,
        name,
        prompt_title="Select a collection to analyze",
        structured_output=json_mode,
    )
    with activity(state, f"Refreshing {resolved} from SLURM..."):
        rendered = analyze_collection(
            manager=manager,
            name=resolved,
            refresh=not no_refresh,
            json_mode=json_mode,
            attempt_mode="latest",
            min_support=min_support,
            params=param,
            submission_group=None,
            top_k=top_k,
        )
    print_warnings(rendered.warnings)
    if json_mode:
        print_json(rendered.payload)
    else:
        render_collection_analyze(ui=state.ui, config=state.config, report=rendered.report)
    raise typer.Exit(0)


@collections_app.command("export")
def export_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or collection.py)."),
    fmt: str = typer.Option("csv", "--format", "-f", callback=choice(EXPORT_FORMATS), help="csv, tsv or json."),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Write to a file instead of stdout."),
    attempt_mode: str = typer.Option("latest", "--attempt-mode", callback=choice(("latest", "primary")), help="Which attempt of each job to export."),
    metrics: Optional[str] = typer.Option(
        None,
        "--metrics",
        help="Per-job metrics file template, e.g. 'results/{job_name}/metrics.json' "
        "(placeholders: job_name, job_id, collection, results_dir, any param).",
    ),
    refresh: bool = typer.Option(False, "--refresh", help="Refresh states from SLURM first."),
) -> None:
    """Export one row per job (params, state, runtime, metrics) as CSV, TSV or JSON."""
    from slurmkit.export import collection_rows, format_rows

    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    resolved = resolve_collection_name(
        state,
        manager,
        name,
        prompt_title="Select a collection to export",
        structured_output=output is None,
    )
    if refresh:
        with activity(state, f"Refreshing {resolved} from SLURM..."):
            with manager.transaction(resolved) as collection:
                result = refresh_collection(collection)
        if not result.ok:
            print_warnings([f"Could not refresh from SLURM: {result.error} Using saved states."])
    else:
        collection = manager.load(resolved)
    rows = collection_rows(collection, config=state.config, attempt_mode=attempt_mode, metrics_template=metrics)
    text = format_rows(rows, fmt)
    if output is None:
        typer.echo(text, nl=False)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
        with_metrics = sum(1 for row in rows if row["metrics"])
        typer.echo(f"Wrote {len(rows)} row(s) to {output} ({with_metrics} with metrics).", err=True)
    raise typer.Exit(0)


@collections_app.command("refresh")
def refresh_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
    refresh_all: bool = typer.Option(False, "--all", help="Refresh all collections."),
) -> None:
    """Update saved job states from SLURM."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    if not refresh_all:
        resolved = resolve_collection_name(
            state,
            manager,
            name,
            prompt_title="Select a collection to refresh",
        )
    else:
        resolved = None
    if resolved is not None and not manager.exists(resolved):
        manager.load(resolved)  # raises a not-found error with a suggestion
    with activity(state, "Refreshing from SLURM..."):
        result = refresh_collections(manager=manager, name=resolved, refresh_all=refresh_all)
    for error in result["errors"]:
        typer.echo(f"Error: could not refresh {error}", err=True)
    if result["collections_refreshed"] or not result["errors"]:
        typer.echo(
            f"Refreshed {result['collections_refreshed']} collection(s); "
            f"updated {result['jobs_updated']} job state(s)."
        )
    raise typer.Exit(1 if result["errors"] else 0)


@collections_app.command("cancel")
def cancel_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without cancelling jobs."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation prompt."),
) -> None:
    """Cancel every pending or running job in a collection (scancel)."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    resolved = resolve_collection_name(
        state,
        manager,
        name,
        prompt_title="Select a collection to cancel",
    )
    collection = manager.load(resolved)
    with activity(state, f"Refreshing {resolved} from SLURM..."):
        refreshed = refresh_collection(collection)
    if not refreshed.ok:
        print_warnings([f"Could not refresh from SLURM: {refreshed.error} Using saved states."])
    elif not dry_run:
        with manager.transaction(resolved) as stored:
            stored.merge_states_from(collection)
    plan = plan_cancel_collection(collection=collection)
    print_review(plan.review)
    if not plan.targets:
        typer.echo("No pending or running jobs to cancel.")
        raise typer.Exit(0)
    if dry_run:
        typer.echo(f"[dry-run] Would cancel {len(plan.targets)} job(s).")
        raise typer.Exit(0)
    if not yes:
        if not can_prompt(state):
            raise typer.BadParameter("Refusing to cancel jobs without confirmation; pass -y.", param_hint="-y")
        confirmed = prompt_confirm("Cancel active jobs in this collection?", default=False)
        if confirmed is None or not confirmed:
            raise typer.Exit(canceled())
    result = execute_cancel_collection(manager=manager, plan=plan, dry_run=dry_run)
    if result["errors"]:
        for error in result["errors"]:
            typer.echo(f"Error cancelling {error}", err=True)
    typer.echo(f"Cancelled {len(result['cancelled_ids'])}/{len(plan.targets)} job(s).")
    raise typer.Exit(1 if result["errors"] else 0)


@collections_app.command("delete")
def delete_command(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation prompt."),
) -> None:
    """Delete a collection's tracking file (job scripts and logs are kept)."""
    state = get_state(ctx)
    manager = CollectionManager(config=state.config)
    resolved = resolve_collection_name(
        state,
        manager,
        name,
        prompt_title="Select a collection to delete",
    )
    if not manager.exists(resolved):
        manager.load(resolved)  # raises a not-found error with a suggestion
    typer.echo(f"Delete collection '{resolved}' (job scripts and logs are kept).")
    if not yes:
        if not can_prompt(state):
            raise typer.BadParameter("Refusing to delete without confirmation; pass -y.", param_hint="-y")
        confirmed = prompt_confirm("Delete this collection?", default=False)
        if confirmed is None or not confirmed:
            raise typer.Exit(canceled())
    delete_collection(manager=manager, name=resolved)
    typer.echo(f"Deleted collection '{resolved}'.")
    raise typer.Exit(0)
