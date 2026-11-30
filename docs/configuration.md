# Configuration and clusters

## The project config

`slurmkit init` writes `.slurmkit/config.toml` in the project root. Commit it. Commands find the project by walking up from the current folder to the nearest `.slurmkit/`, so they work from any subfolder.

```toml
# .slurmkit/config.toml

# Resources every collection starts from (a collection's own resources override these).
[defaults]
account = "my-lab"
partition = "day"

# Where state and logs live (defaults: .slurmkit/state and .slurmkit/logs).
[paths]
state_dir = "/gpfs/project/my-lab/me/slurmkit/state"
log_dir = "/gpfs/project/my-lab/me/slurmkit/logs"

[submit]
max_array_size = 1000               # the cluster's limit on tasks per array
finalizer = { partition = "day" }   # where the job that sends the summary runs; false: none

# Routes added to the user's (see Notifications).
[[notify.routes]]
type = "command"
command = 'mail -s "$SLURMKIT_SUBJECT" lab-alerts@example.org'
```

| Section | Keys |
|---|---|
| `[defaults]` | any `Resources` field: `partition`, `time`, `mem`, `cpus`, `gpus`, `nodes`, `ntasks`, `account`, `qos`, `constraint`, `extra` |
| `[paths]` | `state_dir`, `log_dir`: absolute, or relative to the project root; `~` and `$VARS` are expanded |
| `[submit]` | `max_array_size` (default 1000); `finalizer`: `false`, or a table of resources for the finalizer job |
| `[[notify.routes]]` | see [Notifications](notifications.md) |

Unknown sections, unknown `[defaults]` fields and unknown route keys are errors, so those typos do not go unnoticed. `slurmkit init` takes `--account`, `--partition`, `--state-dir` and `--log-dir` to fill them in; it never prompts.

Resources combine in three layers, later ones winning field by field: `[defaults]`, the collection's `resources`, then a run's `resources` (see [Defining a collection](defining-collections.md#resources)).

## The user config

`~/.config/slurmkit/config.toml` (or `$XDG_CONFIG_HOME/slurmkit/config.toml`) holds your personal notification routes, outside any repository:

```toml
[[notify.routes]]
type = "slack"
url_env = "SLACK_WEBHOOK_URL"
```

## Where files go

| What | Default | Setting |
|---|---|---|
| State (one small JSON file per fact) | `.slurmkit/state/<collection>/` | `[paths] state_dir` |
| Logs | `.slurmkit/logs/<collection>/<run>/a<attempt>.log` | `[paths] log_dir` |
| Batch scripts | `.slurmkit/scripts/<collection>/` | |
| Results | `results/<collection>/<run>/` | the collection's `results` |

`init` writes `.slurmkit/.gitignore`, which keeps state, logs and scripts out of git.

!!! warning "File quotas on `$HOME`"
    A large sweep writes tens of thousands of small state and log files. Many clusters limit the number of files in home folders. If your project is under `$HOME`, set `state_dir` and `log_dir` to project or scratch space; `init` and `doctor` warn when they are under `$HOME`. Scratch space is often purged after some weeks, so prefer project space for state.

The log folder's path must not contain a space (`#SBATCH --output` does not accept one); `submit` refuses it.

## Checking a cluster: `slurmkit doctor`

slurmkit relies on a few properties of the cluster and its shared filesystem. `doctor` checks them from the login node:

```bash
slurmkit doctor
```

On a cluster, in the project from [Getting started](getting-started.md) (paths shortened, cluster renamed):

```text
ok python: ~/venv/bin/python3 (3.11.13)
ok project: ~/my-project
ok config: valid
ok slurm commands: sbatch, squeue, sacct, scancel, scontrol
ok squeue: answered in 0.0s
ok sacct (accounting): answered in 0.0s
-- slurm: version 24.11.7, cluster mycluster, KillWait 30 sec
ok array size: slurmkit splits arrays at 1000; the cluster allows 10000
-- script size: batch scripts are capped at 50000 bytes (slurmkit keeps per-task details in a separate file)
-- submission rate: 200 submissions per hour (an array counts as one with job_submit/throttle); `submit` stops cleanly at the limit and continues when rerun
ok state folder: ~/my-project/.slurmkit/state (writable; file clock -0.0s from this node)
ok log folder: ~/my-project/.slurmkit/logs (writable; file clock -0.0s from this node)
ok claims (hard links): exclusive; 0.8 ms per publish
-- notifications: no routes (add [[notify.routes]] to ~/.config/slurmkit/config.toml)
```

Each line is one check: `ok`, `!!` for a warning, `XX` for a failure, or `--` for information. The checks:

- the Python version, the project and its config;
- that `sbatch`, `squeue`, `sacct`, `scancel` and `scontrol` exist, and that `squeue` and `sacct` answer;
- the SLURM version, `KillWait`, the largest array, the batch script size limit and the submission rate limit, read from `scontrol show config`;
- that the state and log folders are writable, and how far their file clock is from this node's;
- that hard links are exclusive on the state folder (slurmkit's only locking primitive);
- whether state or logs are under `$HOME`;
- the notification routes, and that each `url_env` variable is set.

`slurmkit doctor --job` also submits a small test job and checks what it records from a compute node: that it can write facts, and that its log arrives. It takes a minute or two on an idle partition (`--timeout` sets how long to wait, default 600 seconds). After the lines above, it adds:

```text
-- test job: submitted array 4025005; waiting up to 600s
ok test job: COMPLETED (ok) in 65s; exit recorded from r817u09n03 (a compute node)
ok job log: ~/my-project/.slurmkit/logs/_doctor/check-20261128-181001/a1.log
```

## Cluster behaviour worth knowing

- **Arrays and limits.** Runs with the same resources are submitted as one job array, split at `max_array_size` tasks. Clusters often limit submissions per hour (`doctor` shows the limit); an array counts as one submission on most. If `sbatch` refuses for that reason, `submit` stops and says how many runs are left; run it again later.
- **Time limits.** At the limit, SLURM sends TERM, waits `KillWait` seconds (30 on most clusters), then kills the job. Use `signal_before_end` to get a warning early enough to save a checkpoint (see [Checkpoints](defining-collections.md#checkpoints-time-limits-and-preemption)).
- **Code changes.** Queued jobs run the code as it is when they start. Pin code you are still editing (see [Code and paths](defining-collections.md#code-and-paths)).
- **Login nodes are shared.** `slurmkit run` runs a run in the foreground: keep it to quick checks.

## Several clusters

Each cluster's checkout has its own `.slurmkit/state/`, which is not in git. A collection submitted on two clusters is tracked separately on each. To compare results across clusters, commit `slurmkit results NAME -o results/NAME-<cluster>.csv` from each.
