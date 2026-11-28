# Python API

Everything a collection file, a job or a script needs is importable from `slurmkit`:

| Name | Use |
|---|---|
| `Collection`, `Run`, `Resources`, `grid` | define a collection ([Defining a collection](defining-collections.md)) |
| `job()`, `Job` | inside a job: results folder, attempt, stop signals, `log_metrics`, `done` |
| `load()`, `LoadedCollection`, `RunView` | in scripts: read the state of every run, submit new attempts ([Scripting](scripting.md)) |
| `load_collection`, `load_collections` | import a definition file without touching state |
| `DefinitionError` | raised for an invalid definition |

## Defining

::: slurmkit.define.Collection
    options:
      members: false

::: slurmkit.define.Run

::: slurmkit.define.Resources
    options:
      members: [replace, scaled]

::: slurmkit.define.grid

## Inside a job

::: slurmkit.job.job

::: slurmkit.job.Job
    options:
      members: [in_job, stop_requested, log_metrics, done]

## Scripting

::: slurmkit.results.load

::: slurmkit.results.LoadedCollection
    options:
      members: [runs, run, counts, submit, frame, rows, refresh]

::: slurmkit.results.RunView

## Loading definitions

::: slurmkit.load.load_collections

::: slurmkit.load.load_collection
