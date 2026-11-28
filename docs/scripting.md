# Scripting with `slurmkit.load`

`resubmit` covers the common cases: by status, by run, or because the definition changed, with absolute resources. Anything that depends on each run (1.5 times the memory it last had, a cap on attempts, an error message in its log) is a few lines of Python. slurmkit makes each new attempt safe: it is claimed once, recorded, and shows up in `status` like any other. Which runs to retry, and with what, is up to your script.

```python
import slurmkit

c = slurmkit.load("width-sweep")          # a name, or the definition file's path
```

```python
>>> c
<LoadedCollection width-sweep: 6 runs (4 ok, 1 no_result, 1 cancelled)>
>>> c.counts()
{'ok': 4, 'no_result': 1, 'cancelled': 1}
```

Run it on the cluster's login node, from anywhere in the project. `load` asks SLURM for the current state, as `status` does; without SLURM (`backend=None`, or off the cluster) it reads the state files alone.

## Runs

`c.runs` lists every run of the definition, in order; `c.run(id)` gets one.

```python
>>> r = c.run("w1024-s0")
>>> r.status, r.attempt, r.job_id, r.runtime
('ok', 2, '2_0', 61.0)
>>> r.resources
Resources(partition='day', time='08:00:00', mem='16G', cpus=None, gpus='h100:1', nodes=None, ntasks=None, account='my-lab', qos=None, constraint=None, extra=())
>>> r.metrics
{'acc': 0.902}
```

| Attribute | Value |
|---|---|
| `id`, `params`, `definition` | the run's id, its params, its `Run` |
| `status` | the status word: `ok`, `timeout`, `oom`, `error`, `new`, `running`, … |
| `ok`, `failed`, `active` | booleans: `ok`, any other final status, queued or running |
| `slurm_state` | SLURM's state of the latest attempt (`TIMEOUT`, `OUT_OF_MEMORY`, …) |
| `exit_code`, `signal` | the command's exit code, and `TERM` or `USR1` if the wrapper passed one on |
| `attempt`, `restart`, `job_id` | the latest attempt, its restart count, its SLURM job id |
| `runtime` | seconds the latest attempt ran (so far, while running) |
| `changed` | the definition changed since the latest attempt was submitted |
| `resources` | what the latest attempt was submitted with (the definition's for a new run) |
| `results_dir`, `metrics` | the results folder, and the latest attempt's metrics (`{}` if none) |
| `log`, `log_tail(n)` | the log's path, and its last `n` lines |

## Submitting

```python
c.submit(runs, resources=None, resume=False, dry_run=False)
```

submits a new attempt of each run (run objects or ids) in as few job arrays as possible. Runs that are still active are skipped. `resources` is one of:

- `None`: the definition's resources;
- a `Resources`: used as given, e.g. `r.resources.scaled(mem=1.5)`;
- a dict: fields set over the definition's, e.g. `{"partition": "bigmem"}`;
- a function of the run that returns one of these.

`resume=True` makes `slurmkit.job().resuming` True in the new attempts. `dry_run=True` submits and records nothing. `submit` returns a report (`print(report)` describes it, `report.ok` is False if a submission failed) and refreshes `c`.

`Resources.scaled(mem=, time=)` multiplies memory or time: 8G becomes 12G with `mem=1.5`, `04:00:00` becomes `08:00:00` with `time=2`. Memory is rounded up to whole megabytes and time to whole seconds. `Resources.replace(**fields)` sets fields: `r.resources.replace(partition="bigmem")`.

## Recipes

**Out of memory: 1.5 times what each run last had.** Repeated failures keep growing: 8G, 12G, 18G.

```python
c.submit([r for r in c.runs if r.status == "oom"],
         resources=lambda r: r.resources.scaled(mem=1.5))
```

**Timeouts: resume with twice the time, at most 4 attempts.**

```python
c.submit([r for r in c.runs if r.status == "timeout" and r.attempt < 4],
         resources=lambda r: r.resources.scaled(time=2), resume=True)
```

**Decide from the log.** A CUDA out-of-memory error is an ordinary `error` to SLURM:

```python
cuda = [r for r in c.runs if r.status == "error" and "CUDA out of memory" in r.log_tail(200)]
c.submit(cuda, resources={"gpus": "h100:1", "partition": "gpu_h100"})
```

**Look before submitting.** `dry_run=True` prints the arrays without submitting:

```python
>>> print(c.submit([r for r in c.runs if r.status == "cancelled"],
...                resources=lambda r: r.resources.scaled(mem=1.5, time=2), dry_run=True))
dry-run: 1 run(s) [--account=my-lab --partition=day --time=16:00:00 --mem=24G --gpus=h100:1]
```

**Skip runs whose results already exist**, for example after moving a project to a new checkout, where slurmkit has no record of them:

```python
c.submit([r for r in c.runs if r.status == "new" and not (r.results_dir / "final.json").exists()])
```

**Compare results.** `c.frame()` is the `slurmkit results` table as a pandas DataFrame, indexed by run (`pip install pandas`):

```python
>>> df = c.frame()
>>> df[["status", "attempt", "param.width", "metric.acc"]]
             status  attempt  param.width  metric.acc
run
w256-s0          ok        1          256       0.826
w256-s1   no_result        1          256         NaN
w512-s0          ok        1          512       0.851
w512-s1          ok        1          512       0.861
w1024-s0         ok        2         1024       0.902
w1024-s1  cancelled        2         1024         NaN
>>> df[df.status == "ok"].groupby("param.width")["metric.acc"].mean()
```

`c.rows()` gives the same rows as a list of dicts, without pandas.

## Changing params

Params come from the definition only, not from a submission: edit the file, then `slurmkit resubmit NAME --changed` (or `c.submit([r for r in c.runs if r.changed])`). This keeps the definition the single record of what each run is, so `results` and the `changed` check stay right.

## Scripts that watch

A script that runs on a schedule (cron, or a loop on the login node) can act on what changed. For example, a message per failure, through your own code:

```python
import slurmkit

c = slurmkit.load("width-sweep")
for r in c.runs:
    if r.failed:
        print(f"{r.id}: {r.status} (attempt {r.attempt}, job {r.job_id})")
```

`c.refresh()` asks SLURM again without loading the definition again. For agents and shell scripts, every command takes `--json`: `slurmkit status NAME --json` and `slurmkit show NAME --json` give the same information as the run objects.
