"""Collection definitions: what to run, with which resources, and how success is recognised.

A collection file is ordinary Python that builds a :class:`Collection`::

    from slurmkit import Collection, Run, Resources, grid

    COLLECTION = Collection(
        name="lr-sweep-v1",
        command=["python", "train.py"],
        resources=Resources(partition="gpu", time="04:00:00", gpus="h100:1"),
        runs=[Run(f"lr{lr:g}-s{s}", {"lr": lr, "seed": s}) for lr, s in grid([1e-3, 1e-2], range(3))],
    )

Importing a definition has no side effects. Nothing here touches the filesystem or the scheduler.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import shlex
from dataclasses import dataclass, field, fields, replace
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence, Union

__all__ = [
    "Collection",
    "DefinitionError",
    "Resources",
    "Run",
    "grid",
    "render_flags",
    "validate_name",
]

# Names of collections and runs: they appear in file names, job names and fact names.
# '~' separates fact name parts and '@' marks collection-level facts, so neither is allowed;
# a leading '.' would hide the file, so names must start with a letter, digit or underscore.
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._+=-]{0,119}$")
FLAG_STYLES = ("kebab", "as_is", "hydra")
_RETRY_CAUSES = frozenset({"no_result", "error", "setup", "timeout", "oom", "preempted", "node_fail", "cancelled"})
_RESERVED_FORMAT_KEYS = ("run", "collection")


class DefinitionError(ValueError):
    """A collection definition is invalid."""


def validate_name(value: str, what: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise DefinitionError(
            f"Invalid {what} {value!r}: use letters, digits and . _ + = - "
            "(at most 120 characters, not starting with '.' or '-')."
        )
    return value


# --------------------------------------------------------------------------- resources


@dataclass(frozen=True)
class Resources:
    """SLURM resources for a job. ``None`` means "not set" (inherit or leave to SLURM)."""

    partition: str | None = None
    time: str | None = None
    mem: str | None = None
    cpus: int | None = None
    gpus: str | None = None
    nodes: int | None = None
    ntasks: int | None = None
    account: str | None = None
    qos: str | None = None
    constraint: str | None = None
    extra: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.extra, str):
            raise DefinitionError("Resources.extra must be a list of sbatch arguments, not a string.")
        object.__setattr__(self, "extra", tuple(str(x) for x in self.extra))

    def merged(self, override: "Resources | None") -> "Resources":
        """Fields set in ``override`` win; ``extra`` arguments are concatenated."""
        if override is None:
            return self
        values = {}
        for f in fields(self):
            if f.name == "extra":
                continue
            mine, theirs = getattr(self, f.name), getattr(override, f.name)
            values[f.name] = theirs if theirs is not None else mine
        return Resources(**values, extra=self.extra + override.extra)

    def sbatch_args(self) -> list[str]:
        """The resources as ``sbatch`` command-line arguments, in a fixed order."""
        args = []
        for name, flag in (
            ("account", "--account"),
            ("partition", "--partition"),
            ("qos", "--qos"),
            ("time", "--time"),
            ("nodes", "--nodes"),
            ("ntasks", "--ntasks"),
            ("cpus", "--cpus-per-task"),
            ("mem", "--mem"),
            ("gpus", "--gpus"),
            ("constraint", "--constraint"),
        ):
            value = getattr(self, name)
            if value is not None:
                args.append(f"{flag}={value}")
        args.extend(self.extra)
        return args

    def to_dict(self) -> dict[str, Any]:
        out = {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name) not in (None, ())}
        if "extra" in out:
            out["extra"] = list(out["extra"])
        return out

    def with_overrides(self, overrides: Mapping[str, Any]) -> "Resources":
        """Apply resubmission overrides: ``{"mem": "x1.5", "time": "x2", "partition": "bigmem"}``.

        ``x<factor>`` multiplies the current ``mem`` or ``time``; any other value replaces the
        field. Keys that are not resource fields (e.g. ``resume``) are ignored here.
        """
        values = {}
        for key, value in overrides.items():
            if key not in _RESOURCE_FIELDS or key == "extra":
                continue
            multiply = isinstance(value, str) and (
                re.fullmatch(r"x\d+(\.\d*)?", value) or (key in ("mem", "time") and value.startswith("x")))
            if multiply:  # "xl" or "xeon" for a partition or constraint is a value, not a factor
                current = getattr(self, key)
                if key not in ("mem", "time"):
                    raise DefinitionError(f"Override {key}={value!r}: only mem and time can be multiplied.")
                if current is None:
                    raise DefinitionError(f"Override {key}={value!r}: no {key} is set to multiply.")
                try:
                    factor = float(value[1:])
                except ValueError:
                    raise DefinitionError(f"Override {key}={value!r}: expected x<number>, e.g. x1.5.") from None
                values[key] = _scale_mem(current, factor) if key == "mem" else _scale_time(current, factor)
            else:
                values[key] = value
        return replace(self, **values)


RESOURCE_OVERRIDE_KEYS = frozenset({"partition", "time", "mem", "cpus", "gpus", "nodes", "ntasks", "account", "qos", "constraint"})
OVERRIDE_KEYS = RESOURCE_OVERRIDE_KEYS | {"resume"}
_RESOURCE_FIELDS = RESOURCE_OVERRIDE_KEYS | {"extra"}
_MEM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\s*$", re.IGNORECASE)
_MEM_UNITS = {"K": 1 / 1024, "": 1, "M": 1, "G": 1024, "T": 1024 * 1024}


def _scale_mem(value: str, factor: float) -> str:
    m = _MEM_RE.match(str(value))
    if not m:
        raise DefinitionError(f"Cannot multiply mem={value!r}; use a value like 32G or 500M.")
    mb = float(m.group(1)) * _MEM_UNITS[m.group(2).upper()] * factor
    mb = int(-(-mb // 1))  # round up to whole MB
    return f"{mb // 1024}G" if mb % 1024 == 0 else f"{mb}M"


def parse_time(value: str) -> int:
    """SLURM time limit -> seconds (``M``, ``M:S``, ``H:M:S``, ``D-H``, ``D-H:M``, ``D-H:M:S``)."""
    text = str(value).strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
        parts = [int(p) for p in text.split(":")]
        h, m, s = (parts + [0, 0])[:3]
    else:
        parts = [int(p) for p in text.split(":")]
        if len(parts) == 1:
            h, m, s = 0, parts[0], 0
        elif len(parts) == 2:
            h, m, s = 0, parts[0], parts[1]
        else:
            h, m, s = parts[:3]
    return ((days * 24 + h) * 60 + m) * 60 + s


def format_time(seconds: int) -> str:
    days, rest = divmod(int(seconds), 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    return f"{days}-{h:02d}:{m:02d}:{s:02d}" if days else f"{h:02d}:{m:02d}:{s:02d}"


def _scale_time(value: str, factor: float) -> str:
    try:
        seconds = parse_time(value)
    except ValueError:
        raise DefinitionError(f"Cannot multiply time={value!r}; use a SLURM time like 04:00:00 or 1-00:00:00.") from None
    return format_time(int(-(-seconds * factor // 1)))


# --------------------------------------------------------------------------- runs


@dataclass(frozen=True, eq=False)
class Run:
    """One unit of work. ``params`` must be JSON-serialisable; their order is kept."""

    id: str
    params: Mapping[str, Any] = field(default_factory=dict)
    resources: Resources | None = None
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_name(self.id, "run id")
        if not isinstance(self.params, Mapping):
            raise DefinitionError(f"Run {self.id!r}: params must be a mapping.")
        params = dict(self.params)
        for key in params:
            if not isinstance(key, str) or not key:
                raise DefinitionError(f"Run {self.id!r}: param names must be non-empty strings.")
        try:
            json.dumps(params, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise DefinitionError(f"Run {self.id!r}: params must be JSON-serialisable ({exc}).") from None
        object.__setattr__(self, "params", params)
        if isinstance(self.tags, str):
            object.__setattr__(self, "tags", (self.tags,))
        else:
            object.__setattr__(self, "tags", tuple(self.tags))
        if self.resources is not None and not isinstance(self.resources, Resources):
            raise DefinitionError(f"Run {self.id!r}: resources must be a Resources object.")


def grid(*iterables: Iterable[Any], **axes: Iterable[Any]) -> Iterator[Any]:
    """Cartesian product.

    ``grid([1, 2], "ab")`` yields tuples ``(1, 'a'), (1, 'b'), ...``;
    ``grid(lr=[1e-3, 1e-2], seed=range(2))`` yields dicts ``{'lr': 0.001, 'seed': 0}, ...``.
    """
    if iterables and axes:
        raise TypeError("grid() takes either positional iterables or keyword axes, not both.")
    if axes:
        keys = list(axes)
        for combo in itertools.product(*(list(axes[k]) for k in keys)):
            yield dict(zip(keys, combo))
    else:
        yield from itertools.product(*(list(it) for it in iterables))


# --------------------------------------------------------------------------- command rendering


def render_flags(params: Mapping[str, Any], style: str = "kebab") -> list[str]:
    """Render params as command-line arguments.

    ``kebab``: ``--batch-size 64``, ``True`` -> ``--flag``, lists -> ``--flag a b``, ``False``/``None`` omitted.
    ``as_is``: the same with names unchanged.  ``hydra``: ``batch_size=64``, ``use_amp=true``, ``layers=[2,4]``.
    """
    if style not in FLAG_STYLES:
        raise DefinitionError(f"Unknown flags style {style!r}; use one of {', '.join(FLAG_STYLES)}.")
    out: list[str] = []
    for name, value in params.items():
        if isinstance(value, Mapping):
            raise DefinitionError(
                f"Param {name!r} is a mapping; render it with a format-string or callable command."
            )
        if style == "hydra":
            out.append(f"{name}={_hydra_value(value)}")
            continue
        flag = "--" + (name.replace("_", "-") if style == "kebab" else name)
        if value is None or value is False:
            continue
        if value is True:
            out.append(flag)
        elif isinstance(value, (list, tuple)):
            if value:
                out.append(flag)
                out.extend(_scalar(v) for v in value)
        else:
            out.extend([flag, _scalar(value)])
    return out


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, Mapping)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _hydra_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_hydra_value(v) for v in value) + "]"
    return str(value)


CommandSpec = Union[Sequence[str], str, Callable[[Run], Union[Sequence[str], str]]]


# --------------------------------------------------------------------------- collections


@dataclass(eq=False)
class Collection:
    """A sweep: a named set of runs that share a command template and defaults.

    Attributes:
        name: unique within the project; used in folder, job and fact names.
        runs: the runs. Ids must be unique.
        command: a list (params are appended as flags, see ``flags``), a format string
            (``"python train.py --lr {lr}"``; ``{run}`` and ``{collection}`` are also available),
            or a callable ``run -> list[str] | str``. A string is run by bash as written.
        resources: defaults for every run; a run's own ``resources`` override them.
        setup: shell lines run before the command (``module load ...``, ``conda activate ...``).
        results: per-run results folder, relative to the project root unless absolute.
            ``{collection}``, ``{run}`` and ``{attempt}`` are filled in.
        done: file in the results folder that marks success (optional).
        metrics: file in the results folder with metrics to collect (optional).
        flags: how list commands render params: ``kebab`` (default), ``as_is`` or ``hydra``.
        retry: default overrides for ``resubmit --cause``, e.g. ``{"timeout": {"resume": True}}``.
        max_attempts: stop resubmitting a run after this many attempts (attempts voided before
            reaching the scheduler, e.g. refused by sbatch, do not count).
        max_parallel: at most this many tasks of one array run at once.
        signal_before_end: e.g. ``"10m"``: send USR1 to the command this long before the time limit.
    """

    name: str
    runs: Sequence[Run]
    command: CommandSpec
    resources: Resources = field(default_factory=Resources)
    setup: Sequence[str] = ()
    results: str | None = "results/{collection}/{run}"
    done: str | None = None
    metrics: str | None = None
    flags: str = "kebab"
    retry: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    max_attempts: int | None = None
    max_parallel: int | None = None
    signal_before_end: str | None = None
    description: str = ""
    source: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        validate_name(self.name, "collection name")
        if self.flags not in FLAG_STYLES:
            raise DefinitionError(f"{self.name}: unknown flags style {self.flags!r}; use one of {', '.join(FLAG_STYLES)}.")
        if not isinstance(self.resources, Resources):
            raise DefinitionError(f"{self.name}: resources must be a Resources object.")
        if isinstance(self.setup, str):
            self.setup = [self.setup]
        self.setup = [str(line) for line in self.setup]
        if not (isinstance(self.command, (str, list, tuple)) or callable(self.command)):
            raise DefinitionError(f"{self.name}: command must be a list, a string or a callable.")
        if isinstance(self.command, (list, tuple)) and not self.command:
            raise DefinitionError(f"{self.name}: command is empty.")
        for cause, overrides in dict(self.retry).items():
            if cause not in _RETRY_CAUSES:
                raise DefinitionError(f"{self.name}: retry cause {cause!r} is unknown; use {', '.join(sorted(_RETRY_CAUSES))}.")
            unknown = set(overrides) - OVERRIDE_KEYS
            if unknown:
                raise DefinitionError(f"{self.name}: retry[{cause!r}] has unknown override(s) {', '.join(sorted(unknown))}.")
        for attr in ("max_attempts", "max_parallel"):
            value = getattr(self, attr)
            if value is not None and (not isinstance(value, int) or value < 1):
                raise DefinitionError(f"{self.name}: {attr} must be a positive integer.")
        runs = list(self.runs)
        seen: set[str] = set()
        for run in runs:
            if not isinstance(run, Run):
                raise DefinitionError(f"{self.name}: runs must be Run objects, got {type(run).__name__}.")
            if run.id in seen:
                raise DefinitionError(f"{self.name}: duplicate run id {run.id!r}.")
            seen.add(run.id)
        self.runs = runs
        self._by_id = {run.id: run for run in runs}

    # -- lookup -----------------------------------------------------------------------

    def run(self, run_id: str) -> Run:
        try:
            return self._by_id[run_id]
        except KeyError:
            raise KeyError(f"{self.name} has no run {run_id!r}") from None

    def __contains__(self, run_id: object) -> bool:
        return run_id in self._by_id

    # -- rendering --------------------------------------------------------------------

    def command_line(self, run: Run) -> str:
        """The command for ``run`` as one shell line (what the job executes)."""
        line = self._command_line(run)
        if not line.strip():
            raise DefinitionError(f"{self.name}/{run.id}: the command is empty.")
        return line

    def _command_line(self, run: Run) -> str:
        spec = self.command
        if callable(spec) and not isinstance(spec, (str, list, tuple)):
            result = spec(run)
            if isinstance(result, str):
                return result
            return shlex.join(str(x) for x in result)
        if isinstance(spec, str):
            for key in _RESERVED_FORMAT_KEYS:
                if key in run.params:
                    raise DefinitionError(
                        f"{self.name}/{run.id}: param {key!r} clashes with the built-in placeholder; rename it."
                    )
            try:
                return spec.format(**run.params, run=run.id, collection=self.name)
            except (KeyError, IndexError) as exc:
                raise DefinitionError(f"{self.name}/{run.id}: command placeholder {exc} has no value.") from None
            except ValueError as exc:
                raise DefinitionError(f"{self.name}/{run.id}: cannot read the command format string: {exc}.") from None
        return shlex.join([*(str(x) for x in spec), *render_flags(run.params, self.flags)])

    def resources_for(self, run: Run) -> Resources:
        return self.resources.merged(run.resources)

    def results_dir(self, run: Run, attempt: int | None = None) -> str | None:
        """The run's results folder (relative to the project root unless absolute)."""
        if self.results is None:
            return None
        values = {"collection": self.name, "run": run.id, "attempt": attempt if attempt is not None else "{attempt}"}
        try:
            return self.results.format(**values)
        except (KeyError, IndexError) as exc:
            raise DefinitionError(f"{self.name}: results placeholder {exc} is unknown; use {{collection}}, {{run}}, {{attempt}}.") from None

    def spec(self, run: Run) -> dict[str, Any]:
        """Everything that determines what the run does; changes are reported by ``plan``."""
        return {
            "params": run.params,
            "command": self.command_line(run),
            "resources": self.resources_for(run).sbatch_args(),
            "setup": list(self.setup),
            "results": self.results_dir(run),
            "done": self.done,
        }

    def spec_hash(self, run: Run) -> str:
        blob = json.dumps(self.spec(run), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    def with_runs(self, runs: Sequence[Run]) -> "Collection":
        return replace(self, runs=list(runs))
