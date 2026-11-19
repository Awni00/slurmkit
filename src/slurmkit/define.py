"""Define a collection in Python.

A collection file is ordinary Python that you keep in your repository. It
builds a ``COLLECTION`` and must not have side effects when imported:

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

Then ``slurmkit plan experiments/lr-sweep/collection.py`` shows what would
change and ``slurmkit submit experiments/lr-sweep/collection.py`` writes the
job scripts and submits the runs that are new. Runs are matched by ``id``, so
editing the file and running again only ever adds what is new.

This module only depends on the standard library so that importing a
collection file stays fast.
"""

from __future__ import annotations

import itertools
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+=-]*$")
# {name}, {name:spec}, {name!r}, and {{name}} as an escape; never ${...} (shell).
_PLACEHOLDER_RE = re.compile(
    r"(?<!\$)\{\{(?P<escaped>[A-Za-z_][A-Za-z0-9_]*)\}\}"
    r"|(?<!\$)\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<conversion>![rsa])?(?P<spec>:[^{}]*)?\}"
)
RESERVED_PLACEHOLDERS = ("run_id", "collection", "results_dir")


def fill_placeholders(text: str, values: Mapping[str, Any]) -> str:
    """Replace ``{name}`` (or ``{name:spec}``) for names in ``values``; leave every other brace alone.

    Shell ``${HOME}`` and ``${name}``, awk ``{print $1}`` and inline JSON pass
    through untouched. ``{{name}}`` gives a literal ``{name}``.
    """

    def _sub(match: "re.Match[str]") -> str:
        if match.group("escaped"):
            return "{" + match.group("escaped") + "}"
        name = match.group("name")
        if name not in values:
            return match.group(0)
        return ("{0" + (match.group("conversion") or "") + (match.group("spec") or "") + "}").format(values[name])

    return _PLACEHOLDER_RE.sub(_sub, text)


def unknown_placeholders(text: str, values: Mapping[str, Any]) -> List[str]:
    """``{names}`` in ``text`` that are not in ``values`` (likely typos; they are left as written)."""
    return sorted(
        {match.group("name") for match in _PLACEHOLDER_RE.finditer(text) if match.group("name") and match.group("name") not in values}
    )

CommandSpec = Union[str, Sequence[str], Callable[["Run"], Union[str, Sequence[str]]]]
DoneSpec = Union[str, Callable[["Run", Path], bool]]


def grid(*iterables: Iterable[Any], **axes: Iterable[Any]) -> Iterator[Any]:
    """Cartesian product of parameter values.

    ``grid([1, 2], "ab")`` yields tuples ``(1, 'a'), (1, 'b'), ...``;
    ``grid(lr=[1e-3, 1e-2], seed=range(3))`` yields dicts ``{"lr": 1e-3, "seed": 0}, ...``.
    """
    if iterables and axes:
        raise TypeError("grid() takes either positional iterables or keyword axes, not both")
    if axes:
        keys = list(axes)
        for values in itertools.product(*(list(axes[key]) for key in keys)):
            yield dict(zip(keys, values))
    else:
        yield from itertools.product(*(list(values) for values in iterables))


