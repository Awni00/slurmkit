"""slurmkit: define, submit and track experiment sweeps on SLURM clusters."""

from ._version import __version__
from .define import Collection, DefinitionError, Resources, Run, grid
from .job import Job, job
from .load import load_collection, load_collections
from .results import LoadedCollection, RunView, load

__all__ = [
    "Collection",
    "DefinitionError",
    "Resources",
    "Run",
    "__version__",
    "grid",
    "Job",
    "job",
    "load",
    "load_collection",
    "load_collections",
    "LoadedCollection",
    "RunView",
]
