# CLI Reference

Every command has `--help`. Running `slurmkit` with no command on a terminal opens an interactive command picker (`slurmkit home` does the same).

## Global options

```bash
slurmkit [--config PATH] [--ui plain|rich|auto] [--nointeractive] <command> ...
```

| Option | Description |
|---|---|
| `--config PATH` | Use this config file instead of `.slurmkit/config.yaml` |
| `--ui plain\|rich\|auto` | Output style (overrides `ui.mode`) |
| `--nointeractive` | Never prompt; a missing argument becomes an error |
| `--version` | Print the version |

Global options go before the command: `slurmkit --nointeractive submit exp1 -y`.

## Conventions

- **Collection arguments.** Commands that take a collection name also accept the path to its `collection.py`.
- **Confirmations.** `-y` / `--yes` skips the prompt. Confirmations of destructive actions default to No. Without a terminal (or with `--nointeractive`), `collections cancel`, `collections delete`, `clean outputs` and `clean wandb` refuse to run unless `-y` is given. Declining a confirmation exits with status 1.
- **Dry runs.** `--dry-run` previews and writes nothing, e.g. `[dry-run] Would submit 6 job(s).`
- **Validated choices.** Options with a fixed set of values (`--ui`, `--filter`, `--state`, `--format`, ...) reject anything else and suggest the closest value.
- **Errors.** Errors are reported on an `Error:` line. Exit status is 2 for usage errors (bad option, missing argument) and 1 for other failures. Set `SLURMKIT_DEBUG=1` for a traceback.
- **SLURM refresh.** `status`, `collections show` and `collections analyze` refresh states from `sacct` first. If SLURM cannot be reached they print one warning (`Could not refresh from SLURM: ... Showing states saved 3m ago.`) and use the saved states. `--no-refresh` skips the query.

## Project setup

### `slurmkit init`

Create `.slurmkit/config.yaml` in the current directory.

```bash
slurmkit init [--yes] [--force]
```

| Option | Description |
|---|---|
| `-y`, `--yes`, `--defaults` | Write the default configuration without prompting |
| `--force` | Overwrite an existing config file |

Without a terminal, `init` writes the defaults.

### `slurmkit spec-template`

Write a commented starter file: a YAML spec, or a `collection.py` with `--python`.

```bash
slurmkit spec-template [--python] [--name NAME] [-o PATH] [--force]
```

| Option | Description |
|---|---|
| `--python` | Write a Python collection file instead of a YAML spec |
| `--name NAME` | Collection name used in the `--python` template (default `my-sweep/v1`) |
| `-o`, `--output PATH` | Where to write (default `job_spec.yaml`, or `collection.py` with `--python`) |
| `--force` | Overwrite an existing file |

```bash
slurmkit spec-template --python --name lr-sweep/v1 -o experiments/lr-sweep/collection.py
slurmkit spec-template -o experiments/exp1/job_spec.yaml
```

### `slurmkit config`

```bash
slurmkit config show [--json]   # print the merged configuration
slurmkit config edit            # open the config file in $EDITOR
slurmkit config wizard          # edit common settings with prompts
```

### `slurmkit migrate`

Rewrite old local state into the current layout (`.slurm-kit/` → `.slurmkit/`, `.job-collections/` → `.slurmkit/collections/`, spec `output_dir` / `logs_dir` → `job_subdir`). Backups go to `.slurmkit/backups/`.

```bash
slurmkit migrate
```

### `slurmkit install-skill`

Install the slurmkit agent skill with `npx skills add`.

```bash
slurmkit install-skill [-y]
```

## Defining and submitting

### `slurmkit plan`

Show what `generate` / `submit` would change. Read-only.

```bash
slurmkit plan SOURCE [--into NAME] [--json]
```

`SOURCE` is a `collection.py` or a YAML spec. `--into` is required for YAML specs.

For a `collection.py`, runs are grouped as **new** (not tracked yet), **done** (new, but the `done_when` file exists), **tracked** (with their states), **changed** (tracked, but params differ from the file), **stale** (the last attempt ran with older params; `resubmit --filter stale`) and **removed** (tracked, no longer in the file). Warnings about unknown `{placeholders}` are printed too. For a YAML spec, `plan` lists the jobs that would be generated and how many are already in the collection.

```bash
slurmkit plan experiments/lr-sweep/collection.py
slurmkit plan experiments/exp1/job_spec.yaml --into exp1 --json
```

### `slurmkit generate`

Write job scripts for a `collection.py` or YAML spec and track them in a collection. Re-running is safe: jobs already in the collection are not added again.

