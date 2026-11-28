# Getting started

This page takes one small sweep from an empty project to a table of results: define it, try one run, submit it, find and fix a failure, resubmit, and collect the metrics. Every output below is from a real run of these commands on a SLURM cluster (Yale's Misha); only the project path (shortened to `~/my-project`) and the account name are changed. The project, bug included, is in the repository as [`examples/demo_project`](https://github.com/Awni00/slurmkit/tree/main/examples/demo_project).

## Install

On the cluster's login node, in the environment your jobs will use:

```bash
pip install slurmkit
```

Jobs import `slurmkit` to report their results, so it must be installed where they run. slurmkit needs Python 3.10 or later and nothing outside the standard library (`tomli` on 3.10). `pip install "slurmkit[pandas]"` adds pandas, for `.frame()`.

## Set up a project

Run `init` once, in your project's root folder:

```bash
slurmkit init --account my-lab --partition day
```

```text
Created ~/my-project/.slurmkit/config.toml
Next: slurmkit new experiments/first/collection.py
```

`.slurmkit/config.toml` holds the defaults every job starts from (here the account and partition) and, commented out, the other settings. Commit it. slurmkit keeps its state and logs under `.slurmkit/state` and `.slurmkit/logs`, which `init` adds to `.slurmkit/.gitignore`.

!!! note "Clusters with a file quota on `$HOME`"
    State and logs are many small files. If your project lives under `$HOME` on a cluster that limits the number of files there, `init` warns you: set `state_dir` and `log_dir` under `[paths]` in the config to project or scratch space. See [Configuration](configuration.md).

## Define a collection

A *collection* is a named set of *runs*. Each run has an id and a dict of params. You define the collection in a Python file next to your code. `new` writes a starter file:

```bash
slurmkit new experiments/lr-sweep/collection.py
```

```text
Wrote experiments/lr-sweep/collection.py
Next: edit it, then slurmkit submit experiments/lr-sweep/collection.py --dry-run
```

Edited, it compares two optimizers at two learning rates, with two seeds each:

```python
# experiments/lr-sweep/collection.py
"""lr-sweep: SGD vs Adam over two learning rates, two seeds each."""

from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="lr-sweep",
    # Jobs start in the project root. Params are appended as flags:
    #   python experiments/lr-sweep/train.py --optimizer sgd --lr 0.001 --seed 0
    command=["python", "experiments/lr-sweep/train.py"],
    resources=Resources(time="01:00:00", mem="8G", cpus=4),
    setup=[
        # "module load miniconda",
        # "conda activate myenv",
    ],
    results="results/{collection}/{run}",   # SLURMKIT_RESULTS_DIR in the job
    done="final.json",                      # written by slurmkit.job().done(...)
    metrics="metrics.json",                 # written by slurmkit.job().log_metrics(...)
    runs=[
        Run(f"{p['optimizer']}-lr{p['lr']:g}-s{p['seed']}", p)
        for p in grid(optimizer=["sgd", "adam"], lr=[1e-3, 1e-2], seed=range(2))
    ],
)
```

- `grid(...)` yields every combination of the values as a dict; there are 8 here. Each `Run` gets an id (`sgd-lr0.001-s0`, …) that stays the same as long as its params do.
- `command` is run once per run, with the run's params appended as flags: `--optimizer sgd --lr 0.001 --seed 0`.
- `resources` become `sbatch` options, on top of the config's defaults. A single `Run` can override them.
- `setup` lines run before the command, in the same shell: load modules, activate an environment.
- `results` is a folder per run. The job gets its path as `SLURMKIT_RESULTS_DIR`.
- `done` is a file in that folder that means "this run succeeded". With it, a job that exits 0 without writing the file counts as failed (`no_result`). Without it, exit code 0 is success.
- `metrics` is a JSON file in that folder whose values `show` and `results` list.

[Defining a collection](defining-collections.md) covers every field.

## Report from the job

The script reads its arguments as usual and reports through `slurmkit.job()`:

```python
# experiments/lr-sweep/train.py
"""A toy training script: fit w in y = 3x by gradient descent."""

import argparse
import random

import slurmkit

parser = argparse.ArgumentParser()
parser.add_argument("--optimizer", choices=["sgd", "adam"], required=True)
parser.add_argument("--lr", type=float, required=True)
parser.add_argument("--seed", type=int, default=0)
parser.add_argument("--steps", type=int, default=2000)
args = parser.parse_args()

job = slurmkit.job()  # this run's results folder, attempt number and helpers
random.seed(args.seed)
w = m = v = 0.0
for step in range(args.steps):
    x = random.uniform(-1, 1)
    grad = 2 * (w - 3) * x * x
    if args.optimizer == "sgd":
        w -= args.lr * grad
    else:
        m = 0.9 * m + 0.1 * grad
        v = 0.999 * v + 0.001 * grad * grad
        w -= args.lr * m / (v ** 0.5 + eps)

loss = (w - 3) ** 2
print(f"step {args.steps}: w={w:.4f} loss={loss:.6f}")
job.log_metrics(loss=round(loss, 6), w=round(w, 4))
job.done(loss=loss)  # final.json in the results folder: this run succeeded
```

`log_metrics` writes `metrics.json` and `done` writes `final.json`, both in the run's results folder. The Adam branch has a bug (`eps` is never defined); we will find it below.

Outside a job, `slurmkit.job()` still works: the results folder is the current directory, so you can run the script by hand.

## Try one run

`slurmkit run` runs one run here, in the foreground, through the same wrapper a job uses. It records nothing, and results go to a scratch folder that is deleted afterwards (`--keep` keeps it, `--real-results` writes to the run's real folder):

```bash
slurmkit run experiments/lr-sweep/collection.py sgd-lr0.01-s0
```

```text
=== slurmkit lr-sweep run=sgd-lr0.01-s0 attempt=1 restart=0 job=local_0 node=login2 start=2026-11-28T18:05:26
step 2000: w=3.0000 loss=0.000000
=== slurmkit exit=0 end=2026-11-28T18:05:27
```

Use it for quick checks only: on a login node, anything heavier belongs in a job.

## Submit

`--dry-run` shows what would be submitted and records nothing:

```bash
slurmkit submit experiments/lr-sweep/collection.py --dry-run
```

```text
lr-sweep  (8 runs)
  would submit 8  (8 new) in 1 array(s):
    --account=my-lab --partition=day --time=01:00:00 --cpus-per-task=4 --mem=8G  ×8  sgd-lr0.001-s0, sgd-lr0.001-s1, sgd-lr0.01-s0, sgd-lr0.01-s1, … (8)
```

Runs with the same resources go into one job array. Then submit for real:

```bash
slurmkit submit experiments/lr-sweep/collection.py
```

```text
lr-sweep  (8 runs)
  submit 8  (8 new) in 1 array(s):
    --account=my-lab --partition=day --time=01:00:00 --cpus-per-task=4 --mem=8G  ×8  sgd-lr0.001-s0, sgd-lr0.001-s1, sgd-lr0.01-s0, sgd-lr0.01-s1, … (8)
  submitted array 4024916: 8 run(s)
  submitted 8 run(s)
```

`submit` only submits runs that were never submitted, so running it again once the jobs have ended does nothing:

```text
lr-sweep  (8 runs)
  nothing to submit
  skip 8 completed: sgd-lr0.001-s0, sgd-lr0.001-s1, sgd-lr0.01-s0, sgd-lr0.01-s1, adam-lr0.001-s0, … (8)
```

Add a value to the grid and run it again: only the new runs are submitted.

## Watch

`status` gives one line per collection, or a summary of one:

```bash
slurmkit status lr-sweep
```

```text
lr-sweep  (experiments/lr-sweep/collection.py)
  8 runs: 8 pending
```

`show` gives one row per run, with the metrics of runs that finished:

```bash
slurmkit show lr-sweep
```

```text
run              status  att  job        time  exit  loss    w
sgd-lr0.001-s0   ok      1    4024916_0  1s    0     0.6067  2.221
sgd-lr0.001-s1   ok      1    4024916_1  9s    0     0.6246  2.21
sgd-lr0.01-s0    ok      1    4024916_2  9s    0     0       3
sgd-lr0.01-s1    ok      1    4024916_3  9s    0     0       3
adam-lr0.001-s0  error   1    4024916_4  1s    1
adam-lr0.001-s1  error   1    4024916_5  1s    1
adam-lr0.01-s0   error   1    4024916_6  1s    1
adam-lr0.01-s1   error   1    4024916_7  1s    1
```

Every run has one status. The most common:

| Status | Meaning |
|---|---|
| `new`, `pending`, `running` | not submitted yet, queued, running |
| `ok` | finished, and wrote its `done` file if the collection has one |
| `error` | the command exited with a non-zero code |
| `no_result` | the command exited 0 but did not write its `done` file |
| `setup` | a `setup` line failed, so the command never started |
| `timeout`, `oom` | hit the time limit, ran out of memory |
| `cancelled`, `preempted`, `node_fail` | stopped by a person, by a higher-priority job, by a node failure |

`show --status failed` lists only the failed runs. [Tracking and resubmitting](tracking.md) has the full list.

## Fix a failure and resubmit

`logs` prints the log of a run's latest attempt:

```bash
slurmkit logs lr-sweep adam-lr0.001-s0 --tail 6
```

```text
Traceback (most recent call last):
  File "~/my-project/experiments/lr-sweep/train.py", line 26, in <module>
    w -= args.lr * m / (v ** 0.5 + eps)
                                   ^^^
NameError: name 'eps' is not defined
=== slurmkit exit=1 end=2026-11-28T18:06:05
```

Define `eps = 1e-8` in `train.py`, then submit a new attempt of every failed run:

```bash
slurmkit resubmit lr-sweep --status failed
```

```text
lr-sweep  (8 runs)
  resubmit 4  (4 error) in 1 array(s):
    --account=my-lab --partition=day --time=01:00:00 --cpus-per-task=4 --mem=8G  ×4  adam-lr0.001-s0, adam-lr0.001-s1, adam-lr0.01-s0, adam-lr0.01-s1
  submitted array 4024949: 4 run(s)
  resubmitted 4 run(s)
```

Once they finish, all 8 runs are `ok`, and the Adam runs are on attempt 2:

```text
run              status  att  job        time  exit  loss    w
sgd-lr0.001-s0   ok      1    4024916_0  1s    0     0.6067  2.221
sgd-lr0.001-s1   ok      1    4024916_1  9s    0     0.6246  2.21
sgd-lr0.01-s0    ok      1    4024916_2  9s    0     0       3
sgd-lr0.01-s1    ok      1    4024916_3  9s    0     0       3
adam-lr0.001-s0  ok      2    4024949_0  0s    0     1.026   1.987
adam-lr0.001-s1  ok      2    4024949_1  0s    0     1.086   1.958
adam-lr0.01-s0   ok      2    4024949_2  0s    0     0       3
adam-lr0.01-s1   ok      2    4024949_3  0s    0     0       3
```

`resubmit` selects runs with `--status`, `--runs` or `--changed` (runs whose definition changed since they were submitted), and these combine. `--set mem=16G time=02:00:00` gives the new attempts other resources. Nothing is ever resubmitted automatically. For decisions that depend on each run, such as "1.5 times the memory it last had", see [Scripting](scripting.md).

## Collect the results

`results` writes one row per run: params, status, timing, paths and metrics.

```bash
slurmkit results lr-sweep -o runs.csv
```

```text
Wrote 8 rows to runs.csv
```

The columns are `collection, run, status, slurm_state, exit_code, attempt, restart, job_id, start, end, runtime_s, changed, results, log`, then one `param.*` column per param and one `metric.*` column per metric. `-o runs.json` (or `--format json`) writes JSON instead.

In Python, the same rows are a pandas DataFrame indexed by run:

```python
import slurmkit

df = slurmkit.load("lr-sweep").frame()
df.groupby(["param.optimizer", "param.lr"])["metric.loss"].mean()
```

## Next

- [Defining a collection](defining-collections.md): every field, flag styles, per-run resources, checkpoints and signals.
- [Tracking and resubmitting](tracking.md): statuses, `--changed`, `cancel`, and where state lives.
- [Scripting](scripting.md): retries that depend on each run's last attempt or its log.
- [Notifications](notifications.md): a message on Slack, Discord or anywhere else when a submission's jobs end.
