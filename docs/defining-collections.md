# Defining a collection

A collection is defined in a Python file in your repository, usually named `collection.py` next to the code it runs. The file builds a `Collection`; importing it must have no side effects (slurmkit imports it for every command).

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="lr-sweep",
    command=["python", "experiments/lr-sweep/train.py"],     # params appended as flags
    resources=Resources(partition="gpu", time="04:00:00", gpus="h100:1", mem="32G"),
    setup=["module load miniconda", "conda activate research"],
    results="results/{collection}/{run}",                     # one folder per run
    done="final.json",                                        # the run's success file
    metrics="metrics.json",                                   # written by job.log_metrics()
    max_parallel=50,                                          # at most 50 tasks at once
    signal_before_end="10m",                                  # USR1 10 minutes before the limit
    runs=[
        Run(f"lr{lr:g}-bs{bs}-s{seed}", {"lr": lr, "batch_size": bs, "seed": seed},
            resources=Resources(mem="64G") if bs >= 256 else None)
        for lr, bs, seed in grid([1e-3, 1e-2], [64, 256], range(3))
    ],
)
```

## The file

- Name the collection `COLLECTION`, or list several in `COLLECTIONS = [...]`. A file with neither may define one `Collection` under any module-level name.
- When a file defines several collections, commands take `PATH:NAME`, e.g. `slurmkit submit experiments/ablations.py:no-dropout`.
- While the file is imported, its folder and the project root are on `sys.path`, so it can import helpers next to it or anywhere in the project.
- Don't name the file after a standard-library module (`collections.py`, `json.py`): it would shadow that module for any `python` started in its folder. `submit` warns when it is.
- Collection names and run ids use letters, digits and `._+=-`, start with a letter, digit or underscore, and have at most 120 characters. They appear in file and job names.

## Fields

| Field | Default | Meaning |
|---|---|---|
| `name` | required | The collection's name, unique in the project. |
| `runs` | required | A list of `Run`s with unique ids. |
| `command` | required | What each run executes: a list, a format string, or a function (below). |
| `resources` | `Resources()` | SLURM resources for every run, over the project's defaults. |
| `setup` | `[]` | Shell lines run before the command, in the same shell. |
| `results` | `"results/{collection}/{run}"` | Each run's results folder, relative to the project root unless absolute. `None` for no folder. |
| `done` | `None` | A file in the results folder whose creation means the run succeeded. |
| `metrics` | `None` | A JSON file in the results folder whose values `show` and `results` list. |
| `flags` | `"kebab"` | How a list command renders params: `"kebab"`, `"as_is"` or `"hydra"`. |
| `max_parallel` | `None` | At most this many tasks of one array run at once (`--array=0-99%50`). |
| `signal_before_end` | `None` | Send USR1 to the command this long before the time limit, e.g. `"10m"`. Needs `done`. |

## Runs

```python
Run(id, params={}, resources=None)
```

- `id` names the run everywhere: in `show`, in log paths, in the default results folder. Build it from the params so it stays the same when you edit the file.
- `params` is a dict of JSON values (numbers, strings, booleans, `None`, lists). Their order is kept.
- `resources` overrides the collection's for this run only.

`grid` builds the combinations:

```python
grid(lr=[1e-3, 1e-2], seed=range(3))      # dicts: {"lr": 0.001, "seed": 0}, ... (6 of them)
grid([1e-3, 1e-2], [64, 256], range(3))   # tuples: (0.001, 64, 0), ... (12 of them)
```

`runs` is a plain list, so filter, concatenate or write runs out by hand as you like:

```python
runs = [Run(f"lr{p['lr']:g}-s{p['seed']}", p) for p in grid(lr=[1e-3, 1e-2], seed=range(3))]
runs += [Run("baseline", {"lr": 1e-3, "seed": 0, "no_warmup": True})]
```

Adding runs and running `submit` again submits only the new ones. Removing a run from the file stops slurmkit tracking it; its files are kept.

## The command

Jobs start in the project root, so paths in the command are relative to it.

**A list.** The run's params are appended as flags. `flags=` picks the style; for `{"batch_size": 64, "use_amp": True, "layers": [2, 4], "dropout": None, "tag": "a b"}`:

| `flags=` | Command |
|---|---|
| `"kebab"` (default) | `python train.py --batch-size 64 --use-amp --layers 2 4 --tag 'a b'` |
| `"as_is"` | `python train.py --batch_size 64 --use_amp --layers 2 4 --tag 'a b'` |
| `"hydra"` | `python train.py batch_size=64 use_amp=true 'layers=[2,4]' dropout=null 'tag=a b'` |

With `kebab` and `as_is`, `True` becomes a bare flag, and `False` and `None` are left out. Values are quoted for the shell.

**A format string**, run by bash as written. Placeholders are the params plus `{run}` and `{collection}`:

```python
command="python train.py --bs {batch_size} --out results/{collection}/{run}"
# python train.py --bs 64 --out results/lr-sweep/lr0.001-bs64-s0
```

Values are inserted unquoted, so quote placeholders whose values may contain spaces.

**A function** of the run, returning a list (quoted for you) or a string (run as is):

```python
command=lambda run: ["torchrun", "--nproc-per-node", "4", "train.py", f"--bs={run.params['bs']}"]
# torchrun --nproc-per-node 4 train.py --bs=8
```

## Resources

```python
Resources(partition=None, time=None, mem=None, cpus=None, gpus=None, nodes=None,
          ntasks=None, account=None, qos=None, constraint=None, extra=())