```bash
slurmkit generate SOURCE [--into NAME] [--dry-run] [-y] [--update] [--allow-duplicates] [--force]
```

| Option | Description |
|---|---|
| `--into NAME` | Target collection. Required for YAML specs; for a `.py` file, picks one of several collections or overrides the name |
| `--dry-run` | Preview without writing scripts |
| `-y`, `--yes` | Skip the confirmation prompt |
| `--update` | Make tracked runs follow changed params (`.py` files). Unsubmitted runs get a new script; submitted attempts are never rewritten, so resubmit to run the new params |
| `--allow-duplicates` | Add jobs even if the same params are already in the collection (YAML specs) |
| `--force` | Overwrite job scripts tracked by another collection |

For YAML specs, combinations already in the collection are skipped and counted (`Already in collection (same params, skipped): N`). If the scripts would overwrite scripts tracked by a different collection, `generate` stops; use another `job_subdir` or pass `--force`.

```bash
slurmkit generate experiments/lr-sweep/collection.py
slurmkit generate experiments/lr-sweep/collection.py --update
slurmkit generate experiments/exp1/job_spec.yaml --into exp1 --dry-run
```

### `slurmkit submit`

Submit a collection's jobs with `sbatch`.

```bash
slurmkit submit COLLECTION [--filter unsubmitted|all] [--delay SECONDS] [--dry-run] [-y] [--include-done] [--force]
```

| Option | Description |
|---|---|
| `--filter unsubmitted\|all` | `unsubmitted` (default) submits jobs that were never submitted. `all` also resubmits submitted jobs, each as a new attempt |
| `--delay SECONDS` | Wait between submissions |
| `--dry-run` | Preview without submitting |
| `-y`, `--yes` | Skip the confirmation prompt |
| `--include-done` | Also submit runs whose `done_when` file exists (`.py` files) |
| `--force` | Overwrite job scripts tracked by another collection (`.py` files) |

Given a `collection.py`, `submit` first writes scripts for new runs (like `generate`), then submits every run that was never submitted and is not done. Each job ID is written to a journal as soon as sbatch returns it, so an interrupted or killed submit loses nothing. Use `--into NAME` when the file defines several collections. New attempts are recorded as `PENDING`.

```bash
slurmkit submit experiments/lr-sweep/collection.py --dry-run
slurmkit submit exp1 -y --delay 1
```

### `slurmkit resubmit`

Resubmit jobs selected by state, or one job by SLURM job ID. Each resubmission is a new attempt on the job.

```bash
slurmkit resubmit [COLLECTION] [--filter STATE] [--job-id ID] [--extra-params K=V,...] [--dry-run] [-y]
```

| Option | Description |
|---|---|
| `--filter STATE` | `failed` (default), `pending`, `running`, `completed`, `unknown`, `preempted`, `timeout`, `cancelled`, `node_fail`, `out_of_memory` / `oom`, `stale` (ran with params the collection no longer has, after `generate --update`), or `all` |
| `--job-id ID` | Resubmit the job that has this tracked SLURM job ID |
| `--extra-params K=V,...` | Extra parameters for the regenerated scripts (appended as flags for Python collections) |
| `--extra-params-file FILE` | Python file with `get_extra_params(context) -> dict` (`--extra-params-function` to rename) |
| `--select-file FILE` | Python file with `should_resubmit(context) -> bool` (`--select-function` to rename) |
| `--template PATH` | Template for regenerated scripts (YAML collections) |
| `--submission-group LABEL` | Label for this batch of resubmissions |
| `--regenerate / --no-regenerate` | Re-render scripts before submitting (default), or reuse the existing scripts |
| `--dry-run` | Preview without submitting |
| `-y`, `--yes` | Skip the confirmation prompt |

`failed` matches every failure. The specific filters (`timeout`, `oom`, `preempted`, ...) match the job's resolved state only: `--filter oom` does not pick a job that completed even if one of its steps ran out of memory.

With `--job-id`, the collection is found automatically; pass `COLLECTION` too if the ID appears in several collections. `--filter` is checked against that job's latest state. `--select-file` is not supported with `--job-id`.

```bash
slurmkit resubmit exp1 --filter failed --dry-run
slurmkit resubmit exp1 --filter timeout --extra-params resume=true
slurmkit resubmit --job-id 123456 --no-regenerate -y
```

## Inspecting

### `slurmkit status`

Progress summary for one collection.

```bash
slurmkit status COLLECTION [--json] [--no-refresh]
```

### `slurmkit collections list`

All tracked collections with job counts. Uses saved states (no SLURM query).

```bash
slurmkit collections list [--json]
```

### `slurmkit collections show`

Summary and per-job table.

