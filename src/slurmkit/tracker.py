"""Refresh a collection: fold its facts, ask the scheduler, run recovery, keep final states."""

from __future__ import annotations

import time
from typing import Callable

from .backend.base import Backend, BackendError, JobRecord
from .define import Collection
from .fold import RECOVERY_DELAY, FactIndex, Snapshot, fold, index_facts, jobs_to_query
from .protocol import publish_observations, recover
from .store import _Base as FactStore

__all__ = ["refresh"]


def _query(collection: Collection, index: FactIndex, backend: Backend | None, now: float, delay: float) -> tuple[dict[str, JobRecord] | None, str | None]:
    if backend is None:
        return None, None
    ids, history = jobs_to_query(collection, index, now, delay)
    try:
        return (backend.query(ids, history) if ids else {}), None
    except BackendError as exc:
        return None, str(exc)


def refresh(
    collection: Collection,
    store: FactStore,
    backend: Backend | None,
    *,
    now: float | None = None,
    done_exists: Callable[[str], bool] | None = None,
    write: bool = True,
    delay: float = RECOVERY_DELAY,
) -> Snapshot:
    """The collection's current state.

    With ``write=True`` (default), stale submission groups are recovered and final scheduler
    states are kept as observation facts; if that changed anything, the scheduler is asked
    again and the state folded again. Recovery only voids a submitted group when the scheduler
    answered and did not know it.
    """
    now = time.time() if now is None else now
    done_files = [r.id for r in collection.runs if done_exists and done_exists(r.id)]
    messages: list[str] = []
    index = index_facts(store)
    records, error = _query(collection, index, backend, now, delay)
    snap = fold(collection, index, records, now, done_files=done_files, delay=delay)
    if write and (snap.recovery or snap.to_publish):
        before = len(store.names())
        messages = recover(store, backend if records is not None else None, snap.recovery)
        publish_observations(store, snap.to_publish)
        if len(store.names()) != before:
            index = index_facts(store)
            records, error = _query(collection, index, backend, now, delay)
            snap = fold(collection, index, records, now, done_files=done_files, delay=delay)
    snap.warnings.extend(messages)
    if error:
        snap.warnings.append(f"scheduler unavailable: {error}")
    return snap
