# Defining Collections

`slurmkit.define` holds the classes used in a `collection.py`. It depends only on the standard library, so importing a collection file is fast. `slurmkit.definitions` loads those files. For a guide, see [Python Collections](../python-collections.md).

## Usage example

```python
# experiments/lr-sweep/collection.py
from slurmkit import Collection, Run, grid

COLLECTION = Collection(
    name="lr-sweep/v1",
    command=["python", "train.py", "--out", "{results_dir}"],
    slurm={"partition": "gpu", "time": "04:00:00"},
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",
    runs=[
        Run(f"lr{lr}_s{seed}", {"lr": lr, "seed": seed})
        for lr, seed in grid([1e-3, 1e-2], range(3))
    ],
)
```

Loading it from Python:

```python
from slurmkit import load_definition

definition = load_definition("experiments/lr-sweep/collection.py")
for run in definition.runs:
    print(run.id, definition.command_for(run), definition.results_dir(run))
```

## `slurmkit.define`

::: slurmkit.define.Collection
    options:
      members:
        - run
        - results_dir
        - command_for
        - slurm_args
        - done_path
        - is_done
        - metrics_path

::: slurmkit.define.Run

::: slurmkit.define.grid

::: slurmkit.define.params_to_flags

## `slurmkit.definitions`

::: slurmkit.definitions.load_definition

::: slurmkit.definitions.load_definitions

::: slurmkit.definitions.DefinitionError
