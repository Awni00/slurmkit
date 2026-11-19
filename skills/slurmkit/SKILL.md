---
name: slurmkit
description: "Guide for AI agents running SLURM experiments with slurmkit (0.2+): defining sweeps in collection.py (or YAML specs), plan/submit/status/resubmit, failure triage, exporting results with metrics, notifications, sync and cleanup."
---

# slurmkit Skill

Use this skill in repositories that run SLURM experiments with `slurmkit` (look for `.slurmkit/config.yaml`, `collection.py` files, or `job_spec.yaml` specs). Check the version with `slurmkit --version`; this guide is for 0.2+.

## Model

- A **collection** is a named set of jobs (e.g. `lr-sweep/v1`; `/` nests folders). Its state lives in `.slurmkit/collections/<name>.yaml`.
- Define it in a **`collection.py`** (preferred) with `Collection`, `Run` and `grid`, or in a YAML spec + Jinja template.
- Each `Run` is one SLURM job; `Run.id` is the job name and script filename. Runs are matched by id, so re-running `submit` only adds new runs.
- Each job keeps a list of **attempts** (primary + resubmissions). States: `pending`, `running`, `completed`, `failed`, `unknown`, `not_submitted`, plus the raw SLURM state (`TIMEOUT`, `OUT_OF_MEMORY`, `NODE_FAIL`, `PREEMPTED`, ...).
- Scripts and logs go to `.jobs/<collection>/job_scripts/` and `.jobs/<collection>/logs/`. Jobs run from the project root (the nearest directory with `.slurmkit/`).

Loop: `plan` → `submit` → `status` / `collections show` → triage logs → `resubmit` → `collections export`.

## Non-interactive use (always)

Agents have no terminal to answer prompts. Use:

- `slurmkit --nointeractive <command> ...` (global flag, before the command): never prompt; missing arguments become errors.
- `-y` on commands that confirm (`submit`, `resubmit`, `generate`, `collections cancel`, `collections delete`, `clean ...`, `install-skill`). Destructive commands refuse to run without `-y` when they cannot prompt.
- `--json` for parsing: `plan`, `status`, `collections list|show|analyze`, `config show`.
- `--no-refresh` on `status` / `collections show` / `collections analyze` when not on a SLURM host.
- Exit status: 0 ok, 1 failure (including a declined confirmation), 2 usage error. Errors are on an `Error:` line; invalid choices suggest the closest value. `SLURMKIT_DEBUG=1` prints tracebacks.

## Command cheat sheet

| Goal | Command |
|---|---|
| Initialize project | `slurmkit init --yes` |
| Inspect config | `slurmkit config show --json` |
| Starter collection file | `slurmkit spec-template --python --name NAME -o experiments/X/collection.py` |
| Starter YAML spec | `slurmkit spec-template -o experiments/X/job_spec.yaml` |
| Preview changes (read-only) | `slurmkit plan experiments/X/collection.py --json` |
| Write scripts only | `slurmkit generate experiments/X/collection.py -y` |
| Apply changed params (unsubmitted runs re-rendered; submitted attempts untouched) | `slurmkit generate experiments/X/collection.py --update -y`, then `resubmit` the submitted ones |
| Submit new runs | `slurmkit --nointeractive submit experiments/X/collection.py -y` |
| Preview submit | `slurmkit submit experiments/X/collection.py --dry-run` |
| Progress | `slurmkit status NAME --json` |
| Per-job table | `slurmkit collections show NAME --state failed --json` |
| Failure rates by param | `slurmkit collections analyze NAME --json` |
| Refresh saved states | `slurmkit collections refresh NAME` (exit 1 if sacct fails) |
| Resubmit | `slurmkit resubmit NAME --filter failed -y` |
| Resubmit with changes | `slurmkit resubmit NAME --filter timeout --extra-params resume=true -y` |
| Export results | `slurmkit collections export NAME -o runs.csv` |
| Cancel active jobs | `slurmkit collections cancel NAME --dry-run`, then `-y` |
| Stop tracking a collection | `slurmkit collections delete NAME -y` (scripts/logs kept) |
| Notification check | `slurmkit notify test --dry-run` |
| Cross-cluster snapshot | `slurmkit sync` / `slurmkit sync --push` |
| Delete logs of quick failures | `slurmkit clean outputs NAME --dry-run` |

Anywhere a collection NAME is expected, the path to its `collection.py` also works.

## References

- `references/mini_collection.py`: copyable `collection.py` with a filtered grid, per-run resources, `done_when` and `metrics`. Start here.
- `references/mini_job_spec.yaml`, `references/mini_template.job.j2`: YAML spec and template, for repos that already use specs.
- `references/mini_params_logic.py`, `references/mini_slurm_logic.py`: parse/filter and dynamic-resource hooks for YAML specs.

## Playbooks

### 1) Bootstrap

1. Find the project root (directory with `.slurmkit/`). If missing, run `slurmkit init --yes` there and set `slurm_defaults` (partition, time, mem) in `.slurmkit/config.yaml` to match the cluster (`sinfo` lists partitions).
2. Put each experiment's definition next to its code: `experiments/<name>/collection.py`.
3. If the repo has old `.slurm-kit/` or `.job-collections/` state, run `slurmkit migrate`.

### 2) Writing a `collection.py` from an experiment script

