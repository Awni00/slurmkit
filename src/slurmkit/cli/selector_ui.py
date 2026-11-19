"""Arrow-key selector helpers backed by InquirerPy."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import sys
from typing import TypeAlias


class SelectorUnavailableError(RuntimeError):
    """Raised when arrow-key selector UI cannot be used."""


@dataclass(frozen=True)
class _SelectionOption:
    value: str
    label: str


@dataclass(frozen=True)
class SelectionSeparator:
    label: str


SelectOneOption: TypeAlias = tuple[str, str] | SelectionSeparator


def _ensure_tty() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SelectorUnavailableError("interactive selector requires a TTY")


def _inquirer():
    try:
        from InquirerPy import inquirer
    except Exception as exc:  # pragma: no cover - environment dependent
        raise SelectorUnavailableError("InquirerPy unavailable") from exc
    return inquirer


@contextmanager
def _no_cpr_env():
    previous = os.environ.get("PROMPT_TOOLKIT_NO_CPR")
    os.environ["PROMPT_TOOLKIT_NO_CPR"] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("PROMPT_TOOLKIT_NO_CPR", None)
        else:
            os.environ["PROMPT_TOOLKIT_NO_CPR"] = previous


def select_one(
    title: str,
    options: list[SelectOneOption],
    *,
    default_value: str | None = None,
) -> str | None:
    """Return selected value, None on cancel, or raise SelectorUnavailableError."""
    _ensure_tty()
    if not options:
        return None

    inquirer = _inquirer()
    try:
        from InquirerPy.separator import Separator
    except Exception as exc:
        raise SelectorUnavailableError("InquirerPy separator support unavailable") from exc

    choices = []
    for option in options:
        if isinstance(option, SelectionSeparator):
            choices.append(Separator(option.label))
            continue
        value, label = option
        choices.append(_SelectionOption(value=value, label=label))

    try:
        with _no_cpr_env():
            result = inquirer.select(
                message=title,
                choices=[
                    item
                    if not isinstance(item, _SelectionOption)
                    else {"name": item.label, "value": item.value}
                    for item in choices
                ],
                default=default_value,
                pointer=">",
                vi_mode=False,
                mandatory=False,
                raise_keyboard_interrupt=True,
            ).execute()
    except (KeyboardInterrupt, EOFError):
        return None
    except Exception as exc:
        raise SelectorUnavailableError("selector runtime failed") from exc

    if result is None:
        return None
    return str(result)


def select_text(
    message: str,
    *,
    default_value: str = "",
    multiline: bool = False,
) -> str | None:
    """Return typed text, None on cancel, or raise SelectorUnavailableError."""
    _ensure_tty()

    inquirer = _inquirer()
    try:
        with _no_cpr_env():
            result = inquirer.text(
                message=message,
                default=default_value,
                vi_mode=False,
                mandatory=False,
                multiline=multiline,
                raise_keyboard_interrupt=True,
            ).execute()
    except (KeyboardInterrupt, EOFError):
        return None
    except Exception as exc:
        raise SelectorUnavailableError("selector runtime failed") from exc

    if result is None:
        return None
    return str(result)


def select_fuzzy(
    title: str,
    options: list[tuple[str, str]],
    *,
    default_value: str | None = None,
) -> str | None:
    """Return a value from a fuzzy prompt, or None on cancel."""
    _ensure_tty()
    if not options:
        return None

    choices = [_SelectionOption(value=value, label=label) for value, label in options]
    inquirer = _inquirer()
    try:
        with _no_cpr_env():
            result = inquirer.fuzzy(
                message=title,
                choices=[{"name": item.label, "value": item.value} for item in choices],
                default=default_value,
                vi_mode=False,
                mandatory=False,
                raise_keyboard_interrupt=True,
            ).execute()
    except (KeyboardInterrupt, EOFError):
        return None
    except Exception as exc:
        raise SelectorUnavailableError("selector runtime failed") from exc

    if result is None:
        return None
    return str(result)
