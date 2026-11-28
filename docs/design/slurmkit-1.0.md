# slurmkit 1.0 design

Status: draft 4. Draft 3 was revised after a Fable review and three probe runs on Misha (section 12), with the open questions decided (section 14). Draft 4 (2026-11-25) simplifies resubmission and notifications after a second review (section 14, decisions 10–14). Supersedes the 0.2 storage model. No backwards compatibility with 0.x.

## 1. Goal

A lightweight, pip-installable tool for researchers to define, submit and track experiments on SLURM clusters:

define a sweep → submit → monitor → diagnose failures → resubmit with fixes → compare results → be notified.

It must stay correct when it runs from several login nodes on a shared network filesystem, while hundreds of jobs finish at once, without a server and without relying on file locks or fine-grained timestamps.

## 2. Principles

1. **SLURM is the source of truth for job state.** slurmkit records only what SLURM cannot hold: run parameters, why each attempt was submitted, which job belongs to which run, results, and its own outcomes.
2. **State is a set of immutable facts.** Every fact is one file, written once, never edited, never deleted. Current state is derived by reading the facts and asking SLURM.
3. **One filesystem primitive.** "Create this name if it does not exist" (`link(2)` of a fully written temporary file). It gives both durable publishing and exclusive claims. No `flock`, no shared append-mode files, no ordering by timestamps.
4. **Every decision that two processes could make differently is an exclusive name.** Attempt numbers, the job an array is bound to, and each notification are claimed by `link`; the first process wins and everyone else reads the winner.
5. **Fewer, larger submissions.** A sweep is submitted as job arrays (one `sbatch` per group of runs with the same resources).
6. **Let SLURM coordinate.** The summary of a submission is sent by a tiny job that SLURM starts after that submission's jobs have ended (`--dependency=afterany`).
7. **Mechanism, not policy.** slurmkit makes attempts safe (claimed once, recorded, folded back into status). Which runs to retry, and with what, is a few lines of Python over `slurmkit.load(...)` (section 9), not a rule language in the definition.

## 3. Core concepts

| Concept | Responsibility | Key fields |
|---|---|---|
| **Collection** | The definition, in a Python file in the repo. Importing it has no side effects. | `name`, `command`, `resources`, `setup`, `results`, `done`, `metrics`, `max_parallel`, `signal_before_end`, `runs` |
| **Run** | One unit of work with a stable id. | `id`, `params`, `resources` (overrides) |
| **Attempt** | One submission of a run, claimed by an `intent` fact. | `run`, `n`, `spec_hash`, `resources` (as submitted), `resume`, `reason`, `git`, `submission` (token, group) |
| **Submission group** | One array: the attempts submitted by one `sbatch`. | `token`, `g`, manifest (task → attempt), bind (array job id or void) |
| **Observation** | A state from one source. | `state` (normalized), `raw`, `exit_code`, `start`, `end`, `restart`, `source` |
| **Store** | The only code that touches state files. | `publish(name, body) -> bool`, `claim(name, body) -> winner body`, `names()`, `read(name)` |
| **Backend** | Talks to the scheduler. | `submit(script, array, name) -> id`, `query(ids)`, `find(name, since)`, `cancel(ids)`; Slurm, local, fake |
| **Status** | One word per run, everywhere (CLI, JSON, CSV, API). | `ok`, `no_result`, `error`, `setup`, `timeout`, `oom`, `preempted`, `node_fail`, `cancelled` for a final attempt; `new`, `submitting`, `pending`, `running`, `finishing`, `unknown` otherwise; plus the raw `slurm_state` |
| **Job runtime** | Imported by the job itself. | `run_id`, `attempt`, `restart`, `resuming`, `results_dir`, `log_metrics()`, `done()` |
| **Loaded collection** | `slurmkit.load(NAME_OR_PATH)`: the definition plus folded state, for scripts and agents. | `runs` (run views: status, resources, log, metrics), `submit(runs, resources=, resume=)`, `frame()` |
| **Notifier** | Sends each submission's summary to Slack, Discord, a webhook or a shell command. | one event, `final` |

Not in 1.0: YAML/Jinja job specs, one script file per run, plugins, "primary vs latest" attempt modes, interactive pickers, W&B cleanup, migration from 0.x, pushing to git, cross-cluster merging, archiving, Rich output, an email route (use the `command` route), AI-summary callbacks, `watch`.

## 4. Defining a collection

```python
# experiments/lr_sweep/collection.py
from slurmkit import Collection, Run, Resources, grid

COLLECTION = Collection(
    name="lr-sweep-v1",
    command=["python", "experiments/lr_sweep/train.py"],   # params appended as flags (rules below)
    resources=Resources(partition="gpu", time="04:00:00", gpus="h100:1", mem="32G",
                        extra=["--qos=normal"]),            # extra: passed to sbatch as is
    setup=["module load miniconda", "conda activate research"],
    results="results/{collection}/{run}",                   # per-run folder; {attempt} allowed
    done="final.json",                                      # success file in the results folder
    metrics="metrics.json",                                 # written by job.log_metrics()
    max_parallel=50,                                        # array throttle (%50)
    signal_before_end="10m",                                # USR1 10 minutes before the limit
    runs=[
        Run(f"lr{lr:g}-bs{bs}-s{seed}", {"lr": lr, "batch_size": bs, "seed": seed},
            resources=Resources(mem="64G") if bs >= 256 else None)
        for lr, bs, seed in grid([1e-3, 1e-2], [64, 256], range(3))
    ],
)
```

- A definition file names its collection `COLLECTION`, or lists several in `COLLECTIONS`. A file with neither may define one `Collection` under any module-level name; with several such variables it must list them in `COLLECTIONS`.
- Collection names and run ids: `[A-Za-z0-9._+=-]`, at most 120 characters. Run ids are unique within the collection.
- **Command rendering.** A list command gets one argument per param, in definition order. `flags=` on the collection picks the style:
  - `"kebab"` (default): `--batch-size 64` (underscores become dashes), `True` → `--use-amp`, a list → `--layers 2 4`, `False` and `None` → omitted.
  - `"as_is"`: the same with names unchanged (`--batch_size 64`).
  - `"hydra"`: `batch_size=64 use_amp=true layers=[2,4]`; `False` → `false`, `None` → `null`.
  - Escape hatches for anything else (e.g. `--no-use-amp`): a format string (`"python train.py --lr {lr}"`) or a callable `run -> list[str]`.
- `spec_hash` = hash of the rendered command, merged resources, setup and results path. `submit`, `status` and `show` compare it with the latest attempt's; any difference is reported as **changed** (`resubmit --changed` reruns those runs).
- `done` needs `results` (it is a file in the results folder), and `signal_before_end` needs `done` (section 6, the wrapper).
- Jobs run the working tree as it is when they **start**, not when they were submitted. The intent records the commit and dirty flag at submit time, and `status` warns when the tree changed since. Users who need pinned code point `command` at a snapshot.

### Inside the job

