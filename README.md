![slurmkit header](https://raw.githubusercontent.com/Awni00/slurmkit/main/docs/assets/slurmkit-header-landscape.png)

<p align="center">
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/tests.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/tests.yml/badge.svg" alt="Unit Tests"></a>
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/docs.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/docs.yml/badge.svg" alt="Docs"></a>
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/publish.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/publish.yml/badge.svg" alt="Publish"></a>
  <a href="https://pypi.org/project/slurmkit/"><img src="https://img.shields.io/pypi/v/slurmkit" alt="PyPI version"></a>
  <!-- <img src="https://img.shields.io/pypi/pyversions/slurmkit" alt="PyPI - Python Version"> -->
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
</p>

<p align="center">
  <a href="#installation">Install</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#features">Features</a> •
  <a href="https://awni00.github.io/slurmkit">Docs</a> •
  <a href="https://deepwiki.com/Awni00/slurmkit">DeepWiki</a>
</p>

---

<!-- # slurmkit -->

**slurmkit** defines, submits and tracks SLURM experiments. A *collection* is a set of runs (a sweep, an ablation, a batch of evaluations): you describe it once, in a Python file or a YAML spec, and slurmkit writes the job scripts, submits them, keeps every attempt's state, and tells you what finished, what failed and why.

- **Define** a sweep in a `collection.py` next to your code, or a YAML spec.
- **Plan and submit**: re-running is safe, and only runs that are new get submitted.
- **Track** state from `sacct`/`squeue`, including the real cause of a failure (TIMEOUT, OUT_OF_MEMORY, NODE_FAIL).
- **Resubmit** by state, with extra parameters (e.g. `resume=true`).
- **Export** params, states, runtimes and your metrics to CSV/JSON for pandas.
- **Notify** Slack, Discord, email or a webhook when jobs fail or a collection finishes.

## Installation

```bash
pip install slurmkit
# or the latest from GitHub
pip install git+https://github.com/Awni00/slurmkit.git
```

Python 3.10+. Optional: `pip install "slurmkit[wandb]"` for `slurmkit clean wandb`.

## Quick start

```bash
cd your-project
slurmkit init --yes                                   # creates .slurmkit/config.yaml
slurmkit spec-template --python -o experiments/lr-sweep/collection.py
```

Edit the collection file:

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
    done_when="final_summary.json",   # runs that wrote this are skipped
    metrics="metrics.json",           # read by `collections export`
    runs=[
        Run(f"lr{lr}_bs{bs}_s{seed}", {"lr": lr, "bs": bs, "seed": seed})
        for lr, bs, seed in grid([1e-3, 1e-2], [32, 64], range(3))
    ],
)
```

Then:

```bash
slurmkit plan experiments/lr-sweep/collection.py      # what would change (read-only)
slurmkit submit experiments/lr-sweep/collection.py    # write scripts for new runs, submit them
slurmkit status lr-sweep/v1                           # progress summary
slurmkit collections show lr-sweep/v1 --state failed  # per-job table
slurmkit resubmit lr-sweep/v1 --filter timeout --extra-params resume=true
slurmkit collections export lr-sweep/v1 -o runs.csv   # params, states, runtimes, metrics
```

Add a value to the grid and run `submit` again: only the new runs are submitted. See [Python Collections](docs/python-collections.md).

### YAML specs

The same sweep as a YAML spec plus a Jinja template still works:

```bash
slurmkit spec-template -o experiments/exp1/job_spec.yaml
slurmkit generate experiments/exp1/job_spec.yaml --into exp1
slurmkit submit exp1
```

Generating again into the same collection skips parameter combinations that are already there. See [Job Generation](docs/job-generation.md).

## Commands

| Command | What it does |
|---|---|
| `slurmkit init [--yes]` | Create `.slurmkit/config.yaml` |
| `slurmkit spec-template [--python]` | Write a starter YAML spec or `collection.py` |
| `slurmkit plan <collection.py\|spec>` | Show what generate/submit would change |
| `slurmkit generate <collection.py\|spec>` | Write job scripts and track them |
| `slurmkit submit <collection\|collection.py>` | Submit runs that were never submitted |
| `slurmkit status <collection>` | Progress summary (refreshes from SLURM) |
| `slurmkit resubmit <collection> --filter STATE` | Resubmit by state: failed, timeout, oom, preempted, ... |
| `slurmkit collections list\|show\|analyze\|export\|refresh\|cancel\|delete` | Inspect and manage collections |
| `slurmkit notify job\|collection-final\|test` | Send notifications |
| `slurmkit sync [--push]` | Share job states across clusters through git |
| `slurmkit clean outputs\|wandb` | Delete logs/runs of jobs that failed quickly |

Every command has `--help`. Commands that take a collection name also accept its `collection.py`. `status`, `show` and `analyze` take `--no-refresh` to skip SLURM, and `--json` for scripts. Run `slurmkit` alone for an interactive command picker.

## Concepts

- **Collection**: a named set of jobs, stored in `.slurmkit/collections/<name>.yaml`. Names can be nested (`lr-sweep/v1`).
- **Run / job**: one entry of the collection; it maps to one SLURM job script.
- **Attempt**: each submission of a job. Resubmitting adds an attempt, so the history is kept.
- **State**: `pending`, `running`, `completed`, `failed`, `unknown` or `not_submitted`, plus the raw SLURM state (e.g. `TIMEOUT`).

Job scripts and logs live under `jobs_dir` (default `.jobs/<collection>/job_scripts` and `.../logs`).

## Configuration

`.slurmkit/config.yaml` (created by `slurmkit init`):

```yaml
jobs_dir: .jobs/
slurm_defaults:          # merged under each collection's slurm args
  partition: gpu
  time: "24:00:00"
  mem: 16G
