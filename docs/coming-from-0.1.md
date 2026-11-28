# Coming from 0.1

slurmkit 1.0 is a rewrite. It keeps the idea (a collection of runs that you submit, track and resubmit) and changes almost everything else: collections are defined in Python, state is a folder of write-once files instead of one YAML file per collection, and the tool has no required dependencies. There is no migration: 1.0 does not read 0.1's `.slurmkit/collections/*.yaml`. Finish or abandon running 0.1 collections first, or keep a project on 0.1 with `pip install "slurmkit<0.2"` until you port it.

## Concepts

| 0.1 | 1.0 |
|---|---|
| YAML job spec + Jinja template, `generate` writes one script per job | a `collection.py` with a `Collection` (command, resources, runs); no per-run scripts ([Defining a collection](defining-collections.md)) |
| `.slurmkit/config.yaml` | `.slurmkit/config.toml` with `[defaults]`, `[paths]`, `[submit]`, `[[notify.routes]]` ([Configuration](configuration.md)) |
| `.slurmkit/collections/<name>.yaml`, locked and rewritten | `.slurmkit/state/<name>/`: small files, each written once ([Tracking](tracking.md#where-state-lives)) |
| `.jobs/<name>/job_scripts`, `.jobs/<name>/logs` | `.slurmkit/scripts/`, `.slurmkit/logs/<name>/<run>/a<attempt>.log` |
| one `sbatch` per job | one job array per set of runs with the same resources |
| states `completed`, `failed`, `pending`, … plus the raw state | one status word per run: `ok`, `timeout`, `oom`, `error`, `no_result`, … ([Statuses](tracking.md#statuses)) |
| primary job and resubmission attempts | attempts numbered 1, 2, 3, …; requeues are restarts of the same attempt |
| output files found by pattern | each attempt's log at a known path |
| results read from wherever the script wrote them | a `results` folder per run, `done` and `metrics` files written with `slurmkit.job()` |

## Commands

| 0.1 | 1.0 |
|---|---|
| `slurmkit init` (interactive) | `slurmkit init --account A --partition P` (never prompts) |
| `slurmkit spec-template`, `generate SPEC --into NAME` | `slurmkit new PATH`, then edit the file |
| `slurmkit submit NAME` | `slurmkit submit PATH` (or `NAME` once submitted); safe to rerun |
| `slurmkit status NAME` | `slurmkit status NAME` |
| `slurmkit collections list` | `slurmkit status` |
| `slurmkit collections show NAME` | `slurmkit show NAME` |
| `slurmkit collections analyze NAME` | `slurmkit results NAME`, or `slurmkit.load(NAME).frame()` and pandas |
| `slurmkit collections refresh NAME` | not needed: every command asks SLURM |
| `slurmkit collections cancel NAME` | `slurmkit cancel NAME` |
| `slurmkit collections delete NAME` | delete `.slurmkit/state/NAME` (and its logs) yourself |
| `slurmkit resubmit NAME --filter failed` | `slurmkit resubmit NAME --status failed` |
| `slurmkit resubmit --job-id ID` | `slurmkit resubmit NAME --runs RUN` |
| `--extra-params resume=true` | `--resume` (`slurmkit.job().resuming` in the job); other params change in the definition, then `--changed` |
| (none) | `slurmkit run PATH RUN`, `slurmkit logs NAME RUN`, `slurmkit doctor` |
| `slurmkit notify job`, `notify collection-final`, a `trap` in the template | automatic: one summary per submission, sent by a finalizer job ([Notifications](notifications.md)) |
| `slurmkit sync` | not in 1.0: commit `slurmkit results NAME -o ...` per cluster |
| `slurmkit clean outputs`, `clean wandb` | not in 1.0 |
| `slurmkit migrate` | not in 1.0 |
| `slurmkit install-skill` | `npx skills add Awni00/slurmkit --skill slurmkit` (the skill is in `skills/slurmkit/`) |
| the interactive command picker, Rich tables | plain text with colour, and `--json` on every command |

## Notifications

- One event: a submission's summary, sent once its runs have ended. 0.1's per-job messages and its "collection failed" and "collection completed" events are gone; a script over `slurmkit.load(...)` can send any message you like ([Scripting](scripting.md#scripts-that-watch)).
- Route types are `slack`, `discord`, `webhook` and `command`. Email goes through a `command` route (`mail -s "$SLURMKIT_SUBJECT" you@example.org`); AI summaries through your own command.
- Personal routes go in `~/.config/slurmkit/config.toml`, and a URL can come from an environment variable (`url_env`).

## Porting a collection

A 0.1 spec with a grid of parameters and a template that runs `python train.py --lr {{ lr }} ...` becomes:

```python
from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="exp1",
    command=["python", "train.py"],                  # params appended as --flags
    resources=Resources(partition="gpu", time="24:00:00", mem="16G", gpus="1"),
    setup=["module load miniconda", "conda activate research"],   # the template's setup lines
    runs=[Run(f"lr{p['lr']:g}-s{p['seed']}", p) for p in grid(lr=[1e-3, 1e-2], seed=range(3))],
)
```

- The template's `#SBATCH` lines become `resources` (anything else goes in `extra`).
- Its setup lines become `setup`.
- Its command becomes `command`. If the flags are not `--name value`, use a format string (`"python train.py lr={lr}"`) or `flags="hydra"`.
- Python logic that computed params or resources per job becomes ordinary Python building the `runs` list, with `Run(..., resources=...)` per run.
- Add `done` and `metrics` if the script can write them, to get `no_result` detection and metrics in `show` and `results`.
