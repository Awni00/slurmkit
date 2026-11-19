# Collections

A collection is a named set of jobs that slurmkit tracks: their parameters, scripts, every submission attempt and its SLURM state. Collections are created by `slurmkit submit collection.py` or `slurmkit generate`, and every inspect, retry and cleanup command works on one.

## Names and storage

Each collection is one YAML file under `.slurmkit/collections/`. Names can be nested with `/`:

```text
lr-sweep/v1   →   .slurmkit/collections/lr-sweep/v1.yaml
```

Each segment must match `[A-Za-z0-9._-]+`. Spaces, backslashes, empty segments, `.`/`..` and absolute paths are rejected.

Any command that takes a collection name also accepts the path to its `collection.py`.

## Jobs, attempts and states

Each job has stable fields (name, parameters, results directory) and an ordered list of **attempts**. The first submission is the `primary` attempt; each `resubmit` (or `submit --filter all`) adds a `resubmission` attempt, so the history is kept.

Every attempt stores the raw SLURM state (`COMPLETED`, `TIMEOUT`, `OUT_OF_MEMORY`, ...). Commands group raw states into:

| State | Raw SLURM states |
|---|---|
| `pending` | `PENDING`, `REQUEUED`, `SUSPENDED`, ... |
| `running` | `RUNNING`, `COMPLETING`, ... |
| `completed` | `COMPLETED` |
| `failed` | `FAILED`, `CANCELLED`, `TIMEOUT`, `OUT_OF_MEMORY`, `NODE_FAIL`, `PREEMPTED`, `DEADLINE`, `BOOT_FAIL` |
| `unknown` | no usable record |
| `not_submitted` | the job has no job ID yet |

The state is resolved from all `sacct` rows of a job (the job itself, `.batch`, `.extern` and other steps). The real cause wins: a job that SLURM cancels for exceeding its time limit is `TIMEOUT`, not `CANCELLED`; likewise `NODE_FAIL`, `OUT_OF_MEMORY`, `DEADLINE`, `BOOT_FAIL` and `PREEMPTED`. The rows and the rule used are stored in the attempt's `raw_state` field.

A newly submitted attempt is recorded as `PENDING`. If `sacct` answers but has no record of a job (for example, it was purged from accounting), a `done_when` file the run wrote after it was submitted marks it completed. A failing `sacct` is reported as an error, never read as "no record".

## Refreshing from SLURM

`status`, `collections show` and `collections analyze` refresh states from `sacct` before printing. Attempts whose final state SLURM has already confirmed are not queried again, except `PREEMPTED` and `NODE_FAIL`, which SLURM may requeue (they are re-checked for up to 7 days). An outcome recorded by a job's own notify trap counts as provisional: `sacct` can refine it (e.g. `FAILED` to `TIMEOUT`), and if the job was requeued (pending again, or running a run that started after the trap) the state follows `sacct` again. If SLURM cannot be reached (no `sacct`, a timeout, an error), they print one warning and show the saved states:

```text
Warning: Could not refresh from SLURM: 'sacct' not found. Is SLURM installed and on PATH? Showing states saved 3m ago.
```

Use `--no-refresh` to skip SLURM, e.g. on a laptop. `collections list` and `collections export` use saved states (`export --refresh` refreshes first). `slurmkit collections refresh` updates the saved states explicitly and exits with status 1 if SLURM returned an error.

Each attempt records the cluster it was submitted on (`slurm.cluster_name`). A refresh only queries attempts from the current cluster, so a collection shared between clusters keeps the other cluster's states.

## Commands

### List

```bash
slurmkit collections list
slurmkit collections list --json
```

### Status and details

```bash
slurmkit status lr-sweep/v1
slurmkit collections show lr-sweep/v1
slurmkit collections show lr-sweep/v1 --state failed
slurmkit collections show lr-sweep/v1 --json
```

`--state` takes `all`, `pending`, `running`, `completed`, `failed`, `unknown` or `not_submitted`. In `--json` output, each job's `effective_raw_state` holds the `sacct` rows behind its state.

### Analyze outcomes by parameter

```bash
slurmkit collections analyze lr-sweep/v1
slurmkit collections analyze lr-sweep/v1 --param lr --param bs
slurmkit collections analyze lr-sweep/v1 --min-support 5 --top-k 20 --json
```

Shows, for each parameter value, how many jobs completed and failed, and highlights the riskiest and most stable values.

### Export