The wrapper exports `SLURMKIT_COLLECTION`, `SLURMKIT_RUN`, `SLURMKIT_ATTEMPT`, `SLURMKIT_RESTART`, `SLURMKIT_RESUMING`, `SLURMKIT_RESULTS_DIR`, so non-Python commands get them too. `slurmkit.job()` reads them:

- `resuming` is true when the attempt was submitted with `resume` (`resubmit --resume`, or `submit(..., resume=True)`), or when SLURM restarted the same attempt (`SLURM_RESTART_COUNT > 0`, after a requeue or preemption).
- `job.done(**summary)` and `job.log_metrics(**m)` write their files atomically (temporary file, then rename) and record the attempt number in them.

### The `done` file

`done` names a file in the run's results folder that means "this run succeeded". It is optional.

- **Writing it.** The command calls `slurmkit.job().done(...)`, or writes the file itself.
- **Counting it.** Before starting the command, the wrapper notes the file's identity (exists, inode, size, modification time). After the command returns, it compares. If the file is new or changed, it publishes `<run>~a<n>~done~r<R>`. A file left by an earlier attempt therefore never counts for a later one, and no clocks are compared.
- **Success.** With `done` set, an attempt succeeded when SLURM reports COMPLETED and a `done` fact exists for it. COMPLETED without one is a failure with status `no_result` (it is picked up by `resubmit --status failed`). Without `done`, COMPLETED alone is success.
- A `done` file without a slurmkit record (work done by hand, or state lost) is not looked at: `submit` submits runs it has no record of. A script can skip them (`r.status == "new" and not (folder / "final.json").exists()`), and `--dry-run` shows what would run.

## 5. State on disk

```
.slurmkit/
  config.toml                          # account, defaults, notification routes (hand-edited)
  state/<collection>/                  # immutable facts, not in git
  scripts/<collection>/<token>.g<g>.sh # rendered array script (absolute paths only)
  logs/<collection>/<run>/a<n>.log     # one log per attempt; restarts append with a header
  logs/<collection>/_sbatch/           # SLURM's own --output for each array task (wrapper errors only)
```

State and logs live in the project checkout by default. `state_dir` and `log_dir` in `config.toml` move them elsewhere, e.g. to project space. A large sweep writes tens of thousands of small files, and YCRC home folders have file-count quotas, so `slurmkit init` (flags only, no prompts: `--state-dir`, `--log-dir`) and `doctor` warn when the checkout is under `$HOME`. The log folder must not contain a space (`#SBATCH --output` is not parsed like a shell word); `submit` refuses one.

### Fact files

Names use `~` as the separator (it cannot appear in names or ids).

| File | Written by | Exclusive | Meaning |
|---|---|---|---|
| `<run>~a<n>~intent` | `submit` | yes: claims attempt `n` | Body: params, the resources it is submitted with (all fields, so a script can scale them), `resume`, reason, spec hash, git, definition file, log and results paths, submission token and group |
| `sub~<token>~g<g>~manifest` | `submit`, after its claims and before `sbatch` | yes | Task index → `<run>~a<n>`, plus resources, the script path and the definition file (relative to the project root; how a collection name finds its definition, section 9) |
| `sub~<token>~g<g>~bind` | the first of: `submit` after `sbatch`, the job's wrapper at start, recovery | yes | Body: `job <array id>` or `void` |
| `<run>~a<n>~exit~r<restart>~<status>` | the job wrapper, when the command returned | idempotent | The command's own exit status (`setup` if setup failed) |
| `<run>~a<n>~done~r<restart>` | the job wrapper, when the `done` file was created or changed during this restart | idempotent | This attempt wrote its success file |
| `<run>~a<n>~obs~r<restart>~<STATE>` | a reader that sees a final `sacct` row with `End` set and the job gone from `squeue` | idempotent | Keeps the final state after `sacct` forgets it |
| `notify~final~<token>` | the submission's finalizer | yes | At most one summary per submission |
| `notify~result~<hash>` | the sender, after sending | idempotent | The outcome per route (`sent` or the error); facts are write-once, so the outcome cannot go in the claim itself |

**Publishing:** write the body to `.tmp~<host>~<pid>~<rand>`, `fsync`, `link` to the final name, unlink the temporary file. `link` fails with `EEXIST` if the name exists, exclusively across nodes (section 12, row 1). The job wrapper does the same in pure bash (`printf > tmp; sync tmp; ln tmp name; rm tmp`), so it works before `setup` and without Python. A crash leaves at worst an ignored `.tmp~*` file.

**Claiming** is publishing where the caller needs the outcome: on `EEXIST` it reads the existing body, which is the winner.

### Deriving state (the fold)

`fold(definition, fact names and bodies, scheduler observations) -> per-run state` is a pure function. For each run:

1. **Attempts** are the run's intents. The next attempt number is `1 + max(n)` over all intents, void or not.
2. **Binding.** An attempt's group is in its intent. The group's `bind` gives the array id, and the manifest gives the task index, so the job is `<array id>_<task>`.
   - No manifest, and the intent is older than 10 minutes: the submitter died before `sbatch`. Recovery claims `bind` = `void`.
   - A manifest but no `bind`, older than 10 minutes: recovery looks the group's job name up with `squeue --name` and then `sacct --name -S <manifest time − 1 day>`. Found → claim `bind` = the job. Both commands succeed and neither finds it → claim `bind` = `void`. Either command fails → do nothing.
   - The attempt is **void** when its group is bound `void`. It is not counted as latest.
3. **Latest attempt** = the highest non-void `n`.
4. **State** of the latest attempt, first that applies:
   1. `squeue` lists it: pending or running (with the restart count).
   2. `sacct` has a final row with `End` set: that state. A reader publishes it as an `obs` fact.
   3. An `obs` fact for the highest restart: that state.
   4. An `exit` fact for the highest restart: *finishing* (the command returned; SLURM has not recorded the end yet). If the scheduler answered, has no record of the job (accounting forgot it before any refresh saw its end) and the exit report is older than the recovery delay, the state is inferred from the report: status 0 → COMPLETED, otherwise FAILED, marked as inferred. A report that says the wrapper was signalled (time limit, cancel, requeue) gives *unknown* instead, because the command's status then says nothing about the job's outcome.
   5. Bound, but no record anywhere: *unknown*.

   `sacct` prints the never-started tasks of an array (cancelled while still pending) as one row, e.g. `123_[4-9%10]`. The backend expands such a row to one record per task, and it asks `sacct` for each array as well as its tasks, because a query for `123_4` alone may not return that row. Without the expansion, those runs stay *unknown*.
   6. Not yet bound and younger than 10 minutes: *submitting*.
5. **Status** of a final state: `COMPLETED` with a `done` fact for this attempt (any restart) → `ok`. `COMPLETED` without it, when `done` is configured → `no_result`. `FAILED` → `error` (`setup` if the exit fact says setup failed). `TIMEOUT`, `OUT_OF_MEMORY`, `PREEMPTED`, `NODE_FAIL`, `CANCELLED*` → `timeout`, `oom`, `preempted`, `node_fail`, `cancelled`. The job row of `sacct` decides; step rows are ignored (a time limit shows as CANCELLED on the batch step, section 12). One exception: a `no_result` or `error` attempt whose exit fact records USR1 (`signal_before_end`: the command checkpointed and stopped) and that wrote no `done` fact → `timeout`, so `resubmit --status timeout --resume` picks it up (run 4, case `u`, folded as `no_result` before this rule). The exit fact's body is read only in that case, so folding finished runs does not read every exit fact.
6. **Requeues** keep the job id and raise the restart count. Facts carry `r<restart>`. A final observation for restart `r` never hides a later restart that `squeue` or `sacct` reports.

