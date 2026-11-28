# Tracking and resubmitting

The examples on this page use a 6-run collection, `width-sweep` (3 widths × 2 seeds), after its first submission: 3 runs succeeded, the two widest hit their time limit, and one finished without writing its results.

## Statuses

Every run has one status word. It is the same in every command, in `--json` output, in `results` and in the Python API.

| Status | Meaning |
|---|---|
| `new` | never submitted |
| `submitting` | being submitted right now (or a submission was interrupted; the next command sorts it out) |
| `pending` | queued |
| `running` | running |
| `finishing` | the job ended, and SLURM has not recorded how yet |
| `unknown` | slurmkit cannot tell (SLURM has no record and the job left none) |
| `ok` | exited 0 and wrote its `done` file (or exited 0, without `done`) |
| `no_result` | exited 0 without writing its `done` file |
| `error` | the command exited with a non-zero code |
| `setup` | a `setup` line failed; the command never started |
| `timeout` | hit the time limit, or stopped after USR1 from `signal_before_end` without writing its `done` file |
| `oom` | ran out of memory |
| `preempted` | stopped for a higher-priority job, and not requeued |
| `node_fail` | its node failed |
| `cancelled` | cancelled (by `slurmkit cancel`, `scancel` or an administrator) |

Two names stand for groups: `failed` is every final status but `ok`, and `active` is `submitting`, `pending`, `running` and `finishing`. The raw SLURM state (`TIMEOUT`, `OUT_OF_MEMORY`, …) is kept as `slurm_state` in `--json`, `results` and the Python API.

Statuses come from SLURM (`squeue`, then `sacct`) and from small files the job wrapper writes: how the command exited, which signal arrived, whether the `done` file was written. Once a run's status is final, slurmkit stops asking SLURM about it.

## Status of a collection

```bash
slurmkit status
```

```text
collection   runs  status
lr-sweep     8     8 ok
width-sweep  6     3 ok, 1 no_result, 2 timeout
```

With a name, `status` lists the failed runs and the command that resubmits them:

```bash
slurmkit status width-sweep
```

```text
width-sweep  (experiments/width-sweep/collection.py)
  6 runs: 3 ok, 1 no_result, 2 timeout
  no_result: w256-s1
  timeout: w1024-s0, w1024-s1
  resubmit: slurmkit resubmit width-sweep --status no_result,timeout
```

It also warns when runs changed since their submission, when `HEAD` moved while runs are queued or running, and when a notification failed to send.

## One row per run

```bash
slurmkit show width-sweep --params
```

```text
run       status     att  job  time  exit  width  seed  acc
w256-s0   ok         1    1_0  1s    0     256    0     0.826
w256-s1   no_result  1    1_1  1s    0     256    1
w512-s0   ok         1    1_2  0s    0     512    0     0.851
w512-s1   ok         1    1_3  0s    0     512    1     0.861
w1024-s0  timeout    1    1_4  7s          1024   0
w1024-s1  timeout    1    1_5  7s          1024   1
```

`att` is the attempt, `job` the SLURM job id of that attempt (`array_task`), `time` how long it ran, and `exit` the command's exit code. The last columns are the first metrics from the run's `metrics` file (`--metrics N` shows more or fewer).

| Option | Shows |
|---|---|
| `--status failed` | only runs with these statuses (`ok`, `failed`, `active`, `timeout`, …; several allowed) |
| `--runs w256-s1 w512-s0` | only these runs (an unknown id is an error) |
| `--params` | one column per param |
| `--metrics N` | up to `N` metric columns (default 4) |
| `--json` | everything, for scripts |

## Logs

```bash
slurmkit logs width-sweep w256-s1
```

```text
=== slurmkit width-sweep run=w256-s1 attempt=1 restart=0 job=1_1 node=node07 start=2026-11-27T17:09:33
training width=256 seed=1 attempt=1
eval set not found; skipping evaluation
=== slurmkit exit=0 end=2026-11-27T17:09:33
```

The log is the latest attempt's output and errors, framed by the wrapper's own lines: which run, attempt and node, the exit code, and any signal it passed on (`slurmkit: received TERM at …, forwarding to the command`). On SLURM, `logs` then adds what the scheduler recorded for the task (a time limit, an out-of-memory kill). `--tail N` prints the last `N` lines, `--attempt N` an earlier attempt's log, and `--path` only the file's path.

