# Python Collections

A collection can be defined in a Python file that you keep in your repository. The file builds a `COLLECTION` of runs; slurmkit writes one job script per run, submits them, and tracks what happens to each.

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Run, grid

COLLECTION = Collection(
    name="lr-sweep/v1",
    description="Learning rate x batch size, 3 seeds",
    command=["python", "train.py", "--out", "{results_dir}"],
    slurm={"partition": "gpu", "time": "04:00:00", "gres": "gpu:1"},
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",
    metrics="metrics.json",
    runs=[
        Run(f"lr{lr}_bs{bs}_s{seed}", {"lr": lr, "bs": bs, "seed": seed})
        for lr, bs, seed in grid([1e-3, 1e-2], [32, 64], range(3))
    ],
)
```

```bash
slurmkit plan experiments/lr-sweep/collection.py     # what would change (read-only)
slurmkit submit experiments/lr-sweep/collection.py   # write scripts for new runs and submit them
slurmkit status lr-sweep/v1                          # progress
slurmkit collections export lr-sweep/v1 -o runs.csv  # params, states, runtimes, metrics
```

Start from a commented template with `slurmkit spec-template --python -o experiments/lr-sweep/collection.py`.

## Why Python

- **One file.** Filters, derived parameters and per-run resources are ordinary Python, so there are no `parse`/`filter`/`slurm_logic` hook files.
- **Versioned with your code.** The definition sits next to the training script and is reviewed in the same commits.
- **Idempotent.** Runs are identified by `id`. Editing the file and running `submit` again only adds runs that are new; finished and running jobs are left alone.
- **General.** Anything you can compute in Python can become a run: a grid, a list of configs read from disk, the best configs from a previous collection.

YAML specs keep working (see [Job Generation](job-generation.md)) and get the same idempotent `generate`, clash guard and export.

## The file

The file must define `COLLECTION` (or `COLLECTIONS`, a list, to define several in one file). Importing it must not have side effects: slurmkit imports it for `plan`, `generate`, `submit` and regenerated resubmits. Its own directory and the project root are on `sys.path` while it is imported, so it can import helpers that sit next to it.

### `Run`

| Field | Meaning |
|---|---|
| `id` | Stable identifier. Becomes the SLURM job name and the script filename. Letters, digits and `. _ - + =`. |
| `params` | Parameters for the run (JSON-serializable). |
| `tags` | Labels, recorded in the collection and exported. |
| `group` | Optional grouping label. |
| `metadata` | Extra JSON-serializable information kept with the job. |
| `slurm` | Per-run SLURM overrides (merged last). |

### `Collection`

| Field | Meaning |
|---|---|
| `name` | Collection id, e.g. `lr-sweep/v1`. Slashes create folders under `.slurmkit/collections/`. |
| `runs` | The runs. Ids must be unique. |
| `command` | What each job runs (see below). |
| `template` | A Jinja job template, used instead of the built-in one. Give either `command` or `template`. |
| `slurm` | SLURM arguments for every job, merged over config `slurm_defaults`. Keys use `_` or `-` (`cpus_per_task`). `True` writes a bare flag (`exclusive: True`). |
| `resources` | `f(run) -> dict` of per-run SLURM overrides. |
| `setup` | Shell lines run before the command, e.g. `module load ...`. |
| `results` | Results directory per run, relative to the project root. Placeholders: `{collection}`, `{run_id}` and any param. |
| `done_when` | File name inside the results directory (or `f(run, results_dir) -> bool`). |
| `metrics` | JSON or YAML file inside the results directory, read by `collections export`. |
| `job_subdir` | Folder under `jobs_dir` for scripts and logs. Default: the collection name. |
| `notify` | Add an EXIT trap that runs `slurmkit notify job` and `notify collection-final`. |
| `flag_style` | `"kebab"` (`--batch-size`, default) or `"snake"` (`--batch_size`). |
| `notifications` | Collection-specific notification overrides (same keys as the config). |
| `metadata` | Free-form information stored with the collection. |

SLURM arguments are merged in this order (later wins): config `slurm_defaults`, `Collection.slurm`, `resources(run)`, `Run.slurm`.

### Commands

- **List**: a command prefix; params are appended as flags. `["python", "train.py"]` with `{"batch_size": 32, "amp": True}` runs `python train.py --batch-size 32 --amp`. `False` and `None` values are left out; lists and dicts are passed as compact JSON.
- **String**: a shell command with placeholders, without flags: `"python train.py lr={lr} seed={seed}"`.
- **Callable**: `f(run)` returning a list or a string.

Placeholders are `{run_id}`, `{collection}`, `{results_dir}` and `{<param>}`, optionally with a format spec (`{lr:.3f}`). Only those names are replaced; any other braces pass through unchanged, so `${HOME}`, `awk '{print $1}'` and inline JSON work as written, and `${...}` is never touched (even `${seed}`). Write `{{name}}` for a literal `{name}`. The three built-in names are reserved and cannot be used as param names. `slurmkit plan` renders every new or changed script, so a template or command error shows up before anything is written, and warns about `{names}` that match nothing (usually typos).

### The generated job script

Jobs run from the project root. The built-in template writes the `#SBATCH` lines, `--output` into the collection's logs folder, exports `SLURMKIT_COLLECTION`, `SLURMKIT_RUN_ID` (the run's id, the same for every attempt, which is useful for resuming a checkpoint), `SLURMKIT_JOB_NAME` (e.g. `<id>.resubmit-1`) and `SLURMKIT_RESULTS_DIR`, runs `setup`, creates the results directory and runs the command. slurmkit also creates the logs folder, since SLURM does not and a job whose log folder is missing fails without a log:

```bash
#!/bin/bash
#SBATCH --job-name=lr0.001_bs64_s0
#SBATCH --partition=gpu
#SBATCH --time=04:00:00
#SBATCH --gres=gpu:1
#SBATCH --output=/project/.jobs/lr-sweep/v1/logs/lr0.001_bs64_s0.%j.out
set -o pipefail

cd /project
export SLURMKIT_COLLECTION=lr-sweep/v1
export SLURMKIT_RUN_ID=lr0.001_bs64_s0
export SLURMKIT_JOB_NAME=lr0.001_bs64_s0
export SLURMKIT_RESULTS_DIR=results/lr-sweep/v1/lr0.001_bs64_s0
mkdir -p "$SLURMKIT_RESULTS_DIR"

python train.py --out results/lr-sweep/v1/lr0.001_bs64_s0 --lr 0.001 --bs 64 --seed 0
```

With `template=`, your Jinja file receives the same context as YAML specs (`job_name`, `slurm`, `logs_dir`, `params` and each param) plus `run`, `command`, `results_dir`, `collection` and `setup`.

## Plan, submit, update

`slurmkit plan collection.py` compares the file with what is tracked:

```text
lr-sweep/v1  (experiments/lr-sweep/collection.py · 18 runs)
     6 new        lr0.1_bs32_s1, lr0.1_bs32_s2, lr0.1_bs64_s0, lr0.1_bs64_s1, ... (+2)
     1 done       lr0.1_bs32_s0 (done_when satisfied; skipped)
    12 tracked    5 completed · 3 running · 2 pending · 2 failed
  scripts    .jobs/lr-sweep/v1/job_scripts

Next: slurmkit submit experiments/lr-sweep/collection.py
```

- **new**: runs not tracked yet. `generate` writes their scripts; `submit` also submits them.
- **done**: new runs whose `done_when` file already exists (for example, run earlier by hand). Skipped unless `--include-done`.
- **tracked**: runs already in the collection, with their latest state. `submit` never resubmits these; use `slurmkit resubmit <collection> --filter failed`.
- **changed**: tracked runs whose params differ from the file. `generate --update` makes the job follow the file. A run that was never submitted gets a new script. For a submitted run, its past attempts keep their scripts and the params they ran with; `plan` then lists it as **stale**, and `slurmkit resubmit <collection> --filter stale` runs it with the new params. `plan` compares params only, not `slurm=` or `command=` changes; resubmissions always use the current file.
- **removed**: tracked runs no longer in the file. They are kept and not cancelled.

`submit collection.py` asks for confirmation (skip it with `-y`), and `--dry-run` shows what it would do.

## Results and `done_when`

When the run writes the file named by `done_when` into `$SLURMKIT_RESULTS_DIR`, slurmkit treats it as finished:

- `submit` skips it (so re-running a sweep after fixing a bug only reruns what did not finish);
- if `sacct` answers but no longer has a record of the job, `status` shows it as completed, provided the file was written after the job was submitted.

SLURM's own state remains the source of truth while it has one.

## Export

```bash
slurmkit collections export lr-sweep/v1 -o runs.csv
slurmkit collections export lr-sweep/v1 --format json
```

Each row has `job_name`, `job_id`, `state` (pending, running, completed, failed, unknown or not_submitted), `raw_state` (e.g. `TIMEOUT`), `runtime_s`, timestamps, `output_path`, `results_dir`, `tags`, one `param.<name>` column per parameter and one `metric.<name>` column per value in the run's `metrics` file (nested keys are joined with dots). In pandas:

```python
import pandas as pd

df = pd.read_csv("runs.csv")
df[df.state == "completed"].groupby("param.lr")["metric.val_acc"].agg(["mean", "std"])
```

For YAML collections, point export at the metrics file with `--metrics 'results/{job_name}/metrics.json'` or the config key `export.metrics_path`.

## Resubmitting

`slurmkit resubmit lr-sweep/v1 --filter failed` re-imports `collection.py` and renders each run's current command, with any `--extra-params` added as flags:

```bash
slurmkit resubmit lr-sweep/v1 --filter timeout --extra-params resume=true
```

## Tips

- Put shared settings in a sibling module (`common.py`) and import it from several collection files.
- Give each experiment version its own name (`lr-sweep/v2`) rather than editing a finished collection in place.
- `slurmkit status experiments/lr-sweep/collection.py` works too: any command that takes a collection name also accepts its `collection.py`.
