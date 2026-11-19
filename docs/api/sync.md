# Sync

Per-host snapshots of job states, shared through git. See [Cross-Cluster Sync](../sync.md).

## Overview

`SyncManager.sync_all()` refreshes collections from SLURM and writes `.slurmkit/sync/<hostname>.yaml`. `push()` commits that file only and runs `git push`. slurmkit does not read sync files back; `read_sync_file()` and `get_all_sync_data()` are there for your own tooling.

## Usage example

```python
from slurmkit.sync import SyncManager

sync = SyncManager()
data = sync.sync_all(collection_names=["lr-sweep/v1"])   # None = all collections
print(sync.get_sync_file_path(), data["total_jobs_updated"])
sync.push(message="slurmkit sync from cluster-a")

for host, snapshot in sync.get_all_sync_data().items():
    print(host, snapshot["synced_at"], list(snapshot["collections"]))
```

From the CLI:

```bash
slurmkit sync --push
slurmkit sync --collection lr-sweep/v1
```

## Classes

### SyncManager

::: slurmkit.sync.SyncManager
    options:
      members:
        - __init__
        - sync_all
        - sync_collection
        - push
        - get_sync_file_path
        - read_sync_file
        - list_sync_files
        - get_all_sync_data
