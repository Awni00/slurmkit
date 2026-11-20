"""The project: its root folder, ``.slurmkit/config.toml`` and where state, scripts and logs live."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as _toml  # type: ignore[no-redef]

from .define import Resources

__all__ = ["CONFIG_DIR", "CONFIG_FILE", "ConfigError", "Project", "find_root"]

CONFIG_DIR = ".slurmkit"
CONFIG_FILE = "config.toml"
_RESOURCE_KEYS = {f.name for f in fields(Resources)}
_KNOWN_SECTIONS = {"defaults", "paths", "notify", "submit"}


class ConfigError(ValueError):
    """The project config is missing or invalid."""


def find_root(start: str | os.PathLike | None = None) -> Path | None:
    """The nearest folder at or above ``start`` that contains ``.slurmkit/``."""
    here = Path(start or os.getcwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / CONFIG_DIR).is_dir():
            return folder
    return None


@dataclass
class Project:
    root: Path
    config: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, start: str | os.PathLike | None = None) -> "Project":
        root = find_root(start)
        if root is None:
            raise ConfigError("Not inside a slurmkit project (no .slurmkit/ folder here or above). Run `slurmkit init`.")
        return cls.at(root)

    @classmethod
    def at(cls, root: str | os.PathLike) -> "Project":
        root = Path(root).resolve()
        path = root / CONFIG_DIR / CONFIG_FILE
        config: dict[str, Any] = {}
        if path.exists():
            try:
                config = _toml.loads(path.read_text())
            except _toml.TOMLDecodeError as exc:
                raise ConfigError(f"{path}: {exc}") from None
        unknown = set(config) - _KNOWN_SECTIONS
        if unknown:
            raise ConfigError(f"{path}: unknown section(s) {', '.join(sorted(unknown))}; expected {', '.join(sorted(_KNOWN_SECTIONS))}.")
        project = cls(root=root, config=config)
        project.defaults  # validate early
        return project

    # -- paths -------------------------------------------------------------------------

    def _path_setting(self, key: str, default: str) -> Path:
        value = (self.config.get("paths") or {}).get(key)
        path = Path(os.path.expandvars(os.path.expanduser(value))) if value else Path(default)
        return path if path.is_absolute() else self.root / path

    @property
    def state_dir(self) -> Path:
        return self._path_setting("state_dir", f"{CONFIG_DIR}/state")

    @property
    def log_dir(self) -> Path:
        return self._path_setting("log_dir", f"{CONFIG_DIR}/logs")

    @property
    def scripts_dir(self) -> Path:
        return self.root / CONFIG_DIR / "scripts"

    def collection_state(self, name: str) -> Path:
        return self.state_dir / name

    def resolve(self, path: str | os.PathLike) -> Path:
        """A path from a definition: relative paths are relative to the project root."""
        p = Path(os.path.expanduser(str(path)))
        return p if p.is_absolute() else self.root / p

    # -- settings ----------------------------------------------------------------------

    @property
    def defaults(self) -> Resources:
        table = dict(self.config.get("defaults") or {})
        unknown = set(table) - _RESOURCE_KEYS
        if unknown:
            raise ConfigError(f"[defaults]: unknown key(s) {', '.join(sorted(unknown))}; expected {', '.join(sorted(_RESOURCE_KEYS))}.")
        if "extra" in table:
            table["extra"] = tuple(table["extra"])
        return Resources(**table)

    @property
    def max_array_size(self) -> int:
        """Largest array slurmkit submits (clusters cap it; Misha allows 10,000 tasks)."""
        value = (self.config.get("submit") or {}).get("max_array_size", 1000)
        if not isinstance(value, int) or value < 1:
            raise ConfigError("[submit] max_array_size must be a positive integer.")
        return value

    @property
    def notify(self) -> Mapping[str, Any]:
        return self.config.get("notify") or {}

    def under_home(self) -> bool:
        """True when state or logs would land under $HOME (file-count quotas on many clusters)."""
        home = Path.home().resolve()
        for path in (self.state_dir, self.log_dir):
            try:
                path.resolve().relative_to(home)
                return True
            except ValueError:
                continue
        return False
