"""Import collection definitions from Python files."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path

from .define import Collection, DefinitionError
from .project import find_root

__all__ = ["load_collection", "load_collections"]


def load_collections(path: str | os.PathLike) -> list[Collection]:
    """Import ``path`` and return its ``COLLECTION`` (or every entry of ``COLLECTIONS``).

    The file's folder and the project root are put on ``sys.path`` while it is imported,
    so definitions can import helpers that live next to them or in the project.
    """
    path = Path(path).resolve()
    if not path.is_file():
        raise DefinitionError(f"No collection file at {path}")
    module_name = "_slurmkit_def_" + hashlib.sha1(str(path).encode()).hexdigest()[:12]
    extra = [str(path.parent)]
    root = find_root(path.parent)
    if root is not None:
        extra.append(str(root))
    added = [p for p in extra if p not in sys.path]
    sys.path[:0] = added
    before = set(sys.modules)
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise DefinitionError(f"Cannot import {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except DefinitionError:
            raise
        except Exception as exc:
            raise DefinitionError(f"Importing {path} failed: {type(exc).__name__}: {exc}") from exc
        finally:
            sys.modules.pop(module_name, None)
    finally:
        for p in added:
            try:
                sys.path.remove(p)
            except ValueError:
                pass
        _forget_local_modules(before, extra)

    if hasattr(module, "COLLECTIONS"):
        found = list(module.COLLECTIONS)
    elif hasattr(module, "COLLECTION"):
        found = [module.COLLECTION]
    else:
        found = _module_collections(module, path)
    names: set[str] = set()
    for item in found:
        if not isinstance(item, Collection):
            raise DefinitionError(f"{path}: expected slurmkit.Collection objects, got {type(item).__name__}.")
        if item.name in names:
            raise DefinitionError(f"{path}: two collections are named {item.name!r}.")
        names.add(item.name)
        item.source = str(path)
    return found


def _forget_local_modules(before: set[str], folders: list[str]) -> None:
    """Drop modules that importing a definition loaded from its own folder or the project (helpers
    such as ``common.py``), so the next definition imports its own helpers of the same name.
    Installed packages (site-packages, a virtual environment inside the project) stay loaded."""
    roots = [Path(f).resolve() for f in folders]
    prefixes = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
    for name in set(sys.modules) - before:
        if name == "slurmkit" or name.startswith("slurmkit."):  # a second copy would break isinstance checks
            continue
        file = getattr(sys.modules.get(name), "__file__", None)
        if not file:
            continue
        path = Path(file).resolve()
        if "site-packages" in path.parts or "dist-packages" in path.parts:
            continue
        if any(path.is_relative_to(p) for p in prefixes):
            continue
        if any(path.is_relative_to(r) for r in roots):
            sys.modules.pop(name, None)


def _module_collections(module, path: Path) -> list[Collection]:
    """Without COLLECTION or COLLECTIONS, the one Collection bound at module level."""
    by_id: dict[int, tuple[str, Collection]] = {}
    for var, value in vars(module).items():
        if isinstance(value, Collection) and not var.startswith("_"):
            by_id.setdefault(id(value), (var, value))
    if len(by_id) == 1:
        return [next(iter(by_id.values()))[1]]
    if not by_id:
        raise DefinitionError(f"{path} defines no collection: assign a slurmkit.Collection at module level "
                              "(or list several in COLLECTIONS).")
    names = ", ".join(var for var, _ in by_id.values())
    raise DefinitionError(f"{path} has several Collection variables ({names}); "
                          f"list the ones to use in COLLECTIONS = [...].")


def load_collection(path: str | os.PathLike, name: str | None = None) -> Collection:
    """The single collection in ``path``, or the one called ``name``."""
    found = load_collections(path)
    if name is not None:
        for item in found:
            if item.name == name:
                return item
        raise DefinitionError(f"{path} has no collection named {name!r} (found: {', '.join(c.name for c in found)}).")
    if len(found) != 1:
        raise DefinitionError(f"{path} defines {len(found)} collections; pick one by name ({', '.join(c.name for c in found)}).")
    return found[0]
