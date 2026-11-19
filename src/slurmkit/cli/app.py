"""Typer-based CLI application for slurmkit."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from slurmkit import __version__

from .commands_collections import register as register_collections
from .commands_config import register as register_config
from .commands_jobs import register as register_jobs
from .commands_maintenance import register as register_maintenance
from .commands_notify import register as register_notify
from .prompts import CommandPaletteEntry, CommandPaletteSection, canceled, choose_command
from .runtime import build_state, can_prompt
from .validation import UI_MODES, choice


app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    help="Generate, submit and track SLURM experiments as collections of jobs.",
)

register_config(app)
register_jobs(app)
register_collections(app)
register_notify(app)
register_maintenance(app)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit(0)


def _command_sections() -> list[CommandPaletteSection]:
    return [
        CommandPaletteSection(
            title="Setup",
            commands=[
                CommandPaletteEntry("init", "init", "Initialize project config"),
                CommandPaletteEntry("install_skill", "install-skill", "Install the slurmkit skill"),
                CommandPaletteEntry("config_show", "config show", "Show resolved config"),
                CommandPaletteEntry("config_wizard", "config wizard", "Edit config in a guided wizard"),
                CommandPaletteEntry("config_edit", "config edit", "Open the config file in $EDITOR"),
                CommandPaletteEntry("migrate", "migrate", "Migrate local config and collections"),
            ],
        ),
        CommandPaletteSection(
            title="Main Workflow",
            commands=[
                CommandPaletteEntry("spec_template", "spec-template", "Create a starter job spec template"),
                CommandPaletteEntry("generate", "generate", "Generate jobs from a spec"),
                CommandPaletteEntry("submit", "submit", "Submit a collection"),
                CommandPaletteEntry("resubmit", "resubmit", "Resubmit jobs by state filter in a collection or by job ID"),
                CommandPaletteEntry("status", "status", "View live status for a collection"),
            ],
        ),
        CommandPaletteSection(
            title="Collections",
            commands=[
                CommandPaletteEntry("collections_list", "collections list", "List tracked collections"),
                CommandPaletteEntry("collections_show", "collections show", "Show detailed collection status"),
                CommandPaletteEntry("collections_analyze", "collections analyze", "Analyze outcomes by parameter"),
                CommandPaletteEntry("collections_refresh", "collections refresh", "Refresh collection states"),
                CommandPaletteEntry("collections_cancel", "collections cancel", "Cancel active jobs in a collection"),
                CommandPaletteEntry("collections_delete", "collections delete", "Delete a collection"),
            ],
        ),
        CommandPaletteSection(
            title="Notifications & Sync",
            commands=[
                CommandPaletteEntry("notify_job", "notify job", "Send a job lifecycle notification"),
                CommandPaletteEntry("notify_test", "notify test", "Send a synthetic test notification"),
                CommandPaletteEntry("notify_collection_final", "notify collection-final", "Send a collection-final report"),
                CommandPaletteEntry("sync", "sync", "Write and optionally push sync state"),
            ],
        ),
        CommandPaletteSection(
            title="Cleanup",
            commands=[
                CommandPaletteEntry("clean_outputs", "clean outputs", "Delete tracked failed outputs"),
                CommandPaletteEntry("clean_wandb", "clean wandb", "Delete short failed W&B runs"),
            ],
        ),
    ]


def _home_impl(ctx: typer.Context) -> int:
    sections = _command_sections()
    selected = choose_command(sections)
    if selected is None:
        canceled()
        return 0  # leaving a menu is not an error

    # Each palette entry's display name is exactly its argv ("collections list").
    argv = next(
        entry.name.split()
        for section in sections
        for entry in section.commands
        if entry.command_id == selected
    )
    result = app(
        args=argv,
        prog_name="slurmkit",
        standalone_mode=False,
        obj=ctx.obj,
    )
    return int(result or 0)


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    config_path: Optional[Path] = typer.Option(None, "--config", help="Path to a slurmkit config file."),
    ui: Optional[str] = typer.Option(None, "--ui", callback=choice(UI_MODES), help="Output style: plain, rich, or auto."),
    nointeractive: bool = typer.Option(False, "--nointeractive", help="Never prompt; fail instead when input is missing."),
    version: bool = typer.Option(False, "--version", callback=_version_callback, is_eager=True, help="Show the version and exit."),
) -> None:
    del version
    state = build_state(config_path=config_path, ui=ui, nointeractive=nointeractive)
    ctx.obj = state
    if ctx.invoked_subcommand is None:
        if can_prompt(state):
            raise typer.Exit(_home_impl(ctx))
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


@app.command("home")
def home_command(ctx: typer.Context) -> None:
    """Open the interactive command picker."""
    raise typer.Exit(_home_impl(ctx))
