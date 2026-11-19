# Export

`slurmkit.export` turns a tracked collection into one row per job: params, state, timing, paths and metrics. It backs `slurmkit collections export` (see [Collections](../collections.md#export)).

## Usage example

```python
from slurmkit import CollectionManager, collection_rows, get_config
from slurmkit.export import format_rows

config = get_config()
tracked = CollectionManager(config=config).load("lr-sweep/v1")

rows = collection_rows(tracked, config=config, attempt_mode="latest")
rows[0]["state"]      # "completed", "failed", ... or "not_submitted"
rows[0]["params"]     # {"lr": 0.001, "seed": 0}
rows[0]["metrics"]    # {"val_acc": 0.91, ...} (nested keys joined with dots)

csv_text = format_rows(rows, "csv")   # flat param.* / metric.* columns
json_text = format_rows(rows, "json") # params and metrics stay nested
```

`metrics_template` overrides where metrics are read from, e.g. `"results/{job_name}/metrics.json"`; otherwise the collection's `metrics` setting or config `export.metrics_path` is used.

## Functions

::: slurmkit.export.collection_rows

::: slurmkit.export.format_rows
