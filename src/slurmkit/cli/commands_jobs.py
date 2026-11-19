"""Top-level generation, submission, resubmission, and status commands."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from slurmkit.collections import CollectionManager
from slurmkit.definitions import (
    DefinitionPlan,
    execute_definition_sync,
    format_plan_lines,
    is_definition_path,
    load_definition,
    plan_definition,
    render_python_collection_template,
    runs_to_submit,
)
from slurmkit.generate import render_job_spec_template

from .helpers import resolve_collection_name, resolve_spec_path, resolve_target_collection_for_generate
from .prompts import canceled, prompt_confirm
from .rendering import print_json, print_review, print_warnings, render_collection_show
from .runtime import activity, can_prompt, get_state
from .validation import SUBMIT_FILTERS, choice, choice_error, suggest
from slurmkit.workflows.collections import show_collection
from slurmkit.workflows.jobs import (
    ResubmitFilterError,
    execute_generate,
    execute_resubmit_collection,
    execute_submit_collection,
    format_resubmit_filter_values,
    normalize_resubmit_filter_name,
    plan_generate,
    plan_resubmit_collection,
    plan_submit_collection,
)


_check_submit_filter = choice(SUBMIT_FILTERS)


def _submit_filter(value: str) -> str:
    try:
        return _check_submit_filter(value)
    except typer.BadParameter as exc:
        from slurmkit.workflows.jobs import RESUBMIT_FILTER_VALUES

        if suggest(value, RESUBMIT_FILTER_VALUES):
            raise typer.BadParameter(
                f"{exc.message} To rerun jobs by state, use `slurmkit resubmit <collection> --filter <state>`."
            ) from exc
        raise


def register(app: typer.Typer) -> None:
    def _parse_resubmit_filter(value: str) -> str:
        try:
            return normalize_resubmit_filter_name(value)
        except ResubmitFilterError as exc:
            from slurmkit.workflows.jobs import RESUBMIT_FILTER_VALUES

            raise typer.BadParameter(
                choice_error(value, RESUBMIT_FILTER_VALUES),
                param_hint="--filter",
            ) from exc

    @app.command("spec-template")
    def spec_template_command(
        ctx: typer.Context,
        output: Optional[Path] = typer.Option(
            None,
            "--output",
            "-o",
            help="Where to write the template (default: job_spec.yaml, or collection.py with --python).",
        ),
        python: bool = typer.Option(False, "--python", help="Write a Python collection file instead of a YAML spec."),
        name: str = typer.Option("my-sweep/v1", "--name", help="Collection name used in a --python template."),
        force: bool = typer.Option(False, "--force", help="Overwrite existing output file."),
    ) -> None:
        """Write a commented starter job spec (YAML) or collection file (--python)."""
        state = get_state(ctx)
        destination = Path(output) if output is not None else Path("collection.py" if python else "job_spec.yaml")
        if destination.exists() and not force:
            raise typer.BadParameter(
                f"Output file already exists: {destination}. Use --force to overwrite."
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = (
            render_python_collection_template(name=name, path=str(destination))
            if python or destination.suffix == ".py"
            else render_job_spec_template(config=state.config)
        )
        destination.write_text(content, encoding="utf-8")
        typer.echo(f"Spec template written to: {destination}")
        raise typer.Exit(0)

    @app.command("generate")
    def generate_command(
        ctx: typer.Context,
        spec: Optional[Path] = typer.Argument(None, help="A collection.py file or a job spec YAML file."),
        into: Optional[str] = typer.Option(None, "--into", help="Target collection name (YAML specs; for .py files, picks/overrides the name)."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing scripts."),
        yes: bool = typer.Option(False, "-y", "--yes", help="Skip the confirmation prompt."),
        update: bool = typer.Option(False, "--update", help="Re-render tracked runs whose params changed (.py files)."),
        allow_duplicates: bool = typer.Option(False, "--allow-duplicates", help="Add jobs even if the same params are already in the collection (YAML specs)."),
        force: bool = typer.Option(False, "--force", help="Overwrite job scripts that belong to another collection."),
    ) -> None:
        """Write job scripts for a collection.py or YAML spec and track them.

        Re-running is safe: jobs that are already tracked are not added again.
        """
        state = get_state(ctx)
        manager = CollectionManager(config=state.config)
        spec_path = resolve_spec_path(state, spec)
        if not spec_path.exists():
            raise typer.BadParameter(f"Spec file not found: {spec_path}")
        if is_definition_path(spec_path):
            plan = _plan_python(state, manager, spec_path, into)
            _print_definition_plan(plan)
            if dry_run:
                typer.echo("[dry-run] No scripts were written.")
                raise typer.Exit(0)
            if not plan.new_runs and not (update and plan.changed_runs):
                typer.echo("Nothing to generate.")
                raise typer.Exit(0)
            if not yes and can_prompt(state):
                confirmed = prompt_confirm("Write these job scripts?", default=True)
                if confirmed is None or not confirmed:
                    raise typer.Exit(canceled())
            result = execute_definition_sync(
                config=state.config, manager=manager, plan=plan, update=update, force=force
            )
            typer.echo(
                f"Generated {result['added']} job script(s)"
                + (f", updated {result['updated']}" if result["updated"] else "")
                + f" in collection '{plan.collection_name}'."
            )
            if result.get("already_submitted"):
                ids = result["already_submitted"]
                typer.echo(
                    f"{len(ids)} updated run(s) were already submitted ({', '.join(ids[:4])}"
                    f"{', ...' if len(ids) > 4 else ''}); their past attempts keep the parameters they "
                    "ran with. To run the new parameters: "
                    f"`slurmkit resubmit {plan.collection_name} --filter stale`.",
                    err=True,
                )
            raise typer.Exit(0)
        collection_name, _spec_data = resolve_target_collection_for_generate(
            state,
            manager,
            into=into,
            spec_path=spec_path,
        )
        plan = plan_generate(
            config=state.config,
            manager=manager,
            spec_path=spec_path,
            collection_name=collection_name,
            allow_duplicates=allow_duplicates,
        )
        print_review(plan.review)
        if not dry_run and not yes and can_prompt(state):
            confirmed = prompt_confirm("Generate these job scripts?", default=True)
            if confirmed is None or not confirmed:
                raise typer.Exit(canceled())
        if not plan.items and not dry_run:
            typer.echo("Nothing to generate: every job in the spec is already in the collection.")
            raise typer.Exit(0)
        result = execute_generate(
            config=state.config,
            manager=manager,
            plan=plan,
            dry_run=dry_run,
            force=force,
        )
        if dry_run:
            show_preview = False
            if can_prompt(state):
                confirmed = prompt_confirm("Show preview of first job?", default=False)
                if confirmed is None:
                    raise typer.Exit(canceled())
                show_preview = confirmed
            if show_preview and result["preview"] is not None:
                typer.echo("")
                typer.echo("[DRY RUN] Preview of first job:")
                typer.echo("-" * 80)
                typer.echo(str(result["preview"]).rstrip())
                typer.echo("-" * 80)
            raise typer.Exit(0)
        typer.echo(f"Generated {result['generated_count']} job script(s) into collection '{collection_name}'.")
        raise typer.Exit(0)

    @app.command("submit")
    def submit_command(
        ctx: typer.Context,
        collection: Optional[str] = typer.Argument(None, help="Collection name or a collection.py file."),
        filter_name: str = typer.Option(
            "unsubmitted",
            "--filter",
            callback=_submit_filter,
            help="'unsubmitted' (default) or 'all' (already-submitted jobs get a new attempt).",
        ),
        delay: float = typer.Option(0.0, "--delay", help="Delay in seconds between submissions."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Preview without submitting."),
        yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation prompt."),
        include_done: bool = typer.Option(False, "--include-done", help="Also submit runs whose done_when file exists (.py files)."),
        into: Optional[str] = typer.Option(None, "--into", help="Which collection to submit when a .py file defines several."),
        force: bool = typer.Option(False, "--force", help="Overwrite job scripts that belong to another collection."),
    ) -> None:
        """Submit a collection's jobs with sbatch.

        Given a collection.py, first writes scripts for new runs (like
        `generate`), then submits every run that was never submitted and is
        not already done.
        """
        state = get_state(ctx)
        manager = CollectionManager(config=state.config)
        if is_definition_path(collection):
            if filter_name != "unsubmitted":
                raise typer.BadParameter(
                    "With a collection.py, submit sends runs that were never submitted; "
                    "use `slurmkit resubmit <collection> --filter <state>` to rerun others.",
                    param_hint="--filter",
                )
            _submit_python(state, manager, Path(str(collection)), delay=delay, dry_run=dry_run, yes=yes,
                           include_done=include_done, force=force, into=into)
        collection_name = resolve_collection_name(
            state,
            manager,
            collection,
            prompt_title="Select a collection to submit",
        )
        target = manager.load(collection_name)
        plan = plan_submit_collection(collection=target, filter_name=filter_name)
        print_review(plan.review)
        if not dry_run and not yes and can_prompt(state):
            confirmed = prompt_confirm("Submit jobs now?", default=True)
            if confirmed is None or not confirmed:
                raise typer.Exit(canceled())
        result = execute_submit_collection(
            manager=manager,
            plan=plan,
            delay=delay,
            dry_run=dry_run,
        )
        _report_submissions(result, total=len(plan.items), verb="submit", dry_run=dry_run)

    @app.command("resubmit")
    def resubmit_command(
        ctx: typer.Context,
        collection: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
        job_id: Optional[str] = typer.Option(
            None,
            "--job-id",
            help="Resubmit one logical job by a tracked SLURM job ID.",
        ),
        filter_name: str = typer.Option(
            "failed",
            "--filter",
            callback=_parse_resubmit_filter,
            help=(
                "Resubmit jobs by latest effective state. "
                f"Allowed: {format_resubmit_filter_values()}."
            ),
        ),
        template: Optional[Path] = typer.Option(None, "--template", help="Override template for regenerated scripts."),
        extra_params: Optional[str] = typer.Option(None, "--extra-params", help="Comma-separated KEY=VAL overrides."),
        extra_params_file: Optional[Path] = typer.Option(None, "--extra-params-file", help="Python file with get_extra_params(context)->dict."),
        extra_params_function: str = typer.Option("get_extra_params", "--extra-params-function", help="Extra params callback name."),
        select_file: Optional[Path] = typer.Option(None, "--select-file", help="Python file with should_resubmit(context)->bool."),
        select_function: str = typer.Option("should_resubmit", "--select-function", help="Selection callback name."),
        submission_group: Optional[str] = typer.Option(None, "--submission-group", help="Submission group label."),
        regenerate: Optional[bool] = typer.Option(None, "--regenerate/--no-regenerate", help="Regenerate scripts before submission."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Preview without resubmitting."),
        yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation prompt."),
    ) -> None:
        """Resubmit jobs selected by state (or one job by --job-id)."""
        state = get_state(ctx)
        manager = CollectionManager(config=state.config)
        target_job_names = None
        if job_id is None:
            collection_name = resolve_collection_name(
                state,
                manager,
                collection,
                prompt_title="Select a collection to resubmit",
            )
            target = manager.load(collection_name)
        else:
            if select_file is not None:
                raise typer.BadParameter(
                    "`--select-file` cannot be used with `--job-id`.",
                    param_hint="--select-file",
                )
            if select_function != "should_resubmit":
                raise typer.BadParameter(
                    "`--select-function` cannot be used with `--job-id`.",
                    param_hint="--select-function",
                )
            resolution = manager.resolve_job_id(job_id, collection_name=collection)
            if collection and any(warning == f"Collection '{collection}' was not found." for warning in resolution.warnings):
                raise typer.BadParameter(
                    f"Collection '{collection}' was not found.",
                    param_hint="collection",
                )
            for warning in resolution.warnings:
                typer.echo(f"Warning: {warning}", err=True)
            if not resolution.matches:
                if collection:
                    raise typer.BadParameter(
                        f"Job ID '{job_id}' was not found in collection '{collection}'.",
                        param_hint="--job-id",
                    )
                raise typer.BadParameter(
                    f"No collection found for job ID '{job_id}'.",
                    param_hint="--job-id",
                )
            if len(resolution.matches) > 1:
                names = ", ".join(sorted(match.collection_name for match in resolution.matches))
                raise typer.BadParameter(
                    f"Job ID '{job_id}' matched multiple collections ({names}). "
                    "Pass the collection positional argument to disambiguate.",
                    param_hint="--job-id",
                )
            match = resolution.matches[0]
            target = match.collection
            target_job_names = [str(match.job["job_name"])]
        try:
            plan = plan_resubmit_collection(
                config=state.config,
                collection=target,
                filter_name=filter_name,
                template=template,
                extra_params=extra_params,
                extra_params_file=extra_params_file,
                extra_params_function=extra_params_function,
                select_file=select_file,
                select_function=select_function,
                submission_group=submission_group,
                regenerate=regenerate,
                target_job_names=target_job_names,
            )
        except ResubmitFilterError as exc:
            raise typer.BadParameter(str(exc), param_hint="--filter") from exc
        if not dry_run:
            # Persist the states refreshed while planning, without clobbering
            # anything another process wrote in the meantime.
            with manager.transaction(target.name) as stored:
                stored.merge_states_from(target)
        print_review(plan.review)
        print_warnings(plan.warnings)
        if not dry_run and not yes and can_prompt(state):
            confirmed = prompt_confirm("Resubmit jobs now?", default=True)
            if confirmed is None or not confirmed:
                raise typer.Exit(canceled())
        result = execute_resubmit_collection(
            manager=manager,
            plan=plan,
            dry_run=dry_run,
        )
        _report_submissions(
            {"submitted_count": result["resubmitted_count"], "results": result["results"]},
            total=len(plan.items),
            verb="resubmit",
            dry_run=dry_run,
        )

    @app.command("plan")
    def plan_command(
        ctx: typer.Context,
        source: Path = typer.Argument(..., help="A collection.py file or a job spec YAML file."),
        into: Optional[str] = typer.Option(None, "--into", help="Collection name (required for YAML specs)."),
        json_mode: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """Show what generate/submit would change, without touching anything."""
        state = get_state(ctx)
        manager = CollectionManager(config=state.config)
        if not source.exists():
            raise typer.BadParameter(f"File not found: {source}", param_hint="source")
        if is_definition_path(source):
            plan = _plan_python(state, manager, source, into)
            if json_mode:
                print_json(format_plan_lines(plan))
            else:
                _print_definition_plan(plan, show_next=True)
            raise typer.Exit(0)
        if not into:
            raise typer.BadParameter("YAML specs need --into <collection>.", param_hint="--into")
        yaml_plan = plan_generate(
            config=state.config, manager=manager, spec_path=source, collection_name=manager.normalize_name(into)
        )
        if json_mode:
            print_json(
                {
                    "collection": yaml_plan.collection_name,
                    "new": [item["job_name"] for item in yaml_plan.items],
                    "already_present": yaml_plan.skipped_existing,
                    "clashes": yaml_plan.clashes,
                }
            )
        else:
            print_review(yaml_plan.review)
        raise typer.Exit(0)

    @app.command("status")
    def status_command(
        ctx: typer.Context,
        collection: Optional[str] = typer.Argument(None, help="Collection name (or its collection.py)."),
        json_mode: bool = typer.Option(False, "--json", help="Emit JSON output."),
        no_refresh: bool = typer.Option(False, "--no-refresh", help="Show saved states without querying SLURM."),
    ) -> None:
        """Summarize a collection's progress (refreshes states from SLURM)."""
        state = get_state(ctx)
        manager = CollectionManager(config=state.config)
        collection_name = resolve_collection_name(
            state,
            manager,
            collection,
            prompt_title="Select a collection to inspect",
            structured_output=json_mode,
        )
        with activity(state, f"Refreshing {collection_name} from SLURM..."):
            rendered = show_collection(
                config=state.config,
                manager=manager,
                name=collection_name,
                refresh=not no_refresh,
                state_filter="all",
                json_mode=json_mode,
                attempt_mode="latest",
                include_jobs_table=False,
                include_jobs_in_payload=False,
                compact_payload=True,
            )
        print_warnings(rendered.warnings)
        if json_mode:
            print_json(rendered.payload)
            raise typer.Exit(0)
        render_collection_show(ui=state.ui, config=state.config, report=rendered.report)
        raise typer.Exit(0)


