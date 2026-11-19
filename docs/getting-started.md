# Getting Started

This guide walks through one sweep from start to finish: define it in a `collection.py`, preview it, submit it, watch it, retry what failed, and export the results.

## Install

```bash
pip install slurmkit
# or the latest from GitHub
pip install git+https://github.com/Awni00/slurmkit.git
```

Python 3.10+. Add the `wandb` extra (`pip install "slurmkit[wandb]"`) if you want `slurmkit clean wandb`.

From a clone, for development:

```bash
git clone https://github.com/Awni00/slurmkit.git
cd slurmkit
pip install -e ".[dev]"
```

## 1. Initialize the project

From your project root:

```bash
slurmkit init --yes
```

This writes `.slurmkit/config.yaml` with default settings (without `--yes`, `init` asks a few questions on a terminal). Edit `slurm_defaults` to match your cluster, for example the default partition. See [Configuration](configuration.md).

slurmkit finds the project by walking up from the current directory to the nearest `.slurmkit/`, so you can run commands from any subdirectory. Jobs are always submitted from the project root.

## 2. Define a collection

Write a commented starter file:

```bash
slurmkit spec-template --python --name lr-sweep/v1 -o experiments/lr-sweep/collection.py
```

Edit it to describe your runs:

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Run, grid

COLLECTION = Collection(
    name="lr-sweep/v1",
    description="Learning rate x batch size, 3 seeds",
    command=["python", "train.py", "--out", "{results_dir}"],   # params are appended as --flags
    slurm={"partition": "gpu", "time": "04:00:00", "gres": "gpu:1"},
    setup=["module load miniconda", "conda activate research"],
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",   # runs that wrote this file are skipped
    metrics="metrics.json",           # read by `collections export`
    runs=[
        Run(f"lr{lr}_bs{bs}_s{seed}", {"lr": lr, "bs": bs, "seed": seed})
        for lr, bs, seed in grid([1e-3, 1e-2], [32, 64], range(3))
    ],
)
```

Each `Run` becomes one SLURM job. Its `id` is the job name and the script filename. [Python Collections](python-collections.md) describes every field.

## 3. Preview with `plan`

```bash
slurmkit plan experiments/lr-sweep/collection.py
```

`plan` is read-only. It lists runs that are **new**, already **done** (their `done_when` file exists), **tracked** (with their states), **changed** (params differ from what is tracked) and **removed** (tracked but no longer in the file). Add `--json` for machine-readable output.

## 4. Submit

```bash
slurmkit submit experiments/lr-sweep/collection.py --dry-run   # what would happen
slurmkit submit experiments/lr-sweep/collection.py             # asks for confirmation
slurmkit submit experiments/lr-sweep/collection.py -y          # no prompt
```

`submit` writes job scripts for new runs, then submits every run that was never submitted and is not done. Each job ID is journaled as soon as it is submitted, so an interrupted or killed `submit` keeps every job already submitted.

Running `submit` again is safe. Add a value to the grid and `submit` again: only the new runs are submitted.

## 5. Monitor

```bash
slurmkit status lr-sweep/v1                            # progress summary
slurmkit collections show lr-sweep/v1                  # per-job table
slurmkit collections show lr-sweep/v1 --state failed   # only failed jobs
slurmkit collections analyze lr-sweep/v1               # failure rates by parameter value
```

These commands refresh states from SLURM (`sacct`) first. If SLURM cannot be reached they print one warning and show the states saved earlier. Add `--no-refresh` to skip SLURM, and `--json` for scripts.

States are `pending`, `running`, `completed`, `failed`, `unknown` and `not_submitted`. The raw SLURM state is kept too, and the real cause wins: a job killed for running out of time shows `TIMEOUT`, not `CANCELLED`.

## 6. Retry failures

```bash
slurmkit resubmit lr-sweep/v1 --filter failed --dry-run
slurmkit resubmit lr-sweep/v1 --filter failed
slurmkit resubmit lr-sweep/v1 --filter timeout --extra-params resume=true
```

`--filter` accepts `failed` (every failure) or a specific cause such as `timeout`, `oom`, `preempted` or `node_fail`. Each resubmission adds an attempt to the job, so the history is kept. For a Python collection, scripts are re-rendered from `collection.py`, with `--extra-params` appended as flags.

## 7. Export results

```bash
slurmkit collections export lr-sweep/v1 -o runs.csv
```

Each row is one job: params (`param.*`), state, raw SLURM state, runtime, timestamps, log path, results directory and the values in the run's `metrics` file (`metric.*`). Load it with pandas or any spreadsheet tool.

## YAML specs

A collection can also be generated from a YAML spec plus a Jinja template:

```bash
slurmkit spec-template -o experiments/exp1/job_spec.yaml
slurmkit plan experiments/exp1/job_spec.yaml --into exp1
slurmkit generate experiments/exp1/job_spec.yaml --into exp1
slurmkit submit exp1
```

Generating again into the same collection skips parameter combinations that are already there. See [Job Generation](job-generation.md).

## Scripts and agents

- `--nointeractive` (before the command) never prompts; a missing argument becomes an error.
- `-y` skips confirmations. Destructive commands (`collections cancel`, `collections delete`, `clean ...`) refuse to run without `-y` when they cannot prompt.
- Errors print one `Error:` line and exit with status 2 for usage errors and 1 otherwise. Set `SLURMKIT_DEBUG=1` to see the full traceback.

```bash
slurmkit --nointeractive submit experiments/lr-sweep/collection.py -y
slurmkit status lr-sweep/v1 --json
```

## Notifications

Add `notify=True` to a Python collection to report failed jobs and a final summary to the routes configured in `.slurmkit/config.yaml`:

```bash
slurmkit notify test --dry-run
```

See [Notifications](notifications.md).

## Older projects

If a repository still uses `.slurm-kit/`, `.job-collections/` or specs with `output_dir` / `logs_dir`, run:

```bash
slurmkit migrate
```

It rewrites local state into the current layout and keeps backups under `.slurmkit/backups/`.

## Demo project

`examples/demo_project` contains a sweep defined both as a `collection.py` and as a YAML spec, plus a script that builds fixture collections in every state, so you can try the commands without a cluster:

```bash
cd examples/demo_project
pip install -e ../..
slurmkit init --yes
./setup_dummy_jobs.py --include-non-terminal
slurmkit status fixtures/mixed_30 --no-refresh
slurmkit plan experiments/hyperparameter_sweep/collection.py
./quickstart.sh     # guided walkthrough
```