def params_hash(params: Mapping[str, Any]) -> str:
    """Stable short hash of a parameter mapping (used to recognise existing jobs)."""
    import hashlib

    encoded = json.dumps(dict(params), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def params_to_flags(params: Mapping[str, Any], *, style: str = "kebab") -> List[str]:
    """Render params as command-line flags.

    ``snake_case`` keys become ``--kebab-case`` (or ``--snake_case`` with
    ``style="snake"``). ``True`` gives a bare flag; ``False``/``None`` are
    omitted; lists and dicts are passed as compact JSON.
    """
    argv: List[str] = []
    for key in params:
        value = params[key]
        name = key.replace("_", "-") if style == "kebab" else key
        flag = f"--{name}"
        if value is True:
            argv.append(flag)
        elif value is False or value is None:
            continue
        elif isinstance(value, (list, tuple, dict)):
            argv.extend([flag, json.dumps(value, separators=(",", ":"))])
        else:
            argv.extend([flag, str(value)])
    return argv


@dataclass(frozen=True)
class Run:
    """One concrete run (one SLURM job) in a collection.

    Args:
        id: Stable identifier; also the SLURM job name and script filename.
        params: Parameters for this run (JSON-serializable values).
        tags: Free-form labels, recorded in the collection and in exports.
        group: Optional grouping label (e.g. "lr/0.001").
        metadata: Extra JSON-serializable information kept with the job.
        slurm: Per-run SLURM overrides (merged last).
    """

    id: str
    params: Mapping[str, Any] = field(default_factory=dict)
    tags: Tuple[str, ...] = ()
    group: Optional[str] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    slurm: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _RUN_ID_RE.match(self.id):
            raise ValueError(
                f"Invalid run id {self.id!r}: use letters, digits and . _ - + = "
                "(it becomes the SLURM job name and a filename)."
            )
        object.__setattr__(self, "params", dict(self.params))
        object.__setattr__(self, "tags", tuple(self.tags))
        for label, value in (("params", self.params), ("metadata", self.metadata)):
            try:
                json.dumps(dict(value), default=None)
            except TypeError as exc:
                raise TypeError(f"Run {self.id!r}: {label} must be JSON-serializable ({exc})") from None


@dataclass
class Collection:
    """A named set of runs plus how to turn each run into a SLURM job.

    Exactly one of ``command`` or ``template`` must be given.

    Args:
        name: Collection id, e.g. ``"lr-sweep/v1"`` (``/`` creates folders).
        runs: The runs. Their ids must be unique.
        description: One line shown in listings.
        command: What each job runs. A list is a command prefix and the run's
            params are appended as ``--flags``; a string is a shell command
            formatted with ``{param}`` placeholders (no flags appended); a
            callable gets the ``Run`` and returns either. Placeholders
            ``{run_id}``, ``{collection}`` and ``{results_dir}`` work in both.
        template: Path to a Jinja job template (relative to this file), used
            instead of the built-in one. It receives the same context as YAML
            specs plus ``run``, ``command`` and ``results_dir``.
        slurm: SLURM arguments for every job (merged over config ``slurm_defaults``).
        resources: ``f(run) -> dict`` of per-run SLURM overrides.
        setup: Shell lines run before the command (``module load ...``).
        results: Per-run results directory template, relative to the project
            root, e.g. ``"results/{collection}/{run_id}"``. Exported to the job
            as ``$SLURMKIT_RESULTS_DIR``.
        done_when: A file name inside the results directory (or a callable
            ``f(run, results_dir) -> bool``). Runs that are done are skipped
            at submit time and count as completed once SLURM forgets the job.
        metrics: A JSON/YAML file inside the results directory read by
            ``slurmkit collections export`` into ``metric.*`` columns.
        job_subdir: Folder under ``jobs_dir`` for scripts and logs
            (default: the collection name).
        notify: Add an EXIT trap that runs ``slurmkit notify`` for each job.
        flag_style: ``"kebab"`` (``--batch-size``) or ``"snake"`` (``--batch_size``).
        notifications: Collection-specific notification overrides.
        metadata: Free-form information stored with the collection.
    """

    name: str
    runs: Sequence[Run]
    description: str = ""
    command: Optional[CommandSpec] = None
    template: Optional[Union[str, Path]] = None
    slurm: Mapping[str, Any] = field(default_factory=dict)
    resources: Optional[Callable[[Run], Mapping[str, Any]]] = None
    setup: Sequence[str] = ()
    results: Optional[str] = None
    done_when: Optional[DoneSpec] = None
    metrics: Optional[str] = None
    job_subdir: Optional[str] = None
    notify: bool = False
    flag_style: str = "kebab"
    notifications: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    source_path: Optional[Path] = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ValueError("Collection needs a non-empty name.")
        self.runs = list(self.runs)
        if (self.command is None) == (self.template is None):
            raise ValueError(f"Collection {self.name!r}: give exactly one of command= or template=.")
        if self.flag_style not in {"kebab", "snake"}:
            raise ValueError("flag_style must be 'kebab' or 'snake'.")
        if self.done_when is not None and not (isinstance(self.done_when, str) or callable(self.done_when)):
            raise TypeError("done_when must be a file name or a callable.")
        if (self.done_when is not None or self.metrics is not None) and not self.results:
            raise ValueError(f"Collection {self.name!r}: done_when/metrics need results= (the results directory).")
        seen: Dict[str, int] = {}
        for index, run in enumerate(self.runs):
            if not isinstance(run, Run):
                raise TypeError(f"Collection {self.name!r}: runs[{index}] is {type(run).__name__}, expected Run.")
            clashing = sorted(set(run.params) & set(RESERVED_PLACEHOLDERS))
            if clashing:
                raise ValueError(
                    f"Collection {self.name!r}: run {run.id!r} uses reserved parameter name(s) "
                    f"{', '.join(clashing)} (reserved for placeholders); rename them."
                )
            if run.id in seen:
                raise ValueError(f"Collection {self.name!r}: duplicate run id {run.id!r} (runs {seen[run.id]} and {index}).")
            seen[run.id] = index
        self.setup = list(self.setup)

    # ------------------------------------------------------------------ lookups

    def run(self, run_id: str) -> Run:
        for run in self.runs:
            if run.id == run_id:
                return run
        raise KeyError(f"No run {run_id!r} in collection {self.name!r}.")

    # ------------------------------------------------------------------ rendering helpers

    def _placeholders(self, run: Run) -> Dict[str, Any]:
        values: Dict[str, Any] = dict(run.params)
        values.update(run_id=run.id, collection=self.name)
        values["results_dir"] = self.results_dir(run) or ""
        return values

    def results_dir(self, run: Run) -> Optional[str]:
        """The run's results directory (relative to the project root), or None."""
        if not self.results:
            return None
        values: Dict[str, Any] = dict(run.params)
        values.update(run_id=run.id, collection=self.name)
        unknown = unknown_placeholders(self.results, values)
        if unknown:
            raise ValueError(f"results={self.results!r} uses unknown placeholder(s) {', '.join(unknown)} for run {run.id!r}")
        return fill_placeholders(self.results, values)

    def command_warnings(self) -> List[str]:
        """Placeholders in a static command that match no param or built-in name."""
        if self.command is None or callable(self.command) or not self.runs:
            return []
        parts = [self.command] if isinstance(self.command, str) else [str(part) for part in self.command]
        known = set(RESERVED_PLACEHOLDERS)
        for run in self.runs:
            known.update(run.params)
        unknown = sorted({name for part in parts for name in unknown_placeholders(part, dict.fromkeys(known))})
        return [
            f"command uses {{{name}}}, which is not a param or placeholder; it is passed through as written "
            f"(use ${{...}} for shell variables, {{{{{name}}}}} for a literal)."
            for name in unknown
        ]

    def command_for(self, run: Run) -> str:
        """Shell command for one run."""
        spec = self.command(run) if callable(self.command) else self.command
        values = self._placeholders(run)
        if isinstance(spec, str):
            return fill_placeholders(spec, values)
        parts = [fill_placeholders(str(part), values) for part in spec]
        parts.extend(params_to_flags(run.params, style=self.flag_style))
        return shlex.join(parts)

    def slurm_args(self, run: Run, defaults: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """SLURM arguments: config defaults < collection slurm < resources(run) < run.slurm."""
        merged: Dict[str, Any] = dict(defaults or {})
        merged.update(self.slurm)
        if self.resources is not None:
            extra = self.resources(run) or {}
            if not isinstance(extra, Mapping):
                raise TypeError(f"resources() must return a dict, got {type(extra).__name__} for run {run.id!r}")
            merged.update(extra)
        merged.update(run.slurm)
        return merged

    def done_path(self, run: Run, project_root: Union[str, Path]) -> Optional[Path]:
        """File whose existence marks the run as done (None for callables or no done_when)."""
        results = self.results_dir(run)
        if not isinstance(self.done_when, str) or results is None:
            return None
        return Path(project_root) / results / self.done_when

    def is_done(self, run: Run, project_root: Union[str, Path]) -> bool:
        if self.done_when is None:
            return False
        results = self.results_dir(run)
        results_path = Path(project_root) / results if results is not None else Path(project_root)
        if callable(self.done_when):
            return bool(self.done_when(run, results_path))
        return (results_path / self.done_when).exists()

    def metrics_path(self, run: Run) -> Optional[str]:
        results = self.results_dir(run)
        if not self.metrics or results is None:
            return None
        return str(Path(results) / self.metrics)


__all__ = ["Collection", "Run", "grid", "params_hash", "params_to_flags"]