def _report_submissions(result: dict, *, total: int, verb: str, dry_run: bool) -> None:
    """Print the outcome of a submit/resubmit run and exit with a meaningful code."""
    failures = [item for item in result.get("results", []) if not item.get("success")]
    for item in failures:
        typer.echo(f"Failed {item['job_name']}: {item['message']}", err=True)
    if dry_run:
        typer.echo(f"[dry-run] Would {verb} {total} job(s). Nothing was submitted.")
        raise typer.Exit(0)
    past = "Submitted" if verb == "submit" else "Resubmitted"
    typer.echo(f"{past} {result['submitted_count']}/{total} job(s).")
    raise typer.Exit(1 if failures else 0)


def _plan_python(state, manager: CollectionManager, path: Path, into: Optional[str]) -> DefinitionPlan:
    from slurmkit.definitions import load_definitions

    found = load_definitions(path, project_root=state.config.project_root)
    definition = None
    if into is not None:
        definition = next((item for item in found if item.name == into), None)
    if definition is None:
        if len(found) > 1:
            names = ", ".join(item.name for item in found)
            raise typer.BadParameter(f"{path} defines several collections ({names}); pick one with --into.")
        definition = found[0]
    name_override = into if into is not None and into != definition.name else None
    if name_override:
        typer.echo(f"Note: tracking '{definition.name}' as '{name_override}' (--into).", err=True)
    return plan_definition(config=state.config, manager=manager, definition=definition, name_override=name_override)


