# slurmkit

**slurmkit** submits and tracks experiment sweeps on SLURM clusters. You define a *collection* of runs in a Python file next to your code; slurmkit submits them as job arrays, tells you which runs succeeded and why the others failed, resubmits the ones you choose, and collects params and metrics into one table.

```bash
pip install slurmkit
```

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="lr-sweep",
    command=["python", "experiments/lr-sweep/train.py"],    # params are appended as --flags
    resources=Resources(time="01:00:00", mem="8G", cpus=4),
    done="final.json",                                       # written by slurmkit.job().done()
    metrics="metrics.json",                                  # written by slurmkit.job().log_metrics()
    runs=[
        Run(f"{p['optimizer']}-lr{p['lr']:g}-s{p['seed']}", p)
        for p in grid(optimizer=["sgd", "adam"], lr=[1e-3, 1e-2], seed=range(2))
    ],
)
```

```bash
slurmkit submit experiments/lr-sweep/collection.py   # one array of 8 tasks
slurmkit show lr-sweep                               # status, attempt, runtime, metrics per run
slurmkit resubmit lr-sweep --status failed           # a new attempt of the failed runs
slurmkit results lr-sweep -o runs.csv                # params, status, metrics: one row per run
```

## What it does

- **Define** a sweep in a `collection.py`: runs, the command, resources, and where results go.
- **Submit** safely: rerunning `submit` only submits runs that were never submitted.
- **Track** one status per run: `ok`, `timeout`, `oom`, `error`, `no_result` (finished without writing its result), `preempted`, …
- **Resubmit** by status, by run, or because the definition changed, with new resources.
- **Script** anything smarter (more memory after an OOM, resume after a timeout) in a few lines of Python.
- **Collect** params, status and metrics into CSV, JSON or a pandas DataFrame.
- **Notify** Slack, Discord, a webhook or any shell command when a submission's jobs end.

There is no server and no database. State is a folder of small files, each written once and never edited, so several login nodes and hundreds of jobs ending at once cannot corrupt it. slurmkit needs Python 3.10+ and nothing outside the standard library.

## Where to go next

| Page | For |
|---|---|
| [Getting started](getting-started.md) | one sweep from an empty project to a results table, with real output |
| [Defining a collection](defining-collections.md) | every field, the command, resources, `done`, metrics, checkpoints |
| [Tracking and resubmitting](tracking.md) | statuses, `show`, `logs`, `resubmit`, `cancel`, changed definitions |
| [Scripting](scripting.md) | `slurmkit.load`: retries that depend on each run, results in pandas |
| [Notifications](notifications.md) | Slack, Discord, webhooks and shell commands |
| [Configuration and clusters](configuration.md) | `config.toml`, where files go, `doctor` |
| [CLI reference](cli-reference.md) | every command and option |
| [Python API](api.md) | `Collection`, `job()`, `load()` and friends |
| [Coming from 0.1](coming-from-0.1.md) | what changed, command by command |
