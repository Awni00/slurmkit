# Job Generation

`slurmkit generate` turns a YAML spec plus a Jinja template into job scripts and records the jobs in a collection. For new experiments, a Python `collection.py` is usually simpler (see [Python Collections](python-collections.md)); YAML specs remain fully supported and share the same commands.

## Core model

A spec controls:

- the template file
- the relative or templated `job_subdir`
- parameter expansion (`grid` or `list`)
- optional parse/filter hooks
- default and dynamic SLURM args
- job naming
- optional collection-specific notification overrides

Generation always targets a collection:

```bash
slurmkit plan experiments/exp1/job_spec.yaml --into exp1       # preview, read-only
slurmkit generate experiments/exp1/job_spec.yaml --into exp1   # write scripts, track jobs
slurmkit submit exp1
```

`--into` is required when slurmkit cannot prompt (no terminal, or `--nointeractive`).

## Re-running `generate`

`generate` is idempotent. Parameter sets that are already in the collection are skipped and counted:

```text
Jobs to generate: 2
Already in collection (same params, skipped): 10
```

So you can add values to a grid and run `generate` again: only the new combinations get scripts. If a new combination produces a job name that already exists, it gets a suffix (`-2`, `-3`, ...).

| Option | Effect |
|---|---|
| `--allow-duplicates` | Add every combination again, even if its params are already tracked (the pre-0.2 behaviour) |
| `--force` | Overwrite scripts that another collection already tracks (by default `generate` stops; give the spec a different `job_subdir` instead) |
| `--dry-run` | Show the plan without writing files |
| `-y` | Skip the confirmation prompt |

## Minimal spec

`slurmkit spec-template -o experiments/exp1/job_spec.yaml` writes a commented starter spec. A minimal one:

```yaml
name: exp1
description: "Example sweep"

template: train.job.j2
job_subdir: sweeps/exp1

parameters:
  mode: grid
  values:
    learning_rate: [0.001, 0.01]
    batch_size: [32, 64]

slurm_args:
  defaults:
    partition: gpu
    time: "04:00:00"
    mem: "16G"

job_name_pattern: "lr{{ learning_rate }}_bs{{ batch_size }}"
```

With default config, this writes:

- scripts to `.jobs/sweeps/exp1/job_scripts/`
- logs to `.jobs/sweeps/exp1/logs/`

`template` and hook files are resolved relative to the spec file. Jobs are submitted from the project root, so relative paths inside the template resolve against it.

## Templated `job_subdir`

`job_subdir` supports Jinja-style interpolation with strict variable handling.

```yaml
name: exp1
job_subdir: sweeps/{{ collection_slug }}/{{ vars.stage }}

variables:
  stage: baseline
```

When run with `--into experiment/group/run_20260406`, this resolves to:

- `.jobs/sweeps/experiment-group-run_20260406/baseline/job_scripts/`
- `.jobs/sweeps/experiment-group-run_20260406/baseline/logs/`

Available built-ins for `job_subdir`:

- `collection_name` (from `--into`)
- `collection_slug` (filesystem-safe slug derived from `collection_name`)
- `spec_name` (top-level `name`, when present)
- `spec_stem` (spec filename without extension)
- `spec_dir` (spec directory relative to project root)
- `vars.<key>` (from top-level `variables:` mapping)

If a referenced variable is undefined, generation fails with a clear error.

Collection IDs must use slash-separated safe segments matching `[A-Za-z0-9._-]+`.
Spaces, backslashes, empty segments, `.`/`..`, and absolute paths are rejected.

## Template variables

Templates receive:

- `job_name`
- `slurm` (the merged SLURM arguments)
- `logs_dir`
- `collection` (the collection name)
- `params` (the effective parameter mapping)
- each parameter key from `params`, as its own variable

Example:

```jinja2
#!/bin/bash
#SBATCH --job-name={{ job_name }}
#SBATCH --partition={{ slurm.partition }}
#SBATCH --time={{ slurm.time }}
#SBATCH --output={{ logs_dir }}/{{ job_name }}.%j.out

export SLURMKIT_COLLECTION={{ collection }}
python train.py --lr {{ learning_rate }} --bs {{ batch_size }}
```

## Parameter modes

### Grid mode

```yaml
parameters:
  mode: grid
  values:
    lr: [0.001, 0.01]
    bs: [32, 64]
```

This generates all combinations.

### List mode

```yaml
parameters:
  mode: list
  values:
    - {lr: 0.001, bs: 32}
    - {lr: 0.01, bs: 64}
```

This generates only the listed parameter sets.

## Parse and filter hooks

`parse` can derive effective parameter sets before naming, filtering, and rendering:

```yaml
parameters:
  mode: grid
  values:
    algorithm: [algo_a, algo_b]
    n_trials: [2]
  parse: params_logic.py:parse_params
```

```python
def parse_params(params: dict) -> list[dict]:
    return [
        {**params, "seed": seed, "profile": f"{params['algorithm']}_s{seed}"}
        for seed in range(params["n_trials"])
    ]
```

`filter` removes incompatible or unwanted effective parameter sets:

```yaml
parameters:
  mode: grid
  values:
    algorithm: [algo_a, algo_b]
    dataset: [small, large]
  filter: params_logic.py:include_params
```

```python
def include_params(params: dict) -> bool:
    return not (params["algorithm"] == "algo_b" and params["dataset"] == "small")
```

Hook file paths are resolved relative to the spec file.

## Dynamic SLURM args

Use a Python function to compute resources from parameters:

```yaml
slurm_args:
  defaults:
    partition: gpu
    time: "04:00:00"
    mem: "16G"
  logic: slurm_logic.py:get_slurm_args
```

```python
def get_slurm_args(params: dict, defaults: dict) -> dict:
    args = defaults.copy()
    if params.get("model") == "large":
        args["mem"] = "64G"
    return args
```

## Notification overrides in specs

Specs may define a top-level `notifications` block. These settings override global `.slurmkit/config.yaml` notifications for collections generated from that spec.

```yaml
notifications:
  defaults:
    output_tail_lines: 20
  job:
    ai:
      enabled: true
      callback: "utilities.slurmkit.ai_callbacks:summarize_job_payload"
  collection_final:
    ai:
      enabled: true
      callback: "utilities.slurmkit.ai_callbacks:summarize_collection_report"
```

Keep the `#SBATCH --output` line: slurmkit reads it to record each job's log path. Without it, logs are found with `output_patterns` from the config.

## Previewing

```bash
slurmkit plan experiments/exp1/job_spec.yaml --into exp1
slurmkit plan experiments/exp1/job_spec.yaml --into exp1 --json
slurmkit generate experiments/exp1/job_spec.yaml --into exp1 --dry-run
```

`plan` never writes anything. On a terminal, `generate --dry-run` also offers to print the first rendered script.

## Results and metrics

YAML specs have no `results` or `done_when` fields. To export metrics, point `collections export` at the file each job writes:

```bash
slurmkit collections export exp1 --metrics 'results/{job_name}/metrics.json' -o exp1.csv
```

or set `export.metrics_path` in `.slurmkit/config.yaml`.