1. Read the entry script (`train.py`, ...) and list its CLI arguments and defaults.
2. Use `command=["python", "path/to/train.py", ...]`: params are appended as `--kebab-case` flags (`flag_style="snake"` for `--snake_case`; `True` → bare flag; `False`/`None` omitted). Use a string command with `{param}` placeholders if the script takes positional or differently named arguments.
3. Paths in `command` are relative to the project root (jobs `cd` there).
4. Build runs with `grid(...)` and plain Python filters; give each run a readable, unique id containing every swept value. Ids allow letters, digits and `. _ - + =`.
5. Set `results="results/{collection}/{run_id}"` and pass `{results_dir}` to the script so each run writes to its own directory (`$SLURMKIT_RESULTS_DIR` is also exported).
6. If the script writes a final marker file, set `done_when` to it: `submit` skips done runs. If it writes a metrics JSON, set `metrics` so `export` picks it up.
7. Put per-run resources in `resources(run)` or `Run(..., slurm={...})`; shell setup (`module load`, `conda activate`) in `setup=[...]`.
8. Importing the file must not have side effects (no submissions, no heavy I/O).

### 3) Plan and submit

1. `slurmkit plan experiments/X/collection.py` and check the counts: `new` will be submitted, `done` skipped, `tracked` left alone, `changed` needs `generate --update`, `stale` runs ran with older params (`resubmit NAME --filter stale -y`), `removed` is kept and not cancelled. Read any `warning` lines (unknown `{placeholders}`).
2. Inspect one generated script before a large submission: `slurmkit generate ... -y`, then read a file in `.jobs/<name>/job_scripts/`.
3. `slurmkit --nointeractive submit experiments/X/collection.py -y`. Job IDs are saved as they are submitted; if it is interrupted, re-run the same command to submit the rest.
4. To add runs later, edit the file and run `plan` / `submit` again. For a new version of an experiment, use a new name (`lr-sweep/v2`) instead of editing a finished collection.

### 4) Monitor

- `slurmkit status NAME` for counts, `slurmkit collections show NAME --state failed` for job IDs and log paths.
- If SLURM is unreachable, these print one warning and show saved states; don't treat that as job failure.
- Don't poll in a tight loop; SLURM accounting updates on the order of a minute.

### 5) Failure triage

1. `slurmkit collections show NAME --state failed --json`: collect `job_id`, raw state, and `output_path` per failed job.
2. Group by raw state first: `TIMEOUT` (raise `time` or resume from checkpoint), `OUT_OF_MEMORY` (raise `mem`), `NODE_FAIL` / `PREEMPTED` (usually transient, resubmit as-is), `FAILED` / `CANCELLED` (read the log).
3. Read the tail of each log (`output_path`); classify by root cause: resources, environment/dependency, data/path, code exception, scheduler/transient, wrong argument wiring.
4. `slurmkit collections analyze NAME` shows whether failures concentrate on particular parameter values.
5. Report: categories with counts, root cause per category, concrete fixes (code, collection file, config), and which jobs to resubmit.

### 6) Resubmission

- `slurmkit resubmit NAME --filter failed -y` resubmits every failure. Specific filters (`timeout`, `oom`, `preempted`, `node_fail`, `cancelled`) match the resolved state only.
- Always `--dry-run` first and check the count.
- For Python collections, resubmit re-imports `collection.py`, so fixes to the command or resources apply. `--extra-params resume=true` appends `--resume true` to the command.
- To change resources for retries, edit `slurm` / `resources` in `collection.py`, then resubmit (scripts are regenerated by default). `--no-regenerate` reuses existing scripts.
- `--select-file sel.py` with `should_resubmit(context) -> bool` targets a subset; `--submission-group LABEL` labels a retry campaign; `--job-id ID` retries one job.
- Each resubmission is a new attempt; history is kept.

### 7) Results

- `slurmkit collections export NAME -o runs.csv` (or `--format json`): one row per job with `state`, `raw_state`, `runtime_s`, timestamps, `output_path`, `results_dir`, `param.*`, `metric.*`.
- For YAML collections: `--metrics 'results/{job_name}/metrics.json'` or config `export.metrics_path`.
- Analyze with pandas: `df[df.state == "completed"].groupby("param.lr")["metric.val_acc"].agg(["mean", "std"])`.

### 8) YAML specs (existing repos)

- `slurmkit plan spec.yaml --into NAME`, then `slurmkit generate spec.yaml --into NAME -y`, then `slurmkit submit NAME -y`.
- `generate` skips parameter sets already in the collection; `--allow-duplicates` adds them again. It refuses to overwrite scripts tracked by another collection unless `--force` (prefer a distinct `job_subdir`).
- Ensure `job_name_pattern` includes every swept parameter and the template uses every parameter. Keep the `#SBATCH --output` line.

### 9) Notifications

1. `slurmkit notify test --dry-run`, then `--route NAME`.
2. In `collection.py`, `notify=True` adds an EXIT trap that calls `slurmkit notify job` and `slurmkit notify collection-final`.
3. Validate with known IDs: `slurmkit notify job --job-id ID --exit-code 1 --dry-run`.

### 10) Sync and cleanup

- `slurmkit sync` writes `.slurmkit/sync/<hostname>.yaml`; `--push` commits only that file and pushes. Use `--push` only if the repo workflow allows pushing from the cluster.
- Set `slurm.cluster_name` if a collection file is shared across clusters and auto-detection fails.
- Cleanup deletes files: always `--dry-run` first, check `--threshold` / `--min-age` (defaults from `cleanup.*`), then `-y`. `clean wandb` needs `pip install "slurmkit[wandb]"` and `--project` (or `wandb.default_projects`).

## Guardrails

- Run `plan` or `--dry-run` before every mutating step (`submit`, `resubmit`, `cancel`, `clean`).
- Don't edit files under `.slurmkit/collections/` by hand; use the CLI or `CollectionManager.transaction`.
- Don't edit generated scripts; change `collection.py` (or the spec/template) and regenerate.
- Confirm with the user before cancelling jobs, deleting collections, cleaning outputs, or submitting large sweeps.
- Treat the collection files as the source of truth for experiment state; `squeue`/`sacct` are for spot checks.
