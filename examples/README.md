# Examples

- [`demo_project/`](demo_project/README.md): the project from [Getting started](../docs/getting-started.md), ready to run: an 8-run sweep with a deliberate bug to find, fix and resubmit.

More patterns, in the agent skill's references:

- [`mini_collection.py`](../skills/slurmkit/references/mini_collection.py): a filtered grid, per-run resources, `setup`, `done`, `metrics` and `signal_before_end`.
- [`mini_train.py`](../skills/slurmkit/references/mini_train.py): a script that saves a checkpoint when asked to stop and resumes from it.
- [`mini_retry.py`](../skills/slurmkit/references/mini_retry.py): resubmitting with per-run decisions (more memory after an OOM, more time after a timeout, an attempt cap).