If two readers published different `obs` states for one restart (it should not happen, since both require `End` set), the fold uses the `sacct` row when available and otherwise the lexicographically first, and `doctor` reports the conflict.

**Which jobs `sacct` is asked about.** Every latest attempt's job is looked up in the queue (`squeue`). Accounting (`sacct`) is asked only when a newer state is possible: there is no `obs` fact yet, the last `obs` state is PREEMPTED or NODE_FAIL (SLURM may requeue), or an `exit` or `done` fact comes from a later restart than the last `obs`. Without that rule, a stored PREEMPTED would hide the COMPLETED of a requeued rerun that finished between two refreshes.

Ordering uses attempt and restart numbers only. Times are for display, the 10-minute recovery delay, and the age of an exit report.

### Why this is safe

- No file is modified or deleted, so there is nothing to race.
- Two submitters cannot both create attempt `n` of a run: one `link` wins; the loser drops that run and re-plans.
- An array is bound to exactly one outcome. If recovery voids a group whose `sbatch` was only slow, the submitter's own `bind` fails; it reads `void` and runs `scancel` on its job. If that `scancel` also fails, the job **fences itself**: the wrapper claims `bind` with its own array id at start, and when the existing bind is `void` or another job, it exits without running the command.
- Every fact a crashed process published is complete, because the body is written before the link.
- Readers that see a fact late only show older state. They never decide anything from a listing; every decision is a claim.

### Scale

About 2–4 facts per attempt plus 2 per array. A 10,000-run sweep is about 25,000 small files in one folder; listing 50,000 entries takes 14 ms on a compute node and 0.26 s on a login node with a cold cache (section 12, row 11). A fold reads intent bodies to compare spec hashes: about 1 ms each.

## 6. Submitting

`submit` is **incremental and idempotent**. It may stop at any point (Ctrl-C, a submission limit, a crash) and running it again continues where it stopped.

1. **Plan:** import the definition, fold state, choose runs: for `submit`, runs never submitted (or whose every attempt was void); for `resubmit`, the runs matching every selector given (`--runs`, `--status`, `--changed`); for `LoadedCollection.submit`, the runs the script passes. Active runs are skipped. Each chosen run gets the resources it will be submitted with: the project's defaults, the collection's and the run's resources, then `--set` (absolute values) or whatever the script gives (e.g. `r.resources.scaled(mem=1.5)`, from what the last attempt ran with).
2. **Group** the chosen runs by identical resources. Split groups larger than the cluster's `max_array_tasks`.
3. For each group, one at a time, with one random `token` per `submit` call:
   1. **Claim** `<run>~a<n>~intent` for each run. Runs whose claim fails are dropped.
   2. **Publish the manifest** of the runs that remain.
   3. **Render** the array script and its task file: absolute paths only, because SLURM runs a spooled copy. Per-task details (run, attempt, command, folders) go in the task file, which the script sources, because clusters cap the batch script's size (Misha: `max_script_size=50000` bytes).
   4. `mkdir -p` the log folders, then `sbatch --array=0-K%max_parallel --job-name=<collection>.<token>.g<g> --output=<logs>/_sbatch/%A_%a.out`.
   5. **Claim `bind`** = the array id. If the claim loses to `void`, run `scancel` on the array and report it. If it loses to the same id (the wrapper got there first), nothing to do.
   6. If `sbatch` refuses the job (a submission limit, an unknown partition), nothing was submitted, so `submit` voids the group at once; on a submission limit it stops and prints "N runs left; run `slurmkit submit` again later". If `sbatch` fails without a definite answer, the job may exist: the group stays unbound and recovery decides by looking it up. That covers the command not answering in time and the controller errors that can follow the job's creation ("Socket timed out on send/recv operation", "Zero Bytes were transmitted or received", "Unable to contact slurm controller"). Only the throttle and `Max*SubmitJob*` messages count as submission limits. The generic "Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)" is a refusal, and its message names both possible reasons.
4. **Finalizer:** if a notification route is set, submit one tiny job, `--dependency=afterany:<this call's array ids>`, named `<collection>.final`, that sends this submission's summary (section 7).

### The job wrapper

The rendered array script **is** the wrapper: SLURM signals only the batch script's own process, not its children (section 12, rows 10 and 13), so the wrapper must be that process. It reads its line of the manifest by `SLURM_ARRAY_TASK_ID`, then:

1. Claims `bind` with its own array id. If the bind is `void` or another job, it prints why and exits 0 without running anything.
2. Appends to `logs/<collection>/<run>/a<n>.log` (`mkdir -p` first), starting with a header line: run, attempt, restart, node, start time. If the collection sets `done`, it notes the `done` file's identity.
3. Installs its TERM, USR1 and INT traps, then runs `setup`. On failure, it publishes `exit~r<R>~setup` and exits 1. A signal that arrives before the command has started is kept, not forwarded:
   - TERM or INT means the job is ending. The wrapper does not start the command; it publishes `exit~r<R>~143` (or 130) with the signal and exits with that status.
   - USR1 (`signal_before_end` on a job shorter than the warning time, or during a long setup) is not sent on: the command starts with `SLURMKIT_STOP_REQUESTED=USR1` in its environment, and `slurmkit.job().stop_requested` is set from the start. A signal sent as the command starts can arrive before the program exists or has its handler, and is then lost or kills it (run 6).

   Before this, an early USR1 killed the batch shell with no exit fact (default action). Bash runs a trap only between commands, so a signal that arrives during a setup line is acted on when that line ends: a setup line still running `KillWait` (30 s) after a TERM is killed with no exit fact. Setup lines should be short (`module load`, `conda activate`).
4. Runs the command in the background in its own process group (`set -m`) and waits for it. While the command runs:
   - **TERM** (time limit, `scancel`, requeue, preemption) reaches only the wrapper. It forwards TERM once to the command's process group and keeps waiting, so the command can finish a checkpoint within `KillWait` (30 s on Misha). Without forwarding, the command gets no signal at all and is killed with SIGKILL.
   - **USR1**: if the collection sets `signal_before_end="10m"`, the script requests `--signal=B:USR1@600` and the wrapper forwards USR1 the same way. This is the hook for checkpoints that take longer than `KillWait`.
   - The command runs in a subshell. That subshell traps TERM, USR1 and INT with `exit $?`: bash runs a trap only after the foreground command returns, so the forwarded signal does not kill the subshell before the command finishes its checkpoint, and the subshell then exits with the command's status instead of starting the rest of a multi-command line (`a; b`). A trapped signal, unlike an ignored one, resets to its default in the programs the subshell starts. Found by the end-to-end tests: without the trap, the wrapper exited with 143 while the command was still checkpointing.
   - Each task's command is stored in the task file as a quoted string and run with `eval`, so a syntax error in one run's command (an unbalanced quote from a format-string param) fails that task alone, not every task that sources the file. An empty command is a definition error.
   - INT is forwarded too, so Ctrl-C reaches the command in `slurmkit run`.
   - The wrapper loops on `wait` until the command is gone, then takes its real exit status.
   - A command that runs `srun` receives TERM twice on a time limit: once from SLURM through its step and once forwarded. Signal handlers must be idempotent. `slurmkit.job()` provides one (`job.stop_requested`, a flag set by TERM or USR1).
