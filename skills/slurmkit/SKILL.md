---
name: slurmkit
description: "Guide for AI agents running SLURM experiment sweeps with slurmkit: writing a collection.py from an experiment script, submit/status/show/logs, failure triage by status, resubmitting (CLI selectors or a slurmkit.load script that scales resources per run), collecting results, and notifications."
---

# slurmkit

Use this skill in repositories that run SLURM sweeps with `slurmkit`: look for `.slurmkit/config.toml` and `collection.py` files.

Docs: https://awni00.github.io/slurmkit (the same pages are in the repository's `docs/`).

## Model

- A **collection** is a named set of **runs**, defined in a Python file (`COLLECTION = Collection(...)`). Each run has a stable `id` and a dict of `params`. The collection gives the `command` (params are appended as `--kebab-flags`), `resources`, `setup` lines, a per-run `results` folder, and optionally a `done` file and a `metrics` file.
- `submit` submits runs that were never submitted, as job arrays. Each submission of a run is an **attempt** (1, 2, 3, …). A SLURM requeue is a **restart** of the same attempt.
- Every run has one **status**: `new`, `submitting`, `pending`, `running`, `finishing`, `unknown` while not final; `ok`, `no_result`, `error`, `setup`, `timeout`, `oom`, `preempted`, `node_fail`, `cancelled` when final. `failed` means any final status but `ok`; `active` means submitting, pending, running or finishing.
- State is in `.slurmkit/state/<collection>/` (write-once files; never edit them). Logs are at `.slurmkit/logs/<collection>/<run>/a<attempt>.log`. Jobs start in the project root (the folder with `.slurmkit/`).
- Nothing is resubmitted automatically. Policy (which runs, which resources) is your decision, made with the CLI selectors or a short Python script.

## Using it as an agent

- Nothing prompts except `cancel`, which needs `-y` without a terminal.
- `--json` on every command. `status NAME --json` has `counts`, `failed` (status → run ids), `changed`, `code_changed`, `notification_errors`, `warnings`. `show NAME --json` gives one object per run with `run`, `status`, `slurm_state`, `exit_code`, `attempt`, `restart`, `job_id`, `start`, `end`, `runtime_s`, `changed`, `results`, `log`, `param.*`, `metric.*`.
- Errors are one line on stderr, `slurmkit: error: ...`; exit code 1 (2 for an argparse usage error). Read the message: it usually says what to pass instead.
- A collection is named by its definition path (`experiments/x/collection.py`, or `PATH:NAME` when the file defines several) or, once submitted, by its name.
- Off the cluster (no `squeue`), commands print a warning and use recorded state; statuses of active runs may be stale. Don't treat that as failure.
- Login nodes are shared: `slurmkit run` executes a run in the foreground, so use it only for seconds-long checks.

## Cheat sheet

| Goal | Command |
|---|---|
| Set up a project | `slurmkit init --account ACCOUNT --partition PARTITION` (add `--state-dir`/`--log-dir` if the repo is under `$HOME` on a cluster with file quotas) |
| Check the cluster | `slurmkit doctor` (`--job` submits a small test job) |
| Starter definition | `slurmkit new experiments/X/collection.py` |
| Preview a submission | `slurmkit submit experiments/X/collection.py --dry-run` |
| Submit new runs | `slurmkit submit experiments/X/collection.py` |
| Try one run locally | `slurmkit run experiments/X/collection.py RUN_ID` |
| Progress | `slurmkit status NAME --json` |
| Per-run table | `slurmkit show NAME --status failed --json` |
| A run's log | `slurmkit logs NAME RUN_ID --tail 80` (`--attempt N` for an older one) |
| Resubmit by status | `slurmkit resubmit NAME --status timeout --dry-run`, then without `--dry-run` |
| Resubmit with resources | `slurmkit resubmit NAME --status timeout --set time=08:00:00 --resume` |
| Rerun after editing the definition | `slurmkit resubmit NAME --changed` |
| Results table | `slurmkit results NAME -o runs.csv` (or `.json`) |
| Cancel | `slurmkit cancel NAME --runs a b -y` (confirm with the user first) |
| Notifications | `slurmkit notify routes`, `slurmkit notify test` |

## Playbooks

### 1) Writing a `collection.py` from an experiment script

1. Read the entry script and list its arguments and defaults.
2. `command=["python", "path/to/train.py"]`, with the path relative to the project root. Params become `--kebab-case` flags; `flags="as_is"` keeps `snake_case`, `flags="hydra"` gives `key=value`. `True` is a bare flag; `False` and `None` are left out. For positional or oddly named arguments, use a format string (`"python train.py {lr} --out results/{collection}/{run}"`) or a function of the run.
3. Build runs with `grid(...)` and plain Python. Give each run a readable id containing every swept value (`lr0.001-bs64-s0`); ids allow letters, digits and `._+=-`.
4. `resources=Resources(partition=, time=, mem=, cpus=, gpus=, ...)`; per-run overrides with `Run(id, params, resources=Resources(...))`. Account and partition usually come from `[defaults]` in `.slurmkit/config.toml`. Ask `sinfo` or the user for partitions and GPU types; do not guess.
5. `setup=["module load ...", "conda activate ..."]` for the environment.
6. Have the script write results to `slurmkit.job().results_dir` (also `$SLURMKIT_RESULTS_DIR`). If you can edit the script, add `job.log_metrics(**m)` and `job.done(**summary)` at the end and set `metrics="metrics.json"`, `done="final.json"`: without `done`, a run that exits 0 after a silent failure counts as `ok`.
7. For long runs, add `signal_before_end="10m"` and a checkpoint: on `job.stop_requested`, save and exit; on `job.resuming`, load the checkpoint. Copy the pattern from `references/mini_train.py`.
8. Importing the file must have no side effects. Don't name it after a standard-library module (`collections.py`).

