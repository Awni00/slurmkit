"""Option validation helpers with "did you mean" suggestions."""

from __future__ import annotations

import difflib
from typing import Callable, Iterable, Optional, Sequence

import typer


def suggest(value: str, candidates: Iterable[str]) -> Optional[str]:
    """Return the closest candidate to ``value`` (or None)."""
    matches = difflib.get_close_matches(str(value), list(candidates), n=1, cutoff=0.6)
    return matches[0] if matches else None


def choice_error(value: str, choices: Sequence[str], *, aliases: Sequence[str] = ()) -> str:
    hint = suggest(value, [*choices, *aliases])
    message = f"'{value}'."
    if hint:
        message += f" Did you mean '{hint}'?"
    message += f" Choose from: {', '.join(choices)}."
    return message


def choice(
    choices: Sequence[str],
    *,
    aliases: Optional[dict[str, str]] = None,
    allow_none: bool = True,
) -> Callable[[Optional[str]], Optional[str]]:
    """Build a Typer callback that accepts only ``choices`` (case-insensitive).

    ``aliases`` maps extra accepted spellings to a canonical choice.
    """
    alias_map = {key.lower(): target for key, target in (aliases or {}).items()}
    valid = {item.lower(): item for item in choices}

    def _callback(value: Optional[str]) -> Optional[str]:
        if value is None:
            if allow_none:
                return None
            raise typer.BadParameter("a value is required.")
        normalized = str(value).strip().lower()
        if normalized in valid:
            return valid[normalized]
        if normalized in alias_map:
            return alias_map[normalized]
        raise typer.BadParameter(choice_error(value, choices, aliases=list(alias_map)))

    return _callback


UI_MODES = ("plain", "rich", "auto")
SUBMIT_FILTERS = ("unsubmitted", "all")
SHOW_STATES = ("all", "pending", "running", "completed", "failed", "unknown", "not_submitted")
EXPORT_FORMATS = ("csv", "tsv", "json")