## Resubmitting

`resubmit` submits a new attempt of the runs that match **every** selector you give. At least one is required.

| Selector | Runs |
|---|---|
| `--status timeout oom` | with these statuses (`failed` for every final status but `ok`) |
| `--runs w1024-s0 w1024-s1` | these ids |
| `--changed` | whose definition changed since their last submission |

Runs that are still queued or running are skipped. Two options change the new attempts:

- `--set KEY=VALUE ...` sets resources over the definition's: `--set time=08:00:00 mem=64G partition=bigmem`. Values are absolute; to scale what each run last had (1.5 times its memory), use [Scripting](scripting.md).
- `--resume` marks the new attempts as resuming: `slurmkit.job().resuming` is True in them, so they load their checkpoint.

`--dry-run` shows what would be submitted and records nothing:

```bash
slurmkit resubmit width-sweep --status timeout --set time=08:00:00 --dry-run
```

```text
width-sweep  (6 runs)
  would resubmit 2  (2 timeout) in 1 array(s):
    --account=my-lab --partition=day --time=08:00:00 --mem=16G --gpus=h100:1  ×2  w1024-s0, w1024-s1
```

Without `--set`, a new attempt gets the definition's resources, not the ones the last attempt was given. To keep a change for good, edit the definition.

## Attempts and restarts

Each `submit` or `resubmit` of a run is a new **attempt**, numbered 1, 2, 3, … per run. `show`, `status` and `results` describe the latest attempt; earlier attempts' facts and logs are kept (`logs --attempt N`).

A **restart** is SLURM running the same attempt again, after a requeue or a preemption with requeue. The attempt number stays the same, `SLURMKIT_RESTART` goes up, and `slurmkit.job().resuming` is True. slurmkit does not requeue anything itself.

## When the definition changes

Edit the definition so that runs would run differently (other params, command, resources, `setup`, results folder or `done`), and `status` and `show` say so:

```text
$ slurmkit status width-sweep
width-sweep  (experiments/width-sweep/collection.py)
  6 runs: 4 ok, 1 no_result, 1 cancelled
  no_result: w256-s1
  cancelled: w1024-s1
  resubmit: slurmkit resubmit width-sweep --status no_result,cancelled
  6 run(s) changed since submission (slurmkit resubmit width-sweep --changed)
```

```text
$ slurmkit show width-sweep
run        status     att  job  time   exit  acc
w256-s0*   ok         1    1_0  1s     0     0.826
w256-s1*   no_result  1    1_1  1s     0
w512-s0*   ok         1    1_2  1s     0     0.851
w512-s1*   ok         1    1_3  1s     0     0.861
w1024-s0*  ok         2    2_0  1m01s  0     0.902
w1024-s1*  cancelled  2    2_1
* changed since its last submission
```

`resubmit --changed` reruns them, and combines with the other selectors: `--changed --status ok` reruns only the changed runs that had succeeded. Nothing is rerun until you ask.

## Cancelling

```bash
slurmkit cancel width-sweep --runs w1024-s1
```

```text
Cancelled 1 job(s)
```

Without `--runs`, every queued and running run of the collection is cancelled. `cancel` asks for confirmation in a terminal; pass `-y` in scripts. Runs that were removed from the definition while still running are cancelled too. If SLURM cannot be reached, `cancel` cancels nothing and says so.

## Where state lives

- **State:** `.slurmkit/state/<collection>/`, a folder of small JSON files. Each is written once and never changed: which attempt was submitted with what, which SLURM job it became, how the command exited. `status` derives every run's status from these files and SLURM's answers, so there is nothing to repair if a command is interrupted, and several login nodes can use the same project at once.
- **Logs:** `.slurmkit/logs/<collection>/<run>/a<attempt>.log`.
- **Batch scripts:** `.slurmkit/scripts/`.
- `state_dir` and `log_dir` in the config move state and logs elsewhere (see [Configuration](configuration.md)). All three are ignored by git.
- Off the cluster (no `squeue` on the `PATH`), commands still work, from the state files alone. Final statuses are right; runs that were still active may show an out-of-date status.

Each cluster's checkout has its own state. To compare results across clusters, commit `slurmkit results NAME -o results/NAME-<cluster>.csv` from each.