```

Each field becomes one `sbatch` option: `--partition`, `--time`, `--mem`, `--cpus-per-task`, `--gpus`, `--nodes`, `--ntasks`, `--account`, `--qos`, `--constraint`. `extra` is a list of other `sbatch` arguments, passed as is, e.g. `extra=["--exclude=node12"]`.

Three layers combine, later ones winning field by field (`extra` lists are joined):

1. `[defaults]` in `.slurmkit/config.toml` (usually the account and partition);
2. the collection's `resources`;
3. the run's `resources`.

Runs with the same resulting resources are submitted together, as one job array.

## Results, `done` and metrics

`results` is a folder per run. `{collection}` and `{run}` are filled in, and so is `{attempt}` if you want each attempt in its own folder (then a resumed attempt cannot see the previous one's checkpoint). The job gets the folder as `SLURMKIT_RESULTS_DIR`, and it is created before the command starts.

`done` names a file in that folder that means "this run succeeded":

- With `done`, a run is `ok` only when its job exited 0 **and** this attempt created or changed the file. A job that exits 0 without it is `no_result`. A file left by an earlier attempt does not count.
- Without `done`, exit code 0 is success.

Set it when a crash can still exit 0 (a wrapper script that swallows errors, an evaluation that finds no data), or when you use `signal_before_end`.

`metrics` names a JSON file of numbers or strings. `show` lists its first values as columns, `results` adds one `metric.*` column per key, and `slurmkit.load(...)` gives it as `run.metrics`. Only the latest attempt's metrics are shown: a file written by an earlier attempt is ignored.

## Inside the job

The script reports through `slurmkit.job()`:

```python
import slurmkit

job = slurmkit.job()
job.results_dir      # Path: this run's results folder
job.run, job.attempt # "lr0.001-bs64-s0", 1
job.resuming         # True if this attempt should continue from a checkpoint (below)
job.stop_requested   # "SIGUSR1" or "SIGTERM" once one arrived, else None

job.log_metrics(loss=0.12, acc=0.91)   # writes the collection's metrics file
job.done(acc=0.91)                     # writes the collection's done file: success
```

Both writes are atomic (a temporary file, then a rename) and record the attempt that wrote them. Outside a slurmkit job, `job()` still works: `job.in_job` is False and the results folder is the current directory, so the same script runs by hand.

The same information is in environment variables, for commands that are not Python: `SLURMKIT_COLLECTION`, `SLURMKIT_RUN`, `SLURMKIT_ATTEMPT`, `SLURMKIT_RESTART`, `SLURMKIT_RESUMING` (`1` or `0`), `SLURMKIT_RESULTS_DIR`, `SLURMKIT_DONE_FILE`, `SLURMKIT_METRICS_FILE` and `SLURMKIT_JOB_ID`. A shell command marks success by writing the done file itself:

```bash
python eval.py --out "$SLURMKIT_RESULTS_DIR" && touch "$SLURMKIT_RESULTS_DIR/$SLURMKIT_DONE_FILE"
```

## Checkpoints, time limits and preemption

A long run should save a checkpoint when it is asked to stop, and continue from it in the next attempt:

```python
job = slurmkit.job()
ckpt = job.results_dir / "checkpoint.pt"
start = load(ckpt) if job.resuming and ckpt.exists() else 0

for step in range(start, total_steps):
    train_step()
    if job.stop_requested:          # USR1 before the time limit, or TERM
        save(ckpt, step)
        raise SystemExit(0)         # no done file: the run is reported as timeout

job.done()
```

- **Time limits.** With `signal_before_end="10m"`, SLURM sends USR1 ten minutes before the limit, and the wrapper passes it to the command. A run that stops after USR1 without writing its `done` file is reported as `timeout`; resubmit it with `slurmkit resubmit NAME --status timeout --resume`, and `job.resuming` is True in the new attempt. Without `signal_before_end`, the command gets TERM at the limit and SLURM kills it 30 seconds later (`KillWait`, on most clusters), which is often too short to save a checkpoint.
- **Requeues and preemption.** When SLURM requeues a job, the same attempt starts again with `SLURMKIT_RESTART` raised by one, and `job.resuming` is True. Nothing needs resubmitting.
- `slurmkit.job()` catches TERM and USR1, so the script must check `stop_requested` to stop. Pass `slurmkit.job(watch_signals=False)` to keep Python's default handling.
- Signals reach the command only between `setup` lines: bash waits for the current line to finish. A slow `setup` line delays a stop request until it ends. A USR1 that arrives before the command starts is kept: the command starts with `stop_requested` already set. A TERM that arrives then ends the job without starting the command.

## When the definition changes

For each run, slurmkit records a hash of what it ran: params, the rendered command, resources, `setup`, the results folder and `done`. When you edit the file so that a run would now run differently, `status` and `show` mark it as **changed**, and `slurmkit resubmit NAME --changed` submits a new attempt of those runs. Nothing is resubmitted on its own.

Changing a run's params usually changes its id too (when the id is built from them), which makes it a new run: `submit` submits it, and the old id is no longer tracked.

## Code and paths

- Jobs run the code in the working tree as it is when they **start**, which may be hours after you submitted them. slurmkit records the commit and whether the tree was dirty at submission, and while runs are queued or running, `status` warns when `HEAD` has moved since. To pin code, point `command` at a separate checkout or a snapshot.
- A collection name belongs to one definition file. Commands that take a name find the file through the path recorded at the last submission. If you move the file, pass its new path once (`slurmkit status experiments/new/collection.py`); the next submission records it.
- A second file that defines the same name is refused while the first still exists and still defines it, since both would share one state folder.