slurm:
  command_timeout: 60    # seconds before an sbatch/sacct call is abandoned
  cluster_name: null     # tags attempts per cluster (auto-detected if empty)
export:
  metrics_path: null     # e.g. "results/{job_name}/metrics.json" for YAML collections
ui:
  mode: auto             # plain | rich | auto
notifications:
  routes:
    - name: team_slack
      type: slack
      url: "${SLACK_WEBHOOK_URL}"
      events: [job_failed, collection_failed]
```

slurmkit finds the project by walking up from the current directory to the nearest `.slurmkit/`. See [Configuration](docs/configuration.md).

## Notifications

Add `notify=True` to a Python collection (or the trap below to a template) to report failures and a final summary:

```bash
trap 'rc=$?; slurmkit notify job --job-id "$SLURM_JOB_ID" --exit-code "$rc"; slurmkit notify collection-final --job-id "$SLURM_JOB_ID" --trigger-exit-code "$rc"; exit "$rc"' EXIT
```

See [Notifications](docs/notifications.md).

## Try it without a cluster

`examples/demo_project` has a demo sweep defined both ways and a script that builds fixture collections in every state:

```bash
cd examples/demo_project
pip install -e ../..
./setup_dummy_jobs.py --include-non-terminal
slurmkit collections list
slurmkit status fixtures/mixed_30 --no-refresh
slurmkit collections analyze fixtures/mixed_30 --no-refresh
slurmkit plan experiments/hyperparameter_sweep/collection.py
```

## Documentation

[awni00.github.io/slurmkit](https://awni00.github.io/slurmkit/): [Getting Started](docs/getting-started.md) · [Python Collections](docs/python-collections.md) · [Job Generation](docs/job-generation.md) · [Collections](docs/collections.md) · [Configuration](docs/configuration.md) · [Notifications](docs/notifications.md) · [Cross-Cluster Sync](docs/sync.md) · [CLI Reference](docs/cli-reference.md)

## Development

```bash
git clone https://github.com/Awni00/slurmkit.git
cd slurmkit
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest
```

## License

MIT License. See [LICENSE](LICENSE).