5. Publishes `exit~r<R>~<status>` with the time and, if the wrapper received TERM or USR1, the signal in its body, and `done~r<R>` if the `done` file was created or changed. A failed publish is printed but does not change the status. The wrapper sends no notifications.
6. Exits with the command's status, so `sacct` shows FAILED with the right code. After a time limit or cancel, the job row still reads TIMEOUT or CANCELLED even when the command exited 0.

The wrapper never uses `$?` in an EXIT trap: on Misha it is 0 after `scancel`, a time limit or a requeue (section 12, row 6).

## 7. Notifications

- **One event: a submission's summary.** Each `submit`/`resubmit` call (or `LoadedCollection.submit`) adds one finalizer job when a notification route is set (`[submit] finalizer = false` turns it off). It depends `afterany` on that call's arrays, asks for 1 CPU, 1 GB and 15 minutes, with the collection's account and QOS and the partition from `[submit.finalizer]`, else the project's `[defaults]` (a collection's GPU partition may refuse CPU-only jobs), and runs `<python> -m slurmkit notify final <definition>:<name> --token <token>`.
  - It folds the collection until none of its submission's runs is active, asking again every 30 s for at most 10 minutes (accounting can lag the end of a job; a requeued task keeps the dependency waiting, section 12, row 14). Then it claims `notify~final~<token>` and the winner sends the summary: counts by status, up to 15 failed runs, the `resubmit --status …` command, how many runs of other submissions are still active, and a note when SLURM did not answer. The outcome is published as `notify~result~<hash>`.
  - Without SLURM commands (e.g. a test run), it sends nothing and says so.
  - `slurmkit notify final NAME` sends a summary of the whole collection by hand, unclaimed.
- **Nothing else is built in.** A message per failure, a digest, or "tell me when 90 % are done" is a script over `slurmkit.load(...)` (run by cron, or by an agent that polls `status --json`) or a `command` route. Draft 3 had a per-failure `job_failed` event sent by the wrapper (capped at five per submission), a login-node sending mode, and finalizers that re-submitted themselves; they were removed in draft 4 (decision 12).
- **Routes** are `[[notify.routes]]` tables in the user's `~/.config/slurmkit/config.toml` (personal, never in git, visible from compute nodes) and in the project's `.slurmkit/config.toml`; project routes add to the user's. Types: `slack` and `discord` (webhook URL), `webhook` (JSON POST of the event), and `command`: a shell command that receives the message on stdin and the details in `SLURMKIT_EVENT`, `SLURMKIT_SUBJECT`, `SLURMKIT_COLLECTION`, `SLURMKIT_TOKEN` and `SLURMKIT_EVENT_JSON`. Email (`mail -s "$SLURMKIT_SUBJECT" …`), ntfy, Pushover or a custom summarizer go through `command`. A URL is given as `url` or, to keep it out of files, `url_env` (an environment variable, which `sbatch` passes to jobs). URLs are secrets. A `url` must start with `https://` (checked when the config is read), and a `url_env` value is checked when sending. Listings and errors show only the host, and a `command` route only its program name: error text is scrubbed of the URL and its path before it is printed or recorded in a result fact. HTTP sends retry 429 and 5xx twice (honouring `Retry-After`) and connection failures twice, but not a request that timed out, which may have arrived; Discord messages are cut to 2,000 characters; one failing route does not stop the others.
- **No network on compute nodes.** Misha's compute nodes reach Slack, Discord and PyPI over HTTPS (section 12, row 12). On a cluster that blocks outbound HTTPS, use a `command` route that writes to a file or the cluster's mail, or set `[submit] finalizer = false` and poll.
- Guarantee: at most one summary per submission, because the send is a claim first. `status` shows recent outcomes and counts failed sends; `slurmkit notify routes` lists the routes and `slurmkit notify test` sends a test message to each.

## 8. Several clusters

Each cluster's checkout has its own `.slurmkit/state/` (not in git). To compare across clusters, commit `slurmkit results NAME -o results/<collection>-<cluster>.csv`. Merging state across clusters is out of scope for 1.0.

## 9. Command line and Python API

```
slurmkit init [--account A ...]    create .slurmkit/config.toml (flags only; no prompts)
slurmkit new PATH                  write a starter collection.py
slurmkit submit PATH [--runs ...] [--dry-run]
                                   submit runs never submitted, as arrays, plus a finalizer; safe to rerun
slurmkit run PATH RUN              run one run locally, in the foreground, with the same wrapper (debugging;
                                   records nothing, results go to a scratch folder unless --real-results)
slurmkit status [NAME|PATH]        one line per collection, or a summary of one
slurmkit show NAME [--status ...]  per-run table: status, attempt, job, runtime, exit, metrics
slurmkit logs NAME RUN [--tail N]  the run's latest attempt log
slurmkit resubmit NAME [--runs ...] [--status ...] [--changed] [--set KEY=VALUE ...] [--resume] [--dry-run]
slurmkit cancel NAME [--runs ...]
slurmkit results NAME [-o runs.csv]   params + status + metrics, CSV or JSON
slurmkit notify routes|test|final
slurmkit doctor                    check this cluster's assumptions (section 11)
```

Every command accepts `--json`. Errors are one line; usage errors exit 2. Nothing is resubmitted automatically.

- **NAME or PATH.** Commands that take a collection accept its definition file (`PATH`, or `PATH:NAME` when the file defines several) or its name. A name is found through the definition file recorded in the collection's latest manifest (relative to the project root). If the file moved, passing its path once works, and the next submission records the new path. `status` with no argument lists every collection with state.
- **One name, one file.** A path whose collection name is already recorded for another file is refused (by every command that takes a path, and by `submit`) while that other file still exists and still defines the name: both would share one state folder. Once the old file is gone or no longer defines the name, it counts as a move.
- **`resubmit`** submits a new attempt of the runs that match every selector given: `--runs a,b`, `--status timeout,oom` (any status, or `failed` for every final status but `ok`), `--changed`. At least one is required. `--set mem=64G time=08:00:00` gives absolute resources for the new attempts (over the definition's); `mem=x2` is refused with a pointer to the Python API, which scales from what each run's last attempt had. `--resume` marks the attempts as resuming.
- `cancel` asks for confirmation (`--yes` without a terminal). Runs whose group is still unbound are cancelled by voiding the group, only if every run in it is selected; if the group was bound meanwhile, its tasks are cancelled by job id. Finalizers are left to send the summary. Runs removed from the definition while they still run are cancelled too. When SLURM cannot be asked, `cancel` cancels nothing and says so.
- `submit --dry-run` and `resubmit --dry-run` show the arrays and record nothing (no observations, no recovery). They replace draft 3's `plan` command.
- `show` takes `--status ok,failed,active,timeout,…`, `--runs` (unknown ids are an error), `--params` (a column per param) and `--metrics N`; `logs` prints the latest attempt's log followed by the scheduler's own messages for the task (time limit, OOM), or `--path`.
- `results` writes CSV or JSON (by `--format` or the output file's extension): collection, run, status, slurm_state, exit code, attempt, restart, job, times, runtime, changed, results folder, log, then `param.*` and `metric.*` (from the `metrics` file in the run's results folder, only if the latest attempt wrote it: files written by `slurmkit.job()` record their attempt, and an earlier attempt's metrics are not shown; run 6).
- `submit` warns when the definition file is named like a standard-library module (`collections.py`, `json.py`), which breaks `python` started in its folder (section 12, run 4).

### Scripting: `slurmkit.load`

Anything beyond the selectors above is a short script. `slurmkit.load(NAME_OR_PATH)` returns the definition and the folded state:

```python
import slurmkit

c = slurmkit.load("lr-sweep-v1")
c.runs            # run views in definition order: id, params, status, slurm_state, exit_code, signal,
                  # attempt, restart, job_id, changed, resources (as last submitted), log, log_tail(),
                  # results_dir, metrics, runtime
c.frame()         # the results rows as a pandas DataFrame indexed by run

# Out of memory: 1.5x what the last attempt had (8G -> 12G -> 18G on repeated failures).
c.submit([r for r in c.runs if r.status == "oom"], resources=lambda r: r.resources.scaled(mem=1.5))

# Timeouts: resume from the checkpoint with twice the time, at most 4 attempts.
c.submit([r for r in c.runs if r.status == "timeout" and r.attempt < 4],
         resources=lambda r: r.resources.scaled(time=2), resume=True)

# Decide from the log: a CUDA out-of-memory error is an `error` to SLURM.
cuda = [r for r in c.runs if r.status == "error" and "CUDA out of memory" in r.log_tail(200)]
c.submit(cuda, resources={"gpus": "h100:1", "partition": "gpu_h100"})
```

- `submit(runs, resources=None, resume=False, dry_run=False)` submits a new attempt of each run (run views or ids) in as few arrays as possible, with one finalizer. `resources`: `None` uses the definition's; a `Resources` is used as given; a dict sets fields over the definition's; a function of the run returns one of these. Active runs are skipped. It returns a report (`str(report)` describes it) and refreshes `c`.
- `Resources.scaled(mem=, time=)` multiplies (rounding memory up to whole MB and time up to whole seconds); `Resources.replace(**fields)` sets fields.
- Params are changed in the definition, not per attempt: edit the file, then `resubmit --changed` (decision 13). The definition stays the single source of a run's params, so results and the `changed` check stay consistent.

## 10. Package layout (full rewrite)

```
slurmkit/
  define.py      Collection, Run, Resources, grid, command rendering, spec hashing
  load.py        import a collection file
  project.py     the project root, .slurmkit/config.toml, where state and logs live
  facts.py       fact names: build and parse
  store.py       publish, claim, names, read
  fold.py        pure function: definition + facts + observations -> run states
  tracker.py     refresh: query the scheduler, fold, recover, keep final states
  protocol.py    claim, manifest, bind, void, recovery
  backend/       slurm.py (sbatch/squeue/sacct/scancel), local.py (processes), fake.py (tests)
  render.py      the array script (the job wrapper) and its task file
  submit.py      plan (new runs, chosen runs, selectors), group, submit, finalizer
  finalizer.py   the job that sends a submission's summary
  notify.py      routes, the summary, claims, sending
  results.py     slurmkit.load(): run views, submit(), rows, CSV/JSON, DataFrame
  workspace.py   NAME or PATH -> collection
  runner.py      slurmkit run
  job.py         runtime helper used inside jobs
  doctor.py      cluster checks
  ui.py          plain text, ANSI colour, tables
  cli.py         thin command layer: argparse, --json
```

**Dependencies:** none required. Python ≥ 3.10; `tomli` only on 3.10 (`tomllib` is in the standard library from 3.11); HTTP through `urllib`. `pandas` is optional, for `.frame()`. The job helper and the finalizer run inside each experiment's own environment, so installing slurmkit must never conflict with a project's packages.

Tests:

- `fold` is tested with generated interleavings of claims, crashes and scheduler observations, without a filesystem or scheduler.
- `store` is tested with real processes racing on one folder.
- The wrapper is tested with real signals.
- End-to-end tests use the fake SLURM.

## 11. Assumptions to verify per cluster (`slurmkit doctor`)

1. `link` is exclusive across login and compute nodes.
2. New files appear in other nodes' listings within seconds.
3. Node clocks agree within a minute.
4. `--dependency=afterany` fires after arrays end, including cancelled and requeued jobs.
5. Requeued jobs keep their id and set `SLURM_RESTART_COUNT`.
6. On a time limit, `scancel` or requeue, the wrapper (the batch script) receives TERM, forwards it, and records the command's real status.
7. Job names are searchable with `sacct --name`.
8. Compute nodes can reach the notification endpoints (the finalizer sends from one).
9. Listing a folder of 50,000 entries takes under a second.
10. The submission-rate limit and how an array counts toward it (read from `SchedulerParameters`; the error text is recognised by `submit`).

`doctor` runs the login-node checks directly and submits one small two-node job for the rest (a few minutes on an idle partition).

## 12. Results on Misha

Three probe runs on 2026-11-19 (Slurm 24.11.7, GPFS project space, partition `day`, CPU-only jobs, 30 submissions in all). Scripts: `skprobe.py`, `trapbody.sh`, `submit_all.sh`, `submit_slot.sh` (run 1); `wrapper.sh`, `child.py`, `bigdir.py`, `submit_probe2.sh` (run 2); `wrap3.sh`, `submit_probe3.sh` (run 3). Each claim below was checked against `sacct` and the files the jobs wrote.

| # | Assumption | Result | Consequence for the design |
|---|---|---|---|
| 1 | `link` and `O_EXCL` are exclusive across nodes | Slotted race: 9 contenders (4 on each of two compute nodes, 1 on the login node) tried the same name at the same instant, 15 ms apart, about 1,385 names per method. Wins were split across all three nodes (`link`: 66 / 1,014 / 304; `O_EXCL`: 255 / 595 / 535). **0 double wins, 0 files whose content disagreed with the winner**, for both methods. (A first, unslotted race let one node run ahead, so it did not test cross-node contention.) | Claims by `link` are safe on Misha. Keep `link` (it also guarantees the body is complete before the name appears) |
| 2 | New files are visible on other nodes quickly | Round trip between two compute nodes through `listdir` polling: p50 12 ms, p95 15 ms, max 21 ms, 0 misses in 200 rounds | No caching delay to design around; a fold sees facts within milliseconds |
| 3 | Clocks agree | File mtime minus node clock: under 2 ms on both nodes | Clocks are fine for display and the 10-minute recovery delay; still not used for ordering |
| 4 | `afterany` | Fired 3 s after the last array task ended; the finalizer's own `sacct` showed all 3 tasks final (COMPLETED, FAILED 3, COMPLETED). Also fired when the dependency was cancelled while running, and when it was cancelled while still pending (never started) | The finalizer design works, including after `slurmkit cancel` |
| 5 | Requeue | `scontrol requeue`: `sacct -D` shows a REQUEUED row (Restarts 0), then the rerun under the **same job id** (Restarts 1), started 2.5 min later. `SLURM_RESTART_COUNT` is unset on the first run and 1 on the rerun. Without `--open-mode=append` the rerun truncated the log | Facts per restart (`r0`, `r1`, …); restart = `SLURM_RESTART_COUNT` or 0; append-mode logs |
| 6 | Which kills run the job's EXIT trap | The EXIT trap ran after `scancel`, a time limit and a requeue, but `$?` in it was **0** each time. Only an explicit TERM trap saw the signal (143). After an OOM kill, the batch script continued (the child got 137) | The wrapper records the command's own status; never `$?` from an EXIT trap |
| 7 | Job name and comment in accounting | `sacct --name=<collection>.<token>` finds the job. `--comment` is not stored (`AccountingStoreFlags=job_env,job_script`) | Token in the job name; recovery by `sacct --name` |
| 8 | Missing `--output` folder | The job ran and finished COMPLETED; its output was silently lost | Create log folders before every `sbatch` |
| 9 | Cost | Publish (write, fsync, link, unlink): p50 1.3 ms, p95 1.6 ms, max 230 ms. Listing 2,000 files: 0.6 ms. Reading 500 small files: 9 ms | 10,000 facts cost about 15 s to write in total (spread over many jobs) and milliseconds to list |
| 10 | Who receives TERM / USR1 (run 2, wrapper started from `--wrap`) | On a time limit, `scancel` and requeue, only the batch shell got the signal; it died, and the wrapper and its Python child were then SIGKILLed with no trap run and no fact written. `--signal=B:USR1@90` likewise killed the batch shell (job FAILED, signal 10). A command started with `srun` did get TERM on the time limit and finished its 5 s checkpoint (step COMPLETED) | The wrapper must be the batch script itself, trap TERM and USR1, and forward them (row 13) |
| 11 | Large folder | 50,000 publishes from one job: 71 s (1.4 ms each). Listing 50,000 entries: 14 ms on the compute node, 0.26 s on the login node (cold), 18 ms (warm) | One flat state folder per collection is fine at 10,000-run scale |
| 12 | Network from compute nodes | HTTPS to Slack (302), Discord (200) and PyPI (200) works | Notifications can be sent from jobs |
| 13 | Wrapper as the batch script | Run 3: the wrapper as the batch script, with and without forwarding to the command's process group. Without forwarding (same or own process group), the wrapper's TERM trap ran but the Python child never got a signal and was SIGKILLed 29 s later (batch step CANCELLED, signal 9). With forwarding, the child got one TERM (two under `srun`), finished its checkpoint, and the wrapper published the real exit status, for a time limit, `scancel` and requeue (the r0 exit fact was recorded before the rerun). With `--signal=B:USR1@90`, the forwarded USR1 led to a checkpoint and exit 3, and `sacct` showed FAILED 3:0 | Wrapper = batch script; trap TERM and USR1; forward once to the command's process group; idempotent handlers |
| 14 | `afterany` on a requeued job | The dependent job waited for the rerun to finish (it started 1 s after the rerun's end), not for the requeue | The finalizer sees the requeued attempt's final state |

Also seen (run 2): an array task's exit status reached `sacct` (FAILED 2:0) through the wrapper; `--open-mode=append` kept both runs' output of a requeued job; a background command of a non-interactive bash has SIGINT ignored (under `srun` it does not).

Also seen: `sacct` reports a time-limit kill as TIMEOUT on the job row and CANCELLED (signal 15) on the batch step, an OOM kill as OUT_OF_MEMORY (exit 0:125), and a user cancel as `CANCELLED by <uid>`. The job row is authoritative. Array tasks get their own `SLURM_JOB_ID`; facts use `<array id>_<task>`, which `sacct` accepts. Limits: `jobs_per_user_per_hour=200`, `max_array_tasks=10000`, `MaxArraySize=100001`, `KillWait=30s`. The hourly limit is enforced by YCRC's `ycrc_throttle` submit plugin with the `jobs_per_user_per_hour` parameter of upstream Slurm's `job_submit/throttle`. The upstream plugin counts once per submission (an array counts once), drains 20 every 6 minutes, and rejects with "Reached jobs per hour limit" ([source](https://raw.githubusercontent.com/SchedMD/slurm/master/src/plugins/job_submit/throttle/job_submit_throttle.c)). YCRC's source is not public, so this is likely but not verified for Misha.

### Run 4: the 1.0 implementation (2026-11-20)

Run 4 tested the implementation itself, not a prototype. It covered three collections and 13 runs, and used 8 submissions. Four came from `submit()` with `SlurmBackend`, three were hand-built fencing cases, and one was a resubmit. Every job used the rendered wrapper and task file. The scripts were about 5.5 KB; task files ranged from 0.5 to 1.9 KB. Runs 1–3 used separate scripts; run 4 used the package's `submit()`, `refresh()` and `plan_resubmit()`, driven by `check.py`. Each row was checked against `sacct`, the fact files, the per-attempt logs and the results folders.

| Case | Outcome | Folded as |
|---|---|---|
| `ok`: writes the done file | COMPLETED 0:0; done fact `r0` | final, ok |
| `fail`: exit 3 | FAILED 3:0; exit fact 3 | final, error, exit 3 |
| `nodone`: exit 0, no done file | COMPLETED 0:0; no done fact | final, no_result |
| `setup_fail`: setup line 2 fails | Log: "setup line 2 failed"; exit fact `setup`; FAILED 1:0 | final, setup |
| `cancel_me`: `scancel` | Wrapper forwarded TERM; the program checkpointed and exited 0; exit fact has signal TERM; `CANCELLED by <uid>` | final, cancelled |
| `requeue_me`: `scontrol requeue` | r0: TERM forwarded, checkpoint, exit fact r0. r1 started 2 min later with `resuming` set, finished, and wrote its done fact at r1. Both runs are in `a1.log` | final, ok, restart 1 |
| `slow`: 1-minute limit | TERM arrived at 83 s (Slurm checks limits about every 30 s); checkpoint; exit fact with signal TERM; TIMEOUT | final, timeout |
| `stubborn`: ignores TERM | TERM forwarded and ignored; killed after KillWait; no exit fact | final, timeout (from `sacct` alone) |
| `u`: `signal_before_end="60s"` on a 3-minute limit | USR1 at 113 s; checkpoint; COMPLETED 0:0 | final, no_result (`timeout` since draft 4: the exit fact records USR1 and no done fact) |
| Resubmit of the timeouts (draft 3's `retry={"timeout": {"time": "x3", "resume": True}}`) | One array with `--time=00:03:00`; attempt 2 of both runs was marked `resuming`. `slow` finished with a done fact; `stubborn` timed out again | ok (attempt 2); timeout (attempt 2) |
| Group voided before `sbatch` | Job printed "was cancelled or belongs to another job; not running" and exited 0; no exit fact, no results folder | new (attempt void) |
| `sbatch` but no bind (submitter "crashed") | The job bound itself and ran | final, ok |
| Held job, no bind; refresh with delay 0 | Recovery found it by job name in `squeue` and bound it; after `scontrol release` the job accepted that bind and ran | final, ok |
| Manifest, no job; refresh with delay 0 | Recovery asked `squeue`/`sacct`, found nothing, voided the group | new (attempt void) |

After the folds, planning new runs chose nothing. It listed the completed runs and pointed each failed run to `resubmit` with its cause. No warnings were raised.

One problem outside slurmkit came up: a definitions file named `collections.py` in the working directory shadowed the standard library module, so `python3` failed while starting. Files are now named `sweeps.py`, and `doctor` or the loader should warn about such names.

### Run 5: commands and notifications (2026-11-20)

Run 5 used only the command line (code at `3645b87`), in a fresh project made by `slurmkit init`. The project had one `command` notification route. The route wrote each message to a file, together with the sending node and its HTTP status from `hooks.slack.com`. The sweep was one collection of 16 runs, and the check used 10 submissions:
- `doctor --job`;
- `submit`: 3 arrays and a finalizer;
- `resubmit`: 3 arrays and a finalizer.

A helper cancelled one task and requeued another 20 s after each started. Each row was checked against `sacct`, the logs, the results folders and the message files.

| Case | Round 1 | Round 2 (`resubmit --cause timeout,oom,error,no_result`; `--status` since draft 4) |
|---|---|---|
| `doctor --job` | All checks ok, with the limits read from `scontrol`. The test job completed on a compute node in 5 s | |
| 9 grid runs | COMPLETED; ok; metrics in `results` | |
| `fail_a`, `fail_b`: exit 3 | FAILED 3:0; error; one `job_failed` message each, with the log tail | Attempt 2: error again; a new message each |
| `nodone` | COMPLETED; no_result; no message (exit 0) | Attempt 2: no_result again |
| `oom`: 900 MB under a 500M limit | OUT_OF_MEMORY 0:125; oom, exit 137. A `job_failed` message was sent ("exit 137"). `logs` shows SLURM's "oom_kill event" line | The retry rule gave `--mem=1500M`: COMPLETED; ok |
| `cancel_me`: `scancel` | TERM forwarded; checkpoint after 34 s; cancelled; no message | Not resubmitted |
| `requeue_me`: `scontrol requeue` | r0 checkpoint; r1 `resuming`; ok, restart 1; no message | |
| `slow`: 1-minute limit | TERM at 77 s; checkpoint; timeout; no message | The retry rule gave `--time=00:03:00`. Attempt 2 started with `resuming` set and finished; ok |
| Finalizer | Waited for all 3 arrays, including the requeued task's rerun, and ran 1 s after the last task ended. It sent one summary: "10 ok, 6 not ok", the 6 failed runs and the resubmit command | A second summary for the new attempts: "12 ok, 4 not ok" |

The compute nodes reached Slack (HTTP 302 from every sending node). A real Slack webhook was not used. `status`, `show`, `logs` and `results` (CSV) agreed with `sacct` for every run. `--cause` accepts a comma list and a space list. Run 5 used draft 3's `retry` rules and `job_failed` messages, which draft 4 removed (decisions 10 and 12).

Small issues found, all fixed after the run (2026-11-22):
1. A definition file that assigned its collection to a name other than `COLLECTION` failed with "defines neither COLLECTION nor COLLECTIONS". **Fix:** without either name, the file's one module-level `Collection` is used. With several, the error names the variables and asks for `COLLECTIONS` (section 4).
2. `resubmit --dry-run` did not say which runs will resume. **Fix:** plans print "N marked resuming: …".
3. The `job_failed` message for an OOM said only "exit 137". **Fix:** a status above 128 reads as its signal, e.g. "exit 137: killed by SIGKILL, often out of memory". The wrapper cannot see the cause itself. (Moot since draft 4: no `job_failed` messages; the summary uses SLURM's state, `oom`.)
4. The results CSV put a param that only a later run has (`param.alloc_mb`) after the metric columns. **Fix:** columns are base fields, then every `param.*`, then every `metric.*`, in the CSV, the JSON and `frame()`.
5. Failure causes were listed in different orders in `status` and in the final summary. **Fix:** both use one order, `fold.STATUS_ORDER`.

### Run 6: draft 4 (2026-11-25)

Run 6 checked the draft-4 changes on Misha (code at `7507a2a`, plus the fix below for round 3), in a fresh project with one `command` route that wrote each message to a file. Two collections: `s6` (7 runs, `signal_before_end="60s"`, `done` set) and `s6b` (3 runs, `max_parallel=1`). A helper requeued, cancelled and signalled tasks once they ran. 14 submissions in three rounds:
- round 1: `submit` (4 arrays, 2 finalizers);
- round 2: a script, `c.submit(oom, resources=lambda r: r.resources.scaled(mem=1.5))`, and `resubmit s6 --status timeout --resume --set time=00:04:00` (2 arrays, 2 finalizers);
- round 3: the same script again, and `resubmit s6 --runs early_usr1` (2 arrays, 2 finalizers).

Each row was checked against `sacct`, the facts, the logs, the results folders and the message files.

| Case | Outcome | Folded as |
|---|---|---|
| `ok1`, `ok2` | COMPLETED; done facts | ok |
| `oom`: 900 MB | 500M: OUT_OF_MEMORY 0:125. Script: 750M (1.5 × the last attempt): OUT_OF_MEMORY again. Script again: 1125M: COMPLETED | oom, oom, ok (attempt 3) |
| `usr1`: 2-minute limit, `signal_before_end="60s"` | USR1 at 54 s; checkpoint; exit 0; COMPLETED 0:0; exit fact with signal USR1, no done fact | **timeout** (the draft-4 rule; run 4 folded this as `no_result`). `resubmit --status timeout --resume --set time=00:04:00`: attempt 2 resumed and finished; ok |
| `requeue_me`: `scontrol requeue` 20 s in | r0 checkpoint on TERM; r1 resuming; COMPLETED, restart 1 | ok, restart 1 |
| `early_term`: `scancel` during a 45 s setup | Wrapper did not start the command; exit fact 143 with signal TERM; CANCELLED | cancelled |
| `early_usr1`: `scancel --signal=USR1 --batch` during a 45 s setup | Round 1 (code at `7507a2a`): the USR1 was sent on as the command started, reached only the subshell before the program existed, and was lost; the program ran to the end: ok. **Fix:** the command starts with `SLURMKIT_STOP_REQUESTED=USR1` (section 6). Round 3: "stop already requested"; checkpoint at once; exit 0 | ok (round 1, wrong); timeout (round 3) |
| `s6b`: array cancelled while tasks 1–2 were pending | `sacct` printed one row `3976909_[1-2%1]`, expanded to both tasks | cancelled ×3 |
| Finalizers | One per submission; each started 1–17 s after its arrays ended (the round-1 one 1 s after the requeued rerun), and none had to wait for accounting, claimed its token and sent one message: 6 messages for 6 submissions. Summaries listed counts, failed runs, the `resubmit --status` command and "N run(s) of other submissions are still active" when another submission was running | |

Also seen:
- A signal that arrives during a setup line is acted on only when the line ends: `early_term`'s TERM came at 15 s into the 45 s `sleep` and was handled 28 s later, 2 s before `KillWait` would have ended it with SIGKILL and no exit fact. Section 6 now says setup lines should be short.
- The results folder is per run, not per attempt, so after `early_usr1`'s timed-out attempt 2, `show` and `results` still listed the metrics written by attempt 1. **Fix:** metrics are shown only when the latest attempt wrote them (the file records its attempt, `_slurmkit.attempt`).

### Run 7: the documentation walkthrough (2026-11-28)

Run 7 followed `examples/demo_project/README.md` on Misha, in a fresh copy with slurmkit installed from the working tree into a venv: `init`, `doctor`, `run`, `submit` (array 4024916: 4 ok, 4 `NameError`), the fix, `resubmit --status failed` (array 4024949: 4 ok), `results`. Every status, exit code and metric matched `sacct` and the `final.json` files, and the Getting started page now shows this output. `doctor --job` crashed with a `TypeError`: the draft-4 change to `plan_new` had missed its call in `doctor.py`, and no test covered the job check. **Fix:** the call passes the project, and a test runs the job check with the local backend. After the fix, the test job (array 4025005) completed on a compute node and its log arrived. 3 submissions.

## 13. Risks and open questions

- **Submission limits.** Misha allows 200 submissions per user per hour. Upstream Slurm's throttle counts an array once, and YCRC's plugin is probably the same (section 12). If it counted tasks, incremental `submit` would still finish a large sweep, slowly.
- If `link` is not exclusive on some filesystem, `mkdir` is the fallback claim (exclusive on every POSIX filesystem, including NFS).
- The finalizer is an extra job per `submit` call (only when a route is set).
- A run whose command ignores TERM loses up to `KillWait` of work on a time limit; `signal_before_end` is the documented fix.
- Known gaps, accepted for 1.0 (review of 2026-11-24, low severity):
  - A finalizer killed between its claim and its send (e.g. its time limit) leaves a claim with no result: that summary is lost. `notify final NAME` resends by hand.
  - When every group of a submission was uncertain (`sbatch` gave no definite answer), there is no array id to depend on, so no finalizer is submitted.
  - A format-string command inserts param values as written; values with spaces or quotes need quoting in the template (or a list or callable command).
  - The fold's handling of two rare orders: a setup exit fact from an old restart with no scheduler record, and an `obs` fact that hides an exit fact of a later restart until `sacct` reports that restart.
  - A `done` file written at restart 0 by a job killed before the wrapper published its fact counts only if a later restart rewrites it.

## 14. Decisions

| # | Question | Decision |
|---|---|---|
| 1 | Where state and logs live | `.slurmkit/` in the checkout, with `state_dir` / `log_dir` overrides; `init` and `doctor` warn when the checkout is under `$HOME` (section 5) |
| 2 | Params → command-line flags | `flags="kebab"` by default, also `"as_is"` and `"hydra"`; `False`/`None` omitted; format string or callable for anything else (section 4) |
| 3 | COMPLETED without the `done` file | Failed, cause `no_result`; the file counts only if this attempt created or changed it (section 4) |
| 4 | Terminal output | Plain text with ANSI colour, plus `--json`; no Rich |
| 5 | Notification routes | Slack, Discord, webhook and `command`; no email route, no AI callback (section 7) |
| 6 | Dependencies | None required; argparse, urllib, TOML config; Python ≥ 3.10 (`tomli` on 3.10); `pandas` optional (section 10) |
| 7 | Branches and release | 0.2 is not released. 1.0 is built on a `slurmkit-1.0` branch from the 0.2 branch tip, replacing `src/slurmkit`; merged into `main` and tagged `v1.0.0` when done. Projects that use 0.1.x (`transformer-theories-survey-eval`) pin `slurmkit<0.2` until they are ported |
| 8 | How a collection name finds its definition (2026-11-20) | The definition file's path is recorded in every intent and manifest; a name resolves through the latest manifest; a path always works (section 9) |
| 9 | Where notification routes live (2026-11-20) | `[[notify.routes]]` in `~/.config/slurmkit/config.toml` and in the project config (added to the user's); `url` or `url_env` per route (section 7) |
| 10 | Retry policy (2026-11-25) | No `retry` table, multiplier strings (`mem="x1.5"`) or `max_attempts` in the definition. They could not see the previous attempt (repeated OOMs never got more memory), the log or the exit code. Instead, every attempt records its resources, and `slurmkit.load(...)` gives run views and `submit(runs, resources=..., resume=...)`; `resubmit` keeps simple selectors that combine (`--runs`, `--status`, `--changed`) and absolute `--set` (sections 6 and 9) |
| 11 | One status vocabulary (2026-11-25) | One `status` word everywhere, plus the raw `slurm_state`; `--status` on `show` and `resubmit` (section 3) |
| 12 | Notifications (2026-11-25) | One summary per submission from its finalizer, claimed once; no `job_failed` messages, no login-node sending mode, no re-chained finalizers (section 7) |
| 13 | Per-attempt params (2026-11-25) | No: params come from the definition only; edit it and `resubmit --changed` (section 9) |
| 14 | Two files, one collection name (2026-11-25) | Refused while the recorded file still exists and defines the name; otherwise a move (section 9). A USR1 stop without a `done` fact is `timeout`, and `signal_before_end` needs `done` (section 5). Also removed: `plan` (use `--dry-run`), `init` prompts, `Run.tags`, `Collection.description`, done-file skipping, TSV |

## 15. Delivery plan

1. **Core:** `define`, `store`, `fold`, fake backend. `fold` tested with generated interleavings of claims, crashes and scheduler states; `store` with real processes racing on one folder.
2. **Submission:** rerunnable `submit`, recovery, the wrapper, the local backend and `slurmkit run`; end-to-end tests on the fake SLURM.
3. **Commands and notifications:** `status`, `show`, `logs`, `results`, `cancel`, `resubmit`, the finalizer, routes; then `doctor` from the probe scripts.
4. **Misha check:** a 20-task CPU sweep exercising timeout → resume, OOM → more memory, cancel, requeue, the finalizer and a test Slack webhook; results checked against `sacct`. Done as run 5 (section 12), except for a real Slack webhook.
5. **Simplification** (draft 4, 2026-11-25): the Python API, simple `resubmit`, one status word, one summary per submission. Checked on Misha as run 6 (section 12).
6. **Pilot:** port one `transformer-theories-survey-eval` sweep.
7. **Release:** docs, agent skill, showcase site, `v1.0.0`.
