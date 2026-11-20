"""Names of fact files.

A collection's state is a folder of immutable files ("facts"). Everything about a fact that
the fold needs to sort or filter is in its name; bodies hold details (JSON).

Run facts (``<run>`` never contains ``~`` and never starts with ``@`` or ``.``)::

    <run>~a<n>~intent                 claim on attempt n (exclusive)
    <run>~a<n>~exit~r<R>~<status>     the command returned <status> (an int, or "setup")
    <run>~a<n>~done~r<R>              the done file was created or changed during restart R
    <run>~a<n>~obs~r<R>~<STATE>       a final SLURM state, kept after sacct forgets it

Collection facts::

    @sub~<token>~g<g>~manifest        task index -> attempt, for one array (exclusive)
    @sub~<token>~g<g>~bind            the array's job id, or void (exclusive)
    @notify~<event>~<key>             one notification (exclusive)
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "Fact",
    "bind",
    "done",
    "exit_",
    "intent",
    "manifest",
    "notify",
    "obs",
    "parse",
]

SEP = "~"
_ATTEMPT = re.compile(r"^a([1-9][0-9]*)$")
_RESTART = re.compile(r"^r(0|[1-9][0-9]*)$")
_GROUP = re.compile(r"^g(0|[1-9][0-9]*)$")
_TOKEN = re.compile(r"^[a-z0-9]{4,32}$")
_STATE = re.compile(r"^[A-Z_]{2,32}$")
_STATUS = re.compile(r"^(-?[0-9]{1,3}|setup)$")
_KEY = re.compile(r"^[A-Za-z0-9._+=-]{1,160}$")


def intent(run: str, n: int) -> str:
    return f"{run}~a{n}~intent"


def exit_(run: str, n: int, restart: int, status: int | str) -> str:
    return f"{run}~a{n}~exit~r{restart}~{status}"


def done(run: str, n: int, restart: int) -> str:
    return f"{run}~a{n}~done~r{restart}"


def obs(run: str, n: int, restart: int, state: str) -> str:
    return f"{run}~a{n}~obs~r{restart}~{state}"


def manifest(token: str, group: int) -> str:
    return f"@sub~{token}~g{group}~manifest"


def bind(token: str, group: int) -> str:
    return f"@sub~{token}~g{group}~bind"


def notify(event: str, key: str) -> str:
    return f"@notify~{event}~{key}"


@dataclass(frozen=True)
class Fact:
    name: str
    kind: str  # intent | exit | done | obs | manifest | bind | notify
    run: str | None = None
    attempt: int | None = None
    restart: int | None = None
    value: str | None = None  # exit status, obs state, notify key
    token: str | None = None
    group: int | None = None
    event: str | None = None

    @property
    def attempt_key(self) -> str:
        """``<run>~a<n>``: how manifests refer to attempts."""
        return f"{self.run}~a{self.attempt}"


def parse(name: str) -> Fact | None:
    """Parse a fact name; ``None`` for anything that is not a fact (temporary files, strays)."""
    if not name or name.startswith("."):
        return None
    parts = name.split(SEP)
    if parts[0] == "@sub":
        if len(parts) == 4 and _TOKEN.match(parts[1]) and _GROUP.match(parts[2]) and parts[3] in ("manifest", "bind"):
            return Fact(name, parts[3], token=parts[1], group=int(parts[2][1:]))
        return None
    if parts[0] == "@notify":
        if len(parts) == 3 and _KEY.match(parts[1]) and _KEY.match(parts[2]):
            return Fact(name, "notify", event=parts[1], value=parts[2])
        return None
    if parts[0].startswith("@") or len(parts) < 3:
        return None
    run, attempt_part, kind = parts[0], parts[1], parts[2]
    m = _ATTEMPT.match(attempt_part)
    if not m:
        return None
    n = int(m.group(1))
    if kind == "intent" and len(parts) == 3:
        return Fact(name, "intent", run=run, attempt=n)
    if len(parts) < 4:
        return None
    r = _RESTART.match(parts[3])
    if not r:
        return None
    restart = int(r.group(1))
    if kind == "done" and len(parts) == 4:
        return Fact(name, "done", run=run, attempt=n, restart=restart)
    if kind == "exit" and len(parts) == 5 and _STATUS.match(parts[4]):
        return Fact(name, "exit", run=run, attempt=n, restart=restart, value=parts[4])
    if kind == "obs" and len(parts) == 5 and _STATE.match(parts[4]):
        return Fact(name, "obs", run=run, attempt=n, restart=restart, value=parts[4])
    return None