```bash
slurmkit collections export lr-sweep/v1 -o runs.csv
slurmkit collections export lr-sweep/v1 --format json
slurmkit collections export exp1 --metrics 'results/{job_name}/metrics.json' -o runs.tsv -f tsv
```

One row per job with `job_name`, `job_id`, `attempt`, `state`, `raw_state`, `runtime_s`, `submitted_at` / `started_at` / `completed_at`, `output_path`, `results_dir`, `tags`, `param.<name>` and `metric.<name>`. Metrics come from the collection's `metrics` file (Python collections), `--metrics`, or config `export.metrics_path`. JSON or YAML metrics files are read; nested keys are joined with dots. `--attempt-mode primary` exports each job's first attempt instead of its latest.

```python
import pandas as pd

df = pd.read_csv("runs.csv")
df[df.state == "completed"].groupby("param.lr")["metric.val_acc"].mean()
```

### Refresh

```bash
slurmkit collections refresh lr-sweep/v1
slurmkit collections refresh --all
```

### Cancel active jobs

```bash
slurmkit collections cancel lr-sweep/v1 --dry-run
slurmkit collections cancel lr-sweep/v1 -y
```

`--dry-run` lists the jobs that would be cancelled and writes nothing.

### Delete a collection

```bash
slurmkit collections delete lr-sweep/v1 -y
```

Removes the tracking file only. Job scripts, logs and results are kept.

Without a terminal, `cancel` and `delete` refuse to run unless `-y` is given. Their confirmations default to No.

## Workflow

```bash
slurmkit plan experiments/lr-sweep/collection.py
slurmkit submit experiments/lr-sweep/collection.py
slurmkit status lr-sweep/v1
slurmkit collections show lr-sweep/v1 --state failed
slurmkit resubmit lr-sweep/v1 --filter failed
slurmkit collections export lr-sweep/v1 -o runs.csv
```

## Concurrency

Several slurmkit processes can work on the same collection at once (for example `notify` calls from finishing jobs while you run `status`). Every read-modify-write of a collection holds a per-collection lock under `.slurmkit/locks/collections/`, and files are replaced atomically. `submit` and `resubmit` append each job ID to their own journal file under `.slurmkit/journal/<collection>/` (flushed to disk, and locked while the process runs) as soon as `sbatch` returns it, and update the collection file in small batches. If the process is interrupted or killed, the next slurmkit command reads the journal, so no submitted job is lost or submitted twice; a journal is removed once its entries are saved and its writer has exited. If the journal cannot be written (e.g. a full disk), slurmkit warns and keeps the IDs in memory until the next save. `collections delete` removes the collection's journals too.

## File format

Collections use schema version 2. An abbreviated example:

```yaml
version: 2
name: lr-sweep/v1
description: "Learning rate x batch size, 3 seeds"
created_at: "2026-03-15T10:30:00-05:00"
updated_at: "2026-03-15T14:00:00-05:00"

generation:
  spec_path: experiments/lr-sweep/collection.py
  job_subdir: lr-sweep/v1
  scripts_dir: /project/.jobs/lr-sweep/v1/job_scripts
  logs_dir: /project/.jobs/lr-sweep/v1/logs

notifications: {}

jobs:
  - job_name: lr0.01_bs64_s0
    parameters: {lr: 0.01, bs: 64, seed: 0}
    results_dir: results/lr-sweep/v1/lr0.01_bs64_s0
    done_path: results/lr-sweep/v1/lr0.01_bs64_s0/final_summary.json
    metrics_path: results/lr-sweep/v1/lr0.01_bs64_s0/metrics.json
    attempts:
      - kind: primary
        job_id: "123457"
        state: TIMEOUT
        cluster: cluster-a
        submitted_at: "2026-03-15T10:35:00-05:00"
        started_at: "2026-03-15T10:36:12-05:00"
        completed_at: "2026-03-15T14:36:12-05:00"
        script_path: /project/.jobs/lr-sweep/v1/job_scripts/lr0.01_bs64_s0.job
        output_path: /project/.jobs/lr-sweep/v1/logs/lr0.01_bs64_s0.123457.out
        raw_state:
          resolution: {canonical_state: TIMEOUT, rule: ..., used_row: parent}
      - kind: resubmission
        job_id: "123500"
        state: RUNNING
        submission_group: resubmit_20260315_141500
        regenerated: true
        extra_params: {resume: "true"}
```

Older collection files (`.job-collections/`, schema version 1) are upgraded by `slurmkit migrate`.
