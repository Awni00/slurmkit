# Tracked Collections

`slurmkit.collections` stores what slurmkit knows about each collection: its jobs, every submission attempt and their SLURM states. Each collection is one YAML file under `.slurmkit/collections/` (see [Collections](../collections.md)).

The tracked-state class is `slurmkit.collections.Collection`, exported at the top level as `slurmkit.TrackedCollection` (`slurmkit.Collection` is the [definition class](definitions.md)).

## Usage example

Read-only access:

```python
from slurmkit import CollectionManager

manager = CollectionManager()
tracked = manager.load("lr-sweep/v1")

print(tracked.get_summary())               # counts by state
for job in tracked.jobs:
    latest = tracked.latest_attempt(job)
    print(job["job_name"], latest.get("job_id"), latest.get("state"))
```

Changes go through `transaction()`, which holds the per-collection lock, reloads the file, and saves it only if something changed. This keeps concurrent slurmkit processes (a `submit`, a job's notify trap, a `status` refresh) from overwriting each other:

```python
from slurmkit.collections import refresh_collection

with manager.transaction("lr-sweep/v1") as tracked:
    result = refresh_collection(tracked)   # sacct errors become result.error instead of raising
    if not result.ok:
        print("refresh failed:", result.error)
```

Filter jobs by state with `get_effective_jobs`:

```python
failed = tracked.get_effective_jobs(attempt_mode="latest", state="failed")
print([item["job"]["job_name"] for item in failed])
```

## Classes

### CollectionManager

::: slurmkit.collections.CollectionManager
    options:
      members:
        - __init__
        - load
        - save
        - transaction
        - lock
        - create
        - get_or_create
        - exists
        - delete
        - list_collections
        - resolve_job_id
        - get_collection_path

### Collection (TrackedCollection)

::: slurmkit.collections.Collection
    options:
      members:
        - __init__
        - jobs
        - primary_attempt
        - latest_attempt
        - add_job
        - get_job
        - get_job_by_id
        - update_job
        - add_resubmission
        - remove_job
        - get_effective_jobs
        - get_summary
        - analyze_status_by_params
        - refresh_states
        - to_dict
        - from_dict

## Functions

::: slurmkit.collections.refresh_collection

::: slurmkit.collections.RefreshResult

::: slurmkit.collections.normalize_collection_id
