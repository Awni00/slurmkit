# CLI reference

```
slurmkit [--version] COMMAND ...
```

| Command | What it does |
|---|---|
| `init` | create `.slurmkit/config.toml` |
| `new` | write a starter `collection.py` |
| `submit` | submit runs that were never submitted |
| `resubmit` | submit new attempts of selected runs |
| `run` | run one run here, in the foreground |
| `status` | one line per collection, or a summary of one |
| `show` | one row per run |
| `logs` | a run's log |
| `results` | params, status and metrics as CSV or JSON |
| `cancel` | cancel queued and running runs |
| `notify` | list routes, send a test message, or send a summary now |
| `doctor` | check the cluster and project |

## Common to every command

- **`TARGET`** is a collection's name or the path of its definition file. Use `PATH:NAME` when the file defines several collections. A name is found through the definition file recorded at its last submission, so a collection that was never submitted needs its path.
- **`--runs`** and **`--status`** take several values, separated by spaces or commas: `--runs a b` or `--runs a,b`.
- **`--json`** prints machine-readable output instead of text.
- **`--no-color`** turns off colour (also off when the output is not a terminal, or `NO_COLOR` is set).
- **Errors** are one line on stderr, starting `slurmkit: error:`. Exit codes: 0 success, 1 an error, 2 a usage error (an unknown option or a missing argument).
- Commands run from anywhere in the project: slurmkit walks up to the nearest `.slurmkit/`.

## Commands

### `init`

Create `.slurmkit/config.toml` (and `.slurmkit/.gitignore`) in the project root. Never prompts. See [Configuration](configuration.md).

```
slurmkit init [--account ACCOUNT] [--partition PARTITION] [--state-dir STATE_DIR] [--log-dir LOG_DIR] [--force] [path]
```

| Argument | Meaning |
|---|---|
| `PATH` | project folder (default: here) |
| `--account ACCOUNT` | SLURM account for every job |
| `--partition PARTITION` | default partition |
| `--state-dir STATE_DIR` | where facts live (default .slurmkit/state) |
| `--log-dir LOG_DIR` | where logs live (default .slurmkit/logs) |
| `--force` | overwrite an existing config |

### `new`

Write a starter `collection.py`. Its command points at `train.py` in the same folder, relative to the project root. See [Defining a collection](defining-collections.md).

```
slurmkit new [--name NAME] [--force] path
```

| Argument | Meaning |
|---|---|
| `PATH` | file (…/collection.py) or folder |
| `--name NAME` | collection name (default: the folder name) |
| `--force` | overwrite an existing file |

### `submit`

Submit every run that was never submitted, as job arrays (one per set of identical resources), plus a finalizer when a notification route is set. Runs already submitted are skipped, so `submit` is safe to rerun after adding runs.

```
slurmkit submit [--runs RUNS [RUNS ...]] [--dry-run] target
```

| Argument | Meaning |
|---|---|
| `TARGET` | definition file (or collection name) |
| `--runs RUNS ...` | only these runs (comma or space separated) |
| `--dry-run` | show the arrays, submit nothing, record nothing |

### `resubmit`

Submit a new attempt of the runs that match every selector given (`--runs`, `--status`, `--changed`; at least one). Active runs are skipped. See [Tracking and resubmitting](tracking.md#resubmitting).

```
slurmkit resubmit [--runs RUNS [RUNS ...]] [--status STATUS [STATUS ...]] [--changed] [--set KEY=VALUE [KEY=VALUE ...]] [--resume] [--dry-run] target
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `--runs RUNS ...` | these runs |
| `--status STATUS ...` | runs with these statuses: timeout, oom, error, no_result, setup, cancelled, preempted, node_fail, ok, or failed (any of them but ok) |
| `--changed` | runs whose definition changed since their last submission |
| `--set KEY=VALUE ...` | resources for the new attempts, e.g. mem=64G time=08:00:00 |
| `--resume` | mark the new attempts as resuming (slurmkit.job().resuming) |
| `--dry-run` | show the arrays, submit nothing, record nothing |

### `run`

Run one run here, in the foreground, through the same wrapper a job uses, for debugging. Records nothing; results go to a scratch folder that is deleted afterwards. Exits with the run's exit code.

```
slurmkit run [--real-results] [--keep] target run
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `RUN` | the run's id |
| `--real-results` | write to the run's real results folder |
| `--keep` | keep the scratch folder |

### `status`

Without a target: one line per collection with state. With one: the counts by status, the failed runs, the `resubmit` command for them, and warnings (changed runs, moved `HEAD`, failed notifications).

```
slurmkit status [target]
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |

### `show`

One row per run: status, attempt, job id, runtime, exit code and the first metrics. A `*` marks runs whose definition changed.

```
slurmkit show [--status STATUS [STATUS ...]] [--runs RUNS [RUNS ...]] [--params] [--metrics N] target
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `--status STATUS ...` | only these statuses (ok, failed, active, running, timeout, …) |
| `--runs RUNS ...` | only these runs |
| `--params` | add a column per param |
| `--metrics N` | metric columns to show (default 4) |

### `logs`

Print a run's log: the latest attempt's, or `--attempt N`'s. On SLURM, the scheduler's own messages for the task follow.

```
slurmkit logs [--attempt N] [-n N] [--path] target run
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `RUN` | the run's id |
| `--attempt N` | this attempt's log (default: the latest) |
| `-n N`, `--tail N` | last N lines |
| `--path` | print the log's path only |

### `results`

One row per run: `collection, run, status, slurm_state, exit_code, attempt, restart, job_id, start, end, runtime_s, changed, results, log`, then `param.*` and `metric.*`. Printed, or written with `-o`.

```
slurmkit results [-o OUTPUT] [--format {csv,json}] [--no-metrics] target
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `-o OUTPUT`, `--output OUTPUT` | write to a file (format from its extension) |
| `--format {csv,json}` | output format (default: from -o's extension, else csv) |
| `--no-metrics` | leave out the metric.* columns |

### `cancel`

Cancel queued and running runs (all of them, or `--runs`). Asks for confirmation in a terminal. Finalizers are left to send their summaries.

```
slurmkit cancel [--runs RUNS [RUNS ...]] [-y] target
```

| Argument | Meaning |
|---|---|
| `TARGET` | collection name, or its definition file (PATH or PATH:NAME) |
| `--runs RUNS ...` | only these runs |
| `-y`, `--yes` | do not ask for confirmation |

### `notify`

`routes` lists the notification routes and where each is configured; `test` sends a test message; `final NAME` sends a summary of the whole collection now. See [Notifications](notifications.md).

```
slurmkit notify [--route ROUTE] {routes,test,final} [target]
```

| Argument | Meaning |
|---|---|
| `{routes,test,final}` | routes: list them; test: send a test message; final: send a collection's summary now |
| `TARGET` | for final: collection name, or its definition file (PATH or PATH:NAME) |
| `--route ROUTE` | for test: only this route |

### `doctor`

Check this cluster and project against slurmkit's assumptions; `--job` also submits a small test job. See [Configuration and clusters](configuration.md#checking-a-cluster-slurmkit-doctor).

```
slurmkit doctor [--job] [--timeout TIMEOUT]
```

| Argument | Meaning |
|---|---|
| `--job` | also submit a small test job and check what it records |
| `--timeout TIMEOUT` | seconds to wait for the test job (default 600) |
