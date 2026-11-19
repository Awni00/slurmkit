# slurmkit

slurmkit defines, submits and tracks SLURM experiments. A *collection* is a set of runs (a sweep, an ablation, a batch of evaluations): you describe it once, in a Python file or a YAML spec, and slurmkit writes the job scripts, submits them, keeps every attempt's state, and tells you what finished, what failed and why.

- **Define** a sweep in a `collection.py` next to your code, or a YAML spec.
- **Plan and submit**: re-running is safe, and only runs that are new get submitted.
- **Track** state from `sacct`, including the real cause of a failure (`TIMEOUT`, `OUT_OF_MEMORY`, `NODE_FAIL`).
- **Resubmit** by state, with extra parameters (e.g. `resume=true`).
- **Export** params, states, runtimes and your metrics to CSV or JSON.
- **Notify** Slack, Discord, email or a webhook when jobs fail or a collection finishes.

## Install

```bash
pip install slurmkit
```

Python 3.10+. `pip install "slurmkit[wandb]"` adds W&B cleanup.

## Quick start

```bash
cd your-project
slurmkit init --yes
slurmkit spec-template --python --name lr-sweep/v1 -o experiments/lr-sweep/collection.py
```

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Run, grid

COLLECTION = Collection(
    name="lr-sweep/v1",
    command=["python", "train.py", "--out", "{results_dir}"],
    slurm={"partition": "gpu", "time": "04:00:00"},
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",
    metrics="metrics.json",
    runs=[
        Run(f"lr{lr}_s{seed}", {"lr": lr, "seed": seed})
        for lr, seed in grid([1e-3, 1e-2], range(3))
    ],
)
```

```bash
slurmkit plan experiments/lr-sweep/collection.py     # what would change (read-only)
slurmkit submit experiments/lr-sweep/collection.py   # write scripts for new runs, submit them
slurmkit status lr-sweep/v1
slurmkit resubmit lr-sweep/v1 --filter failed
slurmkit collections export lr-sweep/v1 -o runs.csv
```

[Getting Started](getting-started.md) walks through each step.

## Main commands

| Command | Purpose |
|---|---|
| `slurmkit init [--yes]` | Create `.slurmkit/config.yaml` |
| `slurmkit spec-template [--python]` | Write a starter YAML spec or `collection.py` |
| `slurmkit plan <collection.py\|spec>` | Show what `generate`/`submit` would change |
| `slurmkit generate <collection.py\|spec>` | Write job scripts and track them |
| `slurmkit submit <collection\|collection.py>` | Submit runs that were never submitted |
| `slurmkit status <collection>` | Progress summary |
| `slurmkit resubmit <collection> --filter STATE` | Resubmit by state: `failed`, `timeout`, `oom`, `preempted`, ... |
| `slurmkit collections list\|show\|analyze\|export\|refresh\|cancel\|delete` | Inspect and manage collections |
| `slurmkit notify job\|collection-final\|test` | Send notifications |
| `slurmkit sync [--push]` | Write this cluster's job states for sharing through git |
| `slurmkit clean outputs\|wandb` | Delete logs or W&B runs of jobs that failed quickly |
| `slurmkit migrate` | Upgrade old `.slurm-kit/` and `.job-collections/` state |
| `slurmkit` / `slurmkit home` | Interactive command picker |

## Project layout

```text
your-project/
├── experiments/lr-sweep/collection.py   # your collection definitions
├── .slurmkit/
│   ├── config.yaml
│   ├── collections/      # one YAML file per collection (state and history)
│   ├── sync/             # per-host snapshots from `slurmkit sync`
│   └── locks/
└── .jobs/
    └── lr-sweep/v1/
        ├── job_scripts/
        └── logs/
```

slurmkit finds the project by walking up to the nearest `.slurmkit/`, and submits jobs from that directory.

## Next steps

- [Getting Started](getting-started.md)
- [Python Collections](python-collections.md)
- [Job Generation](job-generation.md) (YAML specs)
- [Collections](collections.md)
- [Configuration](configuration.md)
- [Notifications](notifications.md)
- [Cross-Cluster Sync](sync.md)
- [CLI Reference](cli-reference.md)
- [API Reference](api/index.md)