```bash
slurmkit collections show COLLECTION [--state STATE] [--json] [--no-refresh]
```

`--state` is one of `all` (default), `pending`, `running`, `completed`, `failed`, `unknown`, `not_submitted`. The columns and pager are set in config (`ui.columns.collections_show`, `ui.collections_show.pager`). In `--json` output each job has `effective_raw_state` with the `sacct` rows the state was derived from.

### `slurmkit collections analyze`

Success and failure rates by parameter value.

```bash
slurmkit collections analyze COLLECTION [--param NAME ...] [--min-support N] [--top-k N] [--json] [--no-refresh]
```

| Option | Description |
|---|---|
| `--param NAME` | Only analyze these parameters (repeatable) |
| `--min-support N` | Minimum number of jobs for a value to be highlighted (default 3) |
| `--top-k N` | Number of risky and stable values to show (default 10) |

### `slurmkit collections export`

One row per job, as CSV, TSV or JSON.

```bash
slurmkit collections export COLLECTION [-f csv|tsv|json] [-o FILE] [--attempt-mode latest|primary] [--metrics TEMPLATE] [--refresh]
```

| Option | Description |
|---|---|
| `-f`, `--format` | `csv` (default), `tsv` or `json` |
| `-o`, `--output FILE` | Write to a file instead of stdout |
| `--attempt-mode` | Export each job's `latest` attempt (default) or its `primary` (first) attempt |
| `--metrics TEMPLATE` | Per-job metrics file, e.g. `results/{job_name}/metrics.json`. Placeholders: `job_name`, `job_id`, `collection`, `results_dir`, any param. Default: the collection's `metrics` (Python) or config `export.metrics_path` |
| `--refresh` | Refresh states from SLURM first (export uses saved states by default) |

CSV/TSV columns: `collection`, `job_name`, `job_id`, `attempt`, `attempts`, `state`, `raw_state`, `done`, `runtime_s`, `submitted_at`, `started_at`, `completed_at`, `output_path`, `results_dir`, `tags`, then `param.<name>` and `metric.<name>`. Base columns that are empty for every job are left out. Nested metrics are joined with dots. JSON output keeps `params` and `metrics` as nested objects.

### `slurmkit collections refresh`

Update saved job states from SLURM.

```bash
slurmkit collections refresh COLLECTION
slurmkit collections refresh --all
```

If `sacct` fails, `refresh` prints the error and exits with status 1. Only attempts submitted on the current cluster are queried (see `slurm.cluster_name` in [Configuration](configuration.md)).

## Managing

### `slurmkit collections cancel`

`scancel` every pending or running job in a collection.

```bash
slurmkit collections cancel COLLECTION [--dry-run] [-y]
```

`--dry-run` lists the jobs and writes nothing.

### `slurmkit collections delete`

Delete a collection's tracking file. Job scripts and logs are kept.

```bash
slurmkit collections delete COLLECTION [-y]
```

### `slurmkit clean outputs`

Delete the log files of failed jobs that ran for less than a threshold.

```bash
slurmkit clean outputs COLLECTION [--threshold SECONDS] [--min-age DAYS] [--dry-run] [-y]
```

`--threshold` and `--min-age` default to `cleanup.threshold_seconds` (300) and `cleanup.min_age_days` (3) from the config.

### `slurmkit clean wandb`

Delete short failed W&B runs. Needs the `wandb` package (`pip install "slurmkit[wandb]"`).

```bash
slurmkit clean wandb [--project NAME ...] [--entity NAME] [--threshold SECONDS] [--min-age DAYS] [--dry-run] [-y]
```

Projects default to `wandb.default_projects` (or `$SLURMKIT_WANDB_PROJECT`), the entity to `wandb.entity`.

### `slurmkit sync`

Write this cluster's job states to `.slurmkit/sync/<hostname>.yaml`. See [Cross-Cluster Sync](sync.md).

```bash
slurmkit sync [--collection NAME ...] [--push]
```

`--push` commits only the sync file and pushes.

## Notifications

```bash
slurmkit notify test [--route NAME ...] [--strict] [--dry-run]
slurmkit notify job --job-id ID [--exit-code N] [--collection NAME] [--on failed|always] [--route NAME ...] [--tail-lines N] [--strict] [--dry-run]
slurmkit notify collection-final --job-id ID [--trigger-exit-code N] [--collection NAME] [--route NAME ...] [--force] [--no-refresh] [--strict] [--dry-run]
```

`--collection` defaults to `$SLURMKIT_COLLECTION` (set in scripts generated from a `collection.py`), otherwise the collection is found by job ID. See [Notifications](notifications.md).