def _print_definition_plan(plan: DefinitionPlan, *, show_next: bool = False) -> None:
    info = format_plan_lines(plan)

    def _ids(ids: list, limit: int = 4) -> str:
        shown = ", ".join(ids[:limit])
        return shown + (f", ... (+{len(ids) - limit})" if len(ids) > limit else "")

    typer.echo("")
    typer.secho(f"{info['collection']}", bold=True, nl=False)
    typer.echo(f"  ({info['source']} · {info['runs']} runs)")
    typer.echo(f"  {len(info['new']):>4} new        {_ids(info['new']) if info['new'] else 'nothing to add'}")
    if info["done"]:
        typer.echo(f"  {len(info['done']):>4} done       {_ids(info['done'])} (done_when satisfied; skipped)")
    typer.echo(f"  {info['tracked']:>4} tracked    {info['tracked_summary'] or '-'}")
    if info["stale"]:
        typer.echo(f"  {len(info['stale']):>4} stale      {_ids(info['stale'])} (ran with older params; resubmit --filter stale)")
    if info["changed"]:
        typer.echo(f"  {len(info['changed']):>4} changed    {_ids(info['changed'])} (params differ from the file; apply with generate --update)")
    if info["removed"]:
        typer.echo(f"  {len(info['removed']):>4} removed    {_ids(info['removed'])} (no longer defined; kept in history)")
    typer.echo(f"  scripts    {info['scripts_dir']}")
    for warning in info["warnings"]:
        typer.secho(f"  warning    {warning}", fg="yellow", err=True)
    if info["clashes"]:
        owners = ", ".join(sorted(set(info["clashes"].values())))
        typer.secho(
            f"  clash      {len(info['clashes'])} script path(s) already belong to {owners}; set job_subdir= or use --force",
            fg="red",
            err=True,
        )
    if show_next:
        source = info["source"]
        if info["new"]:
            typer.echo(f"\nNext: slurmkit submit {source}")
        else:
            typer.echo("\nUp to date: nothing new to submit.")
        if plan.tracked_states.get("failed"):
            typer.echo(f"Failed runs are not resubmitted by submit; use: slurmkit resubmit {info['collection']} --filter failed")


