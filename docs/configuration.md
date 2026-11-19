# Configuration

slurmkit reads `.slurmkit/config.yaml` in the project root. Settings are merged in this order (later wins):

1. Built-in defaults
2. The config file
3. Environment variables
4. CLI flags

Create the file with `slurmkit init` (or `slurmkit init --yes` for the defaults without prompts). `slurmkit config show` prints the merged result.

## Project root

slurmkit walks up from the current directory to the nearest directory that contains `.slurmkit/`, and treats it as the project root. Relative paths in the config, in collection files and in YAML specs resolve against that root, and jobs are submitted from it, so commands behave the same from any subdirectory.

`--config PATH` (or `$SLURMKIT_CONFIG`) points at a different config file. If that file sits in a `.slurmkit/` directory, its parent is the project root.

## Default config

```yaml
# Root directory for job scripts and logs.
jobs_dir: .jobs/

# Patterns used to find a job's log when its script has no #SBATCH --output.
output_patterns:
  - "{job_name}.{job_id}.out"
  - "{job_name}.{job_id}.*.out"
  - "slurm-{job_id}.out"

# Default SLURM arguments for every generated job.
slurm_defaults:
  partition: compute
  time: "24:00:00"
  mem: 16G
  nodes: 1
  ntasks: 1

# How slurmkit calls SLURM.
slurm:
  command_timeout: 60    # seconds before sbatch/sacct/squeue/scancel is abandoned (0 = no limit)
  cluster_name: null     # tags each attempt; empty = $SLURM_CLUSTER_NAME, then scontrol

# Defaults for `slurmkit collections export`.
export:
  metrics_path: null     # e.g. "results/{job_name}/metrics.json"

# Defaults for `slurmkit clean outputs` and `slurmkit clean wandb`.
cleanup:
  threshold_seconds: 300
  min_age_days: 3

ui:
  mode: auto             # plain | rich | auto
  interactive: true
  columns:
    collections_show:
      - job_name
      - job_id
      - state
      - runtime
      - eta_completion
      - attempt
      - submission_group
      - resubmissions
      - output_path
  collections_show:
    pager: less          # less | none

notifications:
  defaults:
    events: [job_failed]
    timeout_seconds: 5
    max_attempts: 3
    backoff_seconds: 0.5
    output_tail_lines: 40
  job:
    ai:
      enabled: false
      callback: null
  collection_final:
    attempt_mode: latest
    min_support: 3
    top_k: 10
    include_failed_output_tail_lines: 20
    ai:
      enabled: false
      callback: null
  routes: []

wandb:
  entity: null
  default_projects: []
```

## Settings

### `jobs_dir`

Root for generated job scripts and logs. Each collection uses `{jobs_dir}/{job_subdir}/job_scripts/` and `{jobs_dir}/{job_subdir}/logs/`. For a Python collection, `job_subdir` defaults to the collection name; for a YAML spec it is the spec's `job_subdir` (see [Job Generation](job-generation.md)).

### `output_patterns`

slurmkit records each job's log path from the script's `#SBATCH --output` directive. When a script has none, it searches `jobs_dir` for a file matching one of these patterns. `{job_name}` and `{job_id}` are placeholders; the job ID must match as a whole token, so job `123` never matches `train.41234.out`.

### `slurm_defaults`

SLURM arguments applied to every generated job. A Python collection's `slurm`, `resources(run)` and `Run.slurm` are merged over them, in that order; a YAML spec's `slurm_args.defaults` and `slurm_args.logic` likewise.

### `slurm.command_timeout`

Seconds before a call to `sbatch`, `sacct`, `squeue` or `scancel` is abandoned (default 60). `0` disables the limit. A timed-out refresh is reported as a warning and saved states are shown.

### `slurm.cluster_name`

Name of the SLURM cluster this checkout talks to. Every new attempt records it, and refreshes only query attempts from the current cluster, so a collection shared between clusters (for example through git) never asks one cluster's `sacct` about another cluster's job IDs. Leave it empty to detect it from `$SLURM_CLUSTER_NAME`, then `scontrol show config`. Attempts without a recorded cluster are always queried.

### `export.metrics_path`

Default per-job metrics file for `slurmkit collections export`, used for YAML collections (Python collections set `metrics` in `collection.py`). Placeholders: `{job_name}`, `{job_id}`, `{collection}`, `{results_dir}` and any job parameter. Relative paths resolve against the project root. `--metrics` overrides it.

### `cleanup`

Defaults for `--threshold` (seconds) and `--min-age` (days) of `slurmkit clean outputs` and `slurmkit clean wandb`: only failed jobs that ran for at most `threshold_seconds` and are at least `min_age_days` old are deleted.

### `ui`

| Key | Description |
|---|---|
| `ui.mode` | `plain`, `rich` or `auto` (rich on a terminal). `--ui` overrides it |
| `ui.interactive` | Allow prompts and the command picker on a terminal. `--nointeractive` overrides it |
| `ui.columns.collections_show` | Columns of the jobs table in `collections show`, in order |
| `ui.collections_show.pager` | `less` or `none` for `collections show` |

### `notifications`

Routes (Slack, Discord, email, webhook), events and AI summary callbacks. A collection can override these settings: `notifications=` in `collection.py`, or a top-level `notifications` block in a YAML spec. See [Notifications](notifications.md).

### `wandb`

`wandb.entity` and `wandb.default_projects` are the defaults for `slurmkit clean wandb`.

## Fixed directories

These paths are derived from the project root and are not configurable:

| Path | Contents |
|---|---|
| `.slurmkit/collections/` | One YAML file per collection (`lr-sweep/v1` → `lr-sweep/v1.yaml`) |
| `.slurmkit/sync/` | Per-host snapshots written by `slurmkit sync` |
| `.slurmkit/locks/collections/` | Lock files that serialize writes to each collection |
| `.slurmkit/backups/` | Backups written by `slurmkit migrate` |

## Environment variables

| Variable | Effect |
|---|---|
| `SLURMKIT_CONFIG` | Path to the config file |
| `SLURMKIT_JOBS_DIR` | Overrides `jobs_dir` |
| `SLURMKIT_WANDB_ENTITY` | Overrides `wandb.entity` |
| `SLURMKIT_WANDB_PROJECT` | Overrides `wandb.default_projects` (comma-separated list) |
| `SLURMKIT_DEBUG` | `1` prints the full traceback on errors |
| `SLURM_CLUSTER_NAME` | Used for `slurm.cluster_name` when the config leaves it empty |

Generated job scripts also export `SLURMKIT_COLLECTION`, `SLURMKIT_RUN_ID`, `SLURMKIT_JOB_NAME` and `SLURMKIT_RESULTS_DIR` (Python collections). `slurmkit notify` uses `SLURMKIT_COLLECTION` to find the collection.

## Timestamps

Times written by slurmkit include the UTC offset (`2026-03-15T10:35:00-05:00`). SLURM reports times without an offset; slurmkit reads them as local time on the machine that queried `sacct`.
