# Config

Configuration for a slurmkit project. See [Configuration](../configuration.md) for every key.

## Overview

`Config` merges, from lowest to highest priority:

1. Built-in defaults (`slurmkit.config.DEFAULT_CONFIG`)
2. The config file (`.slurmkit/config.yaml`)
3. Environment variables (`SLURMKIT_*`)

CLI flags are applied on top by the CLI. Without an explicit `project_root`, the project root is the nearest directory at or above the current directory that contains `.slurmkit/` (`find_project_root`).

## Usage example

```python
from slurmkit import get_config

config = get_config()                      # cached; get_config(reload=True) re-reads

config.project_root                        # Path to the directory holding .slurmkit/
config.get("slurm_defaults.partition")     # dotted keys
config.get("slurm.command_timeout", 60)
config.get_path("jobs_dir")                # resolved against the project root
config.get_slurm_defaults()
config.collections_dir                     # .slurmkit/collections
```

## Classes

::: slurmkit.config.Config
    options:
      members:
        - __init__
        - get
        - get_path
        - get_output_patterns
        - get_slurm_defaults
        - collections_dir
        - sync_dir
        - as_dict
        - save

## Functions

::: slurmkit.config.get_config

::: slurmkit.config.find_project_root

::: slurmkit.config.init_config