def _submit_python(state, manager: CollectionManager, path: Path, *, delay: float, dry_run: bool, yes: bool,
                   include_done: bool, force: bool, into: Optional[str] = None) -> None:
    plan = _plan_python(state, manager, path, into)
    _print_definition_plan(plan)
    pending_existing = []
    if plan.existing is not None:
        pending_existing = [
            job["job_name"] for job in plan.existing.jobs
            if not job["attempts"][0].get("job_id") and job["job_name"] in {run.id for run in plan.definition.runs}
        ]
    would_submit = len(plan.new_runs) + len(pending_existing) + (len(plan.done_runs) if include_done else 0)
    if dry_run:
        typer.echo(f"[dry-run] Would write {len(plan.new_runs)} script(s) and submit {would_submit} job(s).")
        raise typer.Exit(0)
    if would_submit == 0:
        typer.echo("Nothing to submit.")
        raise typer.Exit(0)
    if not yes and can_prompt(state):
        confirmed = prompt_confirm(f"Submit {would_submit} job(s)?", default=True)
        if confirmed is None or not confirmed:
            raise typer.Exit(canceled())
    result = execute_definition_sync(
        config=state.config, manager=manager, plan=plan, include_done=include_done, force=force
    )
    tracked = result["collection"] or manager.load(plan.collection_name)
    names = set(runs_to_submit(plan, tracked, include_done=include_done))
    submit_plan = plan_submit_collection(collection=tracked, filter_name="unsubmitted")
    submit_plan.items = [item for item in submit_plan.items if item["job_name"] in names]
    outcome = execute_submit_collection(manager=manager, plan=submit_plan, delay=delay, dry_run=False)
    _report_submissions(outcome, total=len(submit_plan.items), verb="submit", dry_run=False)
