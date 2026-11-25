"""Find collections: by definition file (``PATH`` or ``PATH:NAME``) or by name.

A name is resolved through the collection's state: ``submit`` records the definition file
(relative to the project root) in every manifest, and the latest manifest wins. A path always
works, so a moved definition is found again by passing its path once.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import facts
from .define import Collection, DefinitionError
from .load import load_collections
from .project import Project
from .store import Store

__all__ = ["check_source", "collection_names", "definition_source", "relative_source", "resolve"]


DOCTOR_COLLECTION = "_doctor"  # `doctor --job`'s test runs: not a user collection


def collection_names(project: Project) -> list[str]:
    """Collections that have state in this project."""
    if not project.state_dir.is_dir():
        return []
    return sorted(p.name for p in project.state_dir.iterdir()
                  if p.is_dir() and not p.name.startswith(".") and p.name != DOCTOR_COLLECTION)


def relative_source(project: Project, collection: Collection) -> str | None:
    if not collection.source:
        return None
    path = Path(collection.source).resolve()
    try:
        return str(path.relative_to(project.root))
    except ValueError:
        return str(path)


def definition_source(project: Project, name: str) -> Path | None:
    """The definition file recorded by the latest submission of ``name``."""
    store = Store(project.collection_state(name))
    best: tuple[float, str] | None = None
    for fact_name in store.names():
        f = facts.parse(fact_name)
        if f is None or f.kind != "manifest":
            continue
        body = store.read_json(fact_name)
        source = body.get("source") if isinstance(body, dict) else None
        if source:
            key = (float(body.get("created") or 0), source)
            if best is None or key > best:
                best = key
    if best is None:
        return None
    return project.resolve(best[1])


def check_source(project: Project, collection: Collection) -> None:
    """Refuse to submit ``collection`` from a second file while the file its state records still
    defines a collection of that name (their runs would share one state folder). A recorded file
    that is gone, or no longer defines the name, means the definition moved: that is allowed."""
    if not collection.source:
        return
    recorded = definition_source(project, collection.name)
    here = Path(collection.source).resolve()
    if recorded is None or recorded.resolve() == here or not recorded.is_file():
        return
    try:
        names = {c.name for c in load_collections(recorded)}
    except DefinitionError:
        return  # the old file no longer loads: treat it as moved
    if collection.name in names:
        raise DefinitionError(
            f"Collection {collection.name!r} is already defined in {recorded}, "
            f"and {here} defines it too; they would share one state folder. Rename one of them "
            "(or delete or rename it in the old file if the definition moved).")


def _looks_like_path(target: str) -> bool:
    return target.endswith(".py") or os.sep in target or Path(target).is_file()


def resolve(project: Project, target: str, *, many: bool = False) -> list[Collection]:
    """The collection(s) ``target`` names. ``many`` allows a file that defines several."""
    # NAME never contains ":" or "/", so the last colon separates it (a folder may contain ":").
    path_part, _, name = target.rpartition(":") if ":" in target and not Path(target).exists() else (target, "", "")
    if _looks_like_path(path_part):
        found = load_collections(path_part)
        if name:
            found = [c for c in found if c.name == name]
            if not found:
                raise DefinitionError(f"{path_part} has no collection named {name!r}.")
        if len(found) > 1 and not many:
            names = ", ".join(c.name for c in found)
            raise DefinitionError(f"{path_part} defines several collections ({names}); add :NAME, e.g. {path_part}:{found[0].name}.")
        for c in found:
            check_source(project, c)
        return found
    name = target
    source = definition_source(project, name)
    if source is None:
        known = collection_names(project)
        if name in known:
            raise DefinitionError(f"Collection {name!r} has state but no recorded definition file (its submissions did not record one); "
                                  "pass the definition file once (PATH or PATH:NAME).")
        hint = f" Known: {', '.join(known)}." if known else ""
        raise DefinitionError(f"No collection {name!r} has been submitted in this project; pass its definition file instead.{hint}")
    if not source.is_file():
        raise DefinitionError(f"Collection {name!r} was defined in {source}, which no longer exists; pass its definition file.")
    for c in load_collections(source):
        if c.name == name:
            return [c]
    raise DefinitionError(f"{source} no longer defines a collection named {name!r}; pass the file that does.")