Start from `references/mini_collection.py` (definition) and `references/mini_train.py` (the script's side).

### 2) Submitting

1. `slurmkit submit PATH --dry-run`: check the run count, the arrays and their `sbatch` options.
2. For a new script or environment, run one run first: `slurmkit submit PATH --runs ONE_ID`, wait for it, read `slurmkit logs NAME ONE_ID`, check its results folder. Then submit the rest with `slurmkit submit PATH`.
3. Confirm with the user before large or GPU-heavy submissions, and give the run count and resources.
4. If `submit` stops at a submission limit, it says how many runs are left: run it again later. It is always safe to rerun.
5. Jobs run the working tree as it is when they **start**. Don't edit code that queued jobs will run; `status` warns when `HEAD` moved while runs are active.
6. To add runs, edit the definition and `submit` again. For a new version of a finished experiment, use a new collection name.

### 3) Monitoring

- `slurmkit status NAME --json` for counts. Don't poll in a tight loop: check every few minutes, matched to the expected runtime.
- `pending` for long: look at `squeue -u $USER` for the reason (`Priority`, `QOSGrpGRES`, ...) and tell the user if it will not clear soon.
- A summary is sent to notification routes when each submission ends, if routes are configured.

### 4) Failure triage

1. `slurmkit status NAME --json` → `failed` groups run ids by status.
2. For each status:

   | Status | Usual cause | Next step |
   |---|---|---|
   | `timeout` | hit the time limit, or stopped after USR1 (`signal_before_end`) | more time; `--resume` if the script checkpoints |
   | `oom` | out of memory | more memory (scale per run, playbook 5) |
   | `error` | non-zero exit: an exception, a bad argument, a missing file | read the log tail; fix the code or the definition |
   | `no_result` | exited 0 without writing the `done` file | read the log: a skipped step, a caught exception, a wrong results path |
   | `setup` | a `setup` line failed (`module load`, `conda activate`) | fix `setup`; nothing ran |
   | `preempted`, `node_fail` | the cluster | resubmit as is |
   | `cancelled` | a person or an administrator | ask the user before resubmitting |
   | `unknown` | no record anywhere | check `sacct -j JOB_ID`; don't resubmit blindly |

3. Read logs: `slurmkit logs NAME RUN --tail 80`. Group failures by root cause, not by run. `slurmkit show NAME --params --status failed` shows whether failures concentrate on some param values.
4. Report to the user: counts per cause, the cause with evidence (log lines), the fix, and which runs to resubmit with what. Fix code before resubmitting `error` runs.

### 5) Resubmitting

- CLI: `slurmkit resubmit NAME` with selectors that combine: `--status ...` (or `failed`), `--runs ...`, `--changed`. Add `--set key=value` for absolute resources over the definition's (`--set mem=64G time=12:00:00`) and `--resume` for `job.resuming`. Always `--dry-run` first and check the count.
- `--set` is absolute and starts from the definition, not from the last attempt. To scale each run's last resources, or to decide per run (attempt caps, log contents), write a short script with `slurmkit.load`; see `references/mini_retry.py`:

  ```python
  import slurmkit
  c = slurmkit.load("NAME")
  print(c.submit([r for r in c.runs if r.status == "oom"],
                 resources=lambda r: r.resources.scaled(mem=1.5), dry_run=True))
  ```

  Run it on the login node with `dry_run=True` first, then without.
- Params change only in the definition: edit it, then `resubmit NAME --changed`. Changing a run's params usually changes its id, which makes it a new run that `submit` picks up.
- Put a cap on retries (`r.attempt < 4`). Don't resubmit the same failure repeatedly without a change.

### 6) Results

- `slurmkit results NAME -o runs.csv`: one row per run with status, timing, paths, `param.*` and `metric.*` (metrics from the latest attempt only).
- In Python: `slurmkit.load("NAME").frame()` (pandas), e.g. `df[df.status == "ok"].groupby("param.lr")["metric.acc"].agg(["mean", "std"])`.
- Report failed and missing runs next to the numbers, not just the averages.

### 7) Notifications

- Routes are `[[notify.routes]]` in `~/.config/slurmkit/config.toml` (personal) or `.slurmkit/config.toml`: `type = "slack" | "discord" | "webhook" | "command"`, with `url_env` (preferred) or `url`, or `command`.
- `slurmkit notify routes` lists them, `slurmkit notify test` sends a test message. Don't create webhooks or accounts for the user; ask them for the variable name.

## References

- `references/mini_collection.py`: a definition with a filtered grid, per-run resources, `setup`, `done`, `metrics` and `signal_before_end`.
- `references/mini_train.py`: the script's side: arguments, `slurmkit.job()`, checkpoint on `stop_requested`, resume on `resuming`, `log_metrics` and `done`.
- `references/mini_retry.py`: a resubmission script: OOM with 1.5x memory, timeouts resumed with 2x time and an attempt cap, CUDA OOM found in the log; dry run by default.

## Guardrails

- `--dry-run` before every `submit` and `resubmit`; confirm with the user before cancelling, before large submissions, and before deleting anything under `.slurmkit/` or `results/`.
- Never edit files in `.slurmkit/state/`. To forget a collection, delete its state folder only with the user's approval.
- Don't run training, evaluation or other heavy work on the login node, including through `slurmkit run`.
- Check results against the files (logs, results folders, `sacct`) before telling the user a sweep succeeded.
