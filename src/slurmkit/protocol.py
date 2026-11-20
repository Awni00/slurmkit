"""The steps of a submission, each a single publish or claim.

``submit`` runs them in this order for each submission group (one array):

1. :func:`claim_attempt` for every run in the group (losers are dropped);
2. :func:`publish_manifest` for the runs it won;
3. :func:`group_bind` to check nobody voided the group meanwhile, then ``sbatch``;
4. :func:`bind_submitted` with the array id; if the group was voided, cancel the array.

The job wrapper calls :func:`bind_from_job` before running anything, so a job whose group was
voided (or bound to another array) never runs its command. Recovery (:func:`recover`) decides
the bind of groups left unbound by a submitter that stopped or crashed.

Any of these processes can stop between any two steps; the design (section 5) explains why
the facts stay consistent.
"""

from __future__ import annotations

import os
import secrets
import socket
import time
from typing import Any, Iterable, Mapping, Sequence

from . import facts
from .backend.base import Backend, BackendError
from .fold import Recovery
from .store import _Base as FactStore

__all__ = [
    "bind_from_job",
    "bind_submitted",
    "claim_attempt",
    "group_bind",
    "job_name",
    "new_token",
    "publish_manifest",
    "publish_observations",
    "recover",
    "void_group",
]


def new_token() -> str:
    return secrets.token_hex(4)


def job_name(collection: str, token: str, group: int) -> str:
    return f"{collection}.{token}.g{group}"


def _origin() -> dict[str, Any]:
    return {"host": socket.gethostname().split(".")[0], "pid": os.getpid()}


def claim_attempt(store: FactStore, run: str, n: int, token: str, group: int, details: Mapping[str, Any], now: float | None = None) -> bool:
    """Claim attempt ``n`` of ``run`` for submission group (token, group)."""
    body = {**details, "run": run, "attempt": n, "token": token, "group": group, "created": now if now is not None else time.time(), **_origin()}
    return store.publish_json(facts.intent(run, n), body)


def publish_manifest(
    store: FactStore,
    token: str,
    group: int,
    tasks: Sequence[str],
    *,
    collection: str,
    details: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> bool:
    """Record which attempt each array task runs (``tasks[i]`` is ``"<run>~a<n>"``)."""
    body = {
        **(details or {}),
        "token": token,
        "group": group,
        "tasks": list(tasks),
        "job_name": job_name(collection, token, group),
        "created": now if now is not None else time.time(),
        **_origin(),
    }
    return store.publish_json(facts.manifest(token, group), body)


def group_bind(store: FactStore, token: str, group: int) -> Mapping[str, Any] | None:
    name = facts.bind(token, group)
    return store.read_json(name) if store.exists(name) else None


def bind_submitted(store: FactStore, token: str, group: int, array_id: str) -> str:
    """After ``sbatch``: "bound" (we or the job itself bound it), "void" or "other" (cancel the array)."""
    won, body = store.claim_json(facts.bind(token, group), {"job": array_id, "by": "submit", **_origin()})
    if won or body.get("job") == array_id:
        return "bound"
    return "void" if body.get("void") else "other"


def void_group(store: FactStore, token: str, group: int, why: str) -> bool:
    """Mark a group as never submitted (only after the scheduler definitely refused it)."""
    won, _ = store.claim_json(facts.bind(token, group), {"void": True, "why": why, "by": "submit", **_origin()})
    return won


def bind_from_job(store: FactStore, token: str, group: int, array_id: str) -> bool:
    """At job start: True if this array is (now) the group's job, so the command may run."""
    won, body = store.claim_json(facts.bind(token, group), {"job": array_id, "by": "job", **_origin()})
    return won or body.get("job") == array_id


def recover(store: FactStore, backend: Backend | None, recoveries: Iterable[Recovery]) -> list[str]:
    """Decide the bind of stale groups. Never voids a group unless the scheduler answered."""
    messages = []
    for rec in recoveries:
        name = facts.bind(rec.token, rec.group)
        if rec.action == "void":
            won, body = store.claim_json(name, {"void": True, "why": rec.reason, "by": "recover", **_origin()})
            messages.append(f"group {rec.token}.g{rec.group}: " + ("voided (" + rec.reason + ")" if won else f"already decided: {body}"))
            continue
        if backend is None or not rec.job_name:
            continue
        try:
            found = backend.find(rec.job_name, rec.since or 0.0)
        except BackendError as exc:
            messages.append(f"group {rec.token}.g{rec.group}: scheduler lookup failed ({exc}); will retry")
            continue
        if found:
            # More than one array with the same name cannot come from slurmkit's submit; bind the
            # first and the others fence themselves at start.
            won, body = store.claim_json(name, {"job": sorted(found, key=int)[0], "by": "recover", "found": found, **_origin()})
            messages.append(f"group {rec.token}.g{rec.group}: " + (f"found job {body['job']}" if won else f"already decided: {body}"))
        else:
            won, body = store.claim_json(name, {"void": True, "why": "not found in the scheduler", "by": "recover", **_origin()})
            messages.append(f"group {rec.token}.g{rec.group}: " + ("voided (not found in the scheduler)" if won else f"already decided: {body}"))
    return messages


def publish_observations(store: FactStore, observations: Iterable[tuple[str, Mapping[str, Any]]]) -> int:
    return sum(1 for name, body in observations if store.publish_json(name, dict(body)))
