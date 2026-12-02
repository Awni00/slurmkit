![slurmkit header](https://raw.githubusercontent.com/Awni00/slurmkit/main/docs/assets/slurmkit-header-landscape.png)

<p align="center">
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/tests.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/tests.yml/badge.svg" alt="Unit Tests"></a>
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/docs.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/docs.yml/badge.svg" alt="Docs"></a>
  <a href="https://github.com/Awni00/slurmkit/actions/workflows/publish.yml"><img src="https://github.com/Awni00/slurmkit/actions/workflows/publish.yml/badge.svg" alt="Publish"></a>
  <a href="https://pypi.org/project/slurmkit/"><img src="https://img.shields.io/pypi/v/slurmkit" alt="PyPI version"></a>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
</p>

<p align="center">
  <a href="#install">Install</a> •
  <a href="#quick-start">Quick start</a> •
  <a href="#scripting-retries">Scripting retries</a> •
  <a href="https://awni00.github.io/slurmkit">Docs</a>
</p>

---

**slurmkit** submits and tracks experiment sweeps on SLURM clusters. You define a *collection* of runs in a Python file next to your code; slurmkit submits them as job arrays, tells you which runs succeeded and why the others failed, resubmits the ones you choose, and collects params and metrics into one table.

- **Define** a sweep in a `collection.py`: runs, the command, resources, and where results go.
- **Submit** safely: rerunning `submit` only submits runs that were never submitted.
- **Track** one status per run: `ok`, `timeout`, `oom`, `error`, `no_result` (finished without writing its result), `preempted`, …
- **Resubmit** by status, by run, or because the definition changed, with new resources.
- **Script** anything smarter (more memory after an OOM, resume after a timeout) in a few lines of Python.
- **Collect** params, status and metrics into CSV, JSON or a pandas DataFrame.
- **Notify** Slack, Discord, a webhook or any shell command when a submission's jobs end.

No server and no database: state is a folder of small files that are written once and never edited, so several login nodes and hundreds of jobs ending at once cannot corrupt it. Python 3.10+, and nothing outside the standard library (`tomli` on 3.10).

## Install

```bash
pip install slurmkit
```

Install it on the cluster, in the environment your jobs use (they import `slurmkit` to report results). `pip install "slurmkit[pandas]"` adds pandas for `.frame()`.

## Quick start

In your project, on the cluster's login node:

```bash
slurmkit init --account my-lab --partition day      # writes .slurmkit/config.toml
slurmkit new experiments/lr-sweep/collection.py     # a starter definition to edit
```

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="lr-sweep",
    command=["python", "experiments/lr-sweep/train.py"],    # params are appended as --flags
    resources=Resources(time="01:00:00", mem="8G", cpus=4),
    results="results/{collection}/{run}",                    # one folder per run
    done="final.json",                                       # the file that means "this run succeeded"
    metrics="metrics.json",
    runs=[
        Run(f"{p['optimizer']}-lr{p['lr']:g}-s{p['seed']}", p)
        for p in grid(optimizer=["sgd", "adam"], lr=[1e-3, 1e-2], seed=range(2))
    ],
)
```

The script reports through `slurmkit.job()`:

```python
import slurmkit

job = slurmkit.job()                 # results folder, attempt number, stop signals
...                                  # train
job.log_metrics(loss=loss)           # metrics.json in the run's results folder
job.done(loss=loss)                  # final.json: this run succeeded
```

Then:

```bash
slurmkit submit experiments/lr-sweep/collection.py --dry-run   # what would be submitted
slurmkit submit experiments/lr-sweep/collection.py             # one array of 8 tasks
slurmkit show lr-sweep                                         # one row per run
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

```bash
slurmkit logs lr-sweep adam-lr0.001-s0 --tail 20     # read the error, fix the bug
slurmkit resubmit lr-sweep --status failed           # a second attempt of the 4 failed runs
slurmkit results lr-sweep -o runs.csv                # params, status, metrics: one row per run
```

Add a value to the grid and run `submit` again: only the new runs are submitted. [Getting started](https://awni00.github.io/slurmkit/getting-started/) walks through this example step by step.

## Scripting retries

`resubmit` takes simple selectors (`--runs`, `--status`, `--changed`) and absolute resources (`--set mem=32G`). Anything that depends on the previous attempt is a short script:

```python
import slurmkit

c = slurmkit.load("lr-sweep")

# Out of memory: 1.5x what each run's last attempt had (8G, then 12G, then 18G).
c.submit([r for r in c.runs if r.status == "oom"], resources=lambda r: r.resources.scaled(mem=1.5))

# Timed out: resume from the checkpoint with twice the time, at most 4 attempts.
c.submit([r for r in c.runs if r.status == "timeout" and r.attempt < 4],
         resources=lambda r: r.resources.scaled(time=2), resume=True)

c.frame()   # params, status and metrics as a pandas DataFrame
```

See [Scripting](https://awni00.github.io/slurmkit/scripting/).

## Commands

| Command | What it does |
|---|---|
| `slurmkit init` | Create `.slurmkit/config.toml` (account, partition, where state and logs live) |
| `slurmkit new PATH` | Write a starter `collection.py` |
| `slurmkit submit PATH [--dry-run]` | Submit runs that were never submitted, as job arrays |
| `slurmkit run PATH RUN` | Run one run here, in the foreground (for debugging; records nothing) |
| `slurmkit status [NAME]` | One line per collection, or a summary of one |
| `slurmkit show NAME [--status ...]` | One row per run: status, attempt, job, runtime, exit code, metrics |
| `slurmkit logs NAME RUN` | The log of a run's latest attempt |
| `slurmkit resubmit NAME --status/--runs/--changed [--set ...] [--resume]` | New attempts of the selected runs |
| `slurmkit results NAME [-o runs.csv]` | Params, status and metrics as CSV or JSON |
| `slurmkit cancel NAME [--runs ...]` | Cancel queued and running runs |
| `slurmkit notify routes\|test\|final` | List routes, send a test message, or send a summary now |
| `slurmkit doctor [--job]` | Check this cluster and project against slurmkit's assumptions |

`NAME` is the collection's name or the path of its definition file. Every command takes `--json`.

## For AI agents

[`skills/slurmkit/`](https://github.com/Awni00/slurmkit/tree/main/skills/slurmkit) is a skill for coding agents (Claude Code, Codex, …): writing a `collection.py` from an experiment script, triaging failures by status, resubmitting with a script, and guardrails for shared clusters. Install it with `npx skills add Awni00/slurmkit --skill slurmkit`, or copy the folder into your agent's skills folder.

## Documentation

[awni00.github.io/slurmkit](https://awni00.github.io/slurmkit/):
[Getting started](https://awni00.github.io/slurmkit/getting-started/) ·
[Defining a collection](https://awni00.github.io/slurmkit/defining-collections/) ·
[Tracking and resubmitting](https://awni00.github.io/slurmkit/tracking/) ·
[Scripting](https://awni00.github.io/slurmkit/scripting/) ·
[Notifications](https://awni00.github.io/slurmkit/notifications/) ·
[Configuration and clusters](https://awni00.github.io/slurmkit/configuration/) ·
[CLI reference](https://awni00.github.io/slurmkit/cli-reference/) ·
[Coming from 0.1](https://awni00.github.io/slurmkit/coming-from-0.1/)

## Development

```bash
git clone https://github.com/Awni00/slurmkit.git
cd slurmkit
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest
```

## License

MIT License. See [LICENSE](https://github.com/Awni00/slurmkit/blob/main/LICENSE).
