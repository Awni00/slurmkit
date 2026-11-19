"""
slurmkit - define, submit and track SLURM experiments.

Collections are defined in Python (or a YAML spec) and tracked in
``.slurmkit/collections/``::

    from slurmkit import Collection, Run, grid

Attributes are loaded lazily so that importing ``slurmkit`` from a collection
file stays fast.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from slurmkit._version import __version__

__author__ = "Awni Altabaa"

# public name -> (module, attribute)
_EXPORTS = {
    # Defining collections
    "Collection": ("slurmkit.define", "Collection"),
    "Run": ("slurmkit.define", "Run"),
    "grid": ("slurmkit.define", "grid"),
    "load_definition": ("slurmkit.definitions", "load_definition"),
    # Tracking state
    "CollectionManager": ("slurmkit.collections", "CollectionManager"),
    "TrackedCollection": ("slurmkit.collections", "Collection"),
    # Config
    "Config": ("slurmkit.config", "Config"),
    "get_config": ("slurmkit.config", "get_config"),
    # SLURM utilities
    "classify_state": ("slurmkit.slurm", "classify_state"),
    "get_canonical_sacct_states": ("slurmkit.slurm", "get_canonical_sacct_states"),
    "submit_job": ("slurmkit.slurm", "submit_job"),
    "find_job_output": ("slurmkit.slurm", "find_job_output"),
    "resolve_job_output_path": ("slurmkit.slurm", "resolve_job_output_path"),
    # YAML-spec generation
    "JobGenerator": ("slurmkit.generate", "JobGenerator"),
    # Export
    "collection_rows": ("slurmkit.export", "collection_rows"),
}

__all__ = ["__version__", *_EXPORTS]


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module 'slurmkit' has no attribute {name!r}") from None
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)
