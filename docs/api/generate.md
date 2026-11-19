# Job Generation

Template-based job script generation for YAML specs. Python collections do not use this module (see [Defining Collections](definitions.md)).

## Overview

`JobGenerator` renders a Jinja2 template once per parameter set. It supports:

- grid and list parameter specifications, with optional parse/filter hooks
- dynamic SLURM arguments computed by a Python function
- job names from a Jinja pattern
- skipping parameter sets that are already in a tracked collection

## Usage example

The CLI (`slurmkit generate spec.yaml --into NAME`) also records the jobs in the collection and guards against overwriting another collection's scripts. Directly:

```python
from slurmkit import JobGenerator

generator = JobGenerator.from_spec("experiments/exp1/job_spec.yaml", collection_name="exp1")

for item in generator.plan(output_dir=".jobs/exp1/job_scripts"):   # nothing is written
    print(item["job_name"], item["parameters"])

jobs = generator.generate(output_dir=".jobs/exp1/job_scripts")     # writes the scripts
for job in jobs:
    print(job["script_path"], job["slurm_args"])
```

`generate(..., collection=tracked, skip_existing=True)` also adds the jobs to a tracked collection and skips parameter sets it already holds; save the collection afterwards (preferably inside `CollectionManager.transaction`).

Building a generator by hand:

```python
from slurmkit.generate import JobGenerator

generator = JobGenerator(
    template_path="templates/train.job.j2",
    parameters={"mode": "grid", "values": {"lr": [0.001, 0.01], "bs": [32, 64]}},
    slurm_defaults={"partition": "gpu", "time": "04:00:00"},
    job_name_pattern="lr{{ lr }}_bs{{ bs }}",
    logs_dir=".jobs/exp1/logs",
)
print(generator.render_script({"lr": 0.001, "bs": 32}, "lr0.001_bs32"))
```

## Classes

::: slurmkit.generate.JobGenerator
    options:
      members:
        - __init__
        - from_spec
        - plan
        - generate
        - generate_one
        - render_script

## Functions

::: slurmkit.generate.expand_grid

::: slurmkit.generate.expand_parameters

::: slurmkit.generate.load_job_spec

::: slurmkit.generate.generate_job_name
