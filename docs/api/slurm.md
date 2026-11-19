# SLURM Utilities

Wrappers around `sbatch`, `sacct`, `scancel` and `scontrol`, plus state classification.

## Overview

- Every SLURM call has a timeout (`slurm.command_timeout`, default 60 s). A missing binary raises `SlurmUnavailableError`; a timeout or other failure raises `SlurmCommandError`.
- `get_canonical_sacct_states` resolves one state per job from all of its `sacct` rows (the job, `.batch`, `.extern`, other steps). The real cause wins over `CANCELLED` (`TIMEOUT`, `NODE_FAIL`, `OUT_OF_MEMORY`, `DEADLINE`, `BOOT_FAIL`, `PREEMPTED`), and the rows used are returned as `raw_state`.
- `classify_state` maps a raw state to `pending`, `running`, `completed`, `failed` or `unknown`.
- `submit_job` runs `sbatch` from the project root.

## Usage example

```python
from slurmkit import classify_state, get_canonical_sacct_states, submit_job, resolve_job_output_path
from slurmkit.slurm import SlurmCommandError

ok, job_id, message = submit_job(".jobs/exp1/job_scripts/lr0.01_bs32.job")
if not ok:
    raise SystemExit(message)

try:
    states = get_canonical_sacct_states([job_id])
except SlurmCommandError as exc:
    states = {}
    print("sacct failed:", exc)

info = states.get(job_id)
if info:
    print(info["state"], classify_state(info["state"]), info["start"], info["end"])

print(resolve_job_output_path(".jobs/exp1/job_scripts/lr0.01_bs32.job", job_id))
```

## Functions

### Job state

::: slurmkit.slurm.get_canonical_sacct_states

::: slurmkit.slurm.classify_state

::: slurmkit.slurm.current_cluster_name

### Submission and cancellation

::: slurmkit.slurm.submit_job

::: slurmkit.slurm.cancel_job

### Job output

::: slurmkit.slurm.resolve_job_output_path

::: slurmkit.slurm.find_job_output

### Errors

::: slurmkit.slurm.SlurmCommandError

::: slurmkit.slurm.SlurmUnavailableError
