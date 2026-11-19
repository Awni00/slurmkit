# API Reference

Most work goes through the CLI. The Python API is useful for collection files, analysis scripts and tools built on slurmkit.

## Modules

| Page | Module | Contents |
|---|---|---|
| [Defining Collections](definitions.md) | `slurmkit.define`, `slurmkit.definitions` | `Collection`, `Run`, `grid`, `load_definition` |
| [Tracked Collections](collections.md) | `slurmkit.collections` | `CollectionManager`, `TrackedCollection` |
| [Export](export.md) | `slurmkit.export` | `collection_rows`, `format_rows` |
| [Config](config.md) | `slurmkit.config` | `Config`, `get_config` |
| [Job Generation](generate.md) | `slurmkit.generate` | `JobGenerator` for YAML specs |
| [SLURM Utilities](slurm.md) | `slurmkit.slurm` | `submit_job`, `get_canonical_sacct_states`, `classify_state`, ... |
| [Sync](sync.md) | `slurmkit.sync` | `SyncManager` |

## Top-level imports

`slurmkit` exports these names (loaded lazily, so `from slurmkit import Collection, Run, grid` in a collection file stays fast):

```python
from slurmkit import (
    # Defining collections (slurmkit.define / slurmkit.definitions)
    Collection,           # a collection definition, used in collection.py
    Run,
    grid,
    load_definition,
    # Tracked state (slurmkit.collections)
    CollectionManager,
    TrackedCollection,    # = slurmkit.collections.Collection
    # Config
    Config,
    get_config,
    # SLURM utilities
    classify_state,
    get_canonical_sacct_states,
    submit_job,
    find_job_output,
    resolve_job_output_path,
    # YAML-spec generation
    JobGenerator,
    # Export
    collection_rows,
)
```

`slurmkit.Collection` is the *definition* class from `slurmkit.define`. The class that holds a collection's tracked jobs and attempts is `slurmkit.collections.Collection`, exported as `slurmkit.TrackedCollection`.

## Example: analysis script

```python
from slurmkit import CollectionManager, collection_rows, get_config

config = get_config()
manager = CollectionManager(config=config)
tracked = manager.load("lr-sweep/v1")

for row in collection_rows(tracked, config=config):
    print(row["job_name"], row["state"], row["params"], row["metrics"].get("val_acc"))
```

## Module layout

```text
slurmkit/
├── define.py         # Collection, Run, grid (collection files import these)
├── definitions.py    # load collection files; plan and sync them into tracked collections
├── collections.py    # tracked collections: CollectionManager, Collection (TrackedCollection)
├── export.py         # one row per job for CSV/TSV/JSON export
├── config.py         # Config, get_config, find_project_root
├── generate.py       # JobGenerator and parameter expansion for YAML specs
├── slurm.py          # sbatch / sacct / scancel wrappers and state classification
├── sync.py           # SyncManager
├── notifications.py  # notification routes and payloads
├── wandb_utils.py    # W&B cleanup (needs the wandb extra)
└── cli/              # command-line interface
```
