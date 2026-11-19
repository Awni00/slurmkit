"""Main CLI entry point for the Typer-based slurmkit application."""

from __future__ import annotations

import importlib
import os
import sys
from typing import List, Optional, Tuple

import typer

from slurmkit.cli.app import app
from slurmkit.collections import CollectionLockTimeout
from slurmkit.slurm import SlurmCommandError

# Errors a user can cause or fix (bad input, missing files, an unreachable
# SLURM). They print one "Error: ..." line instead of a traceback. Set
# SLURMKIT_DEBUG=1 to see the full traceback.
_USER_ERRORS = (
    FileNotFoundError,
    FileExistsError,
    NotADirectoryError,
    PermissionError,
    ValueError,
    KeyError,
    CollectionLockTimeout,
    SlurmCommandError,
)


def _exception_types(name: str) -> Tuple[type, ...]:
    """Collect ``name`` from click and from typer's vendored click (newer typer)."""
    found = []
    for module_name in ("click.exceptions", "typer._click.exceptions", "typer.exceptions", "typer"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        candidate = getattr(module, name, None)
        if isinstance(candidate, type) and candidate not in found:
            found.append(candidate)
    return tuple(found)


_EXIT_TYPES = _exception_types("Exit")
_ABORT_TYPES = _exception_types("Abort")
_CLICK_ERROR_TYPES = _exception_types("ClickException")


def _format_user_error(exc: BaseException) -> str:
    if isinstance(exc, KeyError) and exc.args:
        return f"missing key {exc.args[0]!r}"
    message = str(exc).strip()
    return message or exc.__class__.__name__


def main(argv: Optional[List[str]] = None) -> int:
    """Run the slurmkit CLI and return an exit code."""
    debug = os.environ.get("SLURMKIT_DEBUG", "").strip().lower() in {"1", "true", "yes"}
    try:
        result = app(
            args=argv,
            prog_name="slurmkit",
            standalone_mode=False,
        )
    except KeyboardInterrupt:
        typer.echo("\nAborted.", err=True)
        return 130
    except _EXIT_TYPES as exc:
        return int(getattr(exc, "exit_code", 0) or 0)
    except _ABORT_TYPES:
        typer.echo("Aborted.", err=True)
        return 130
    except _CLICK_ERROR_TYPES as exc:
        exc.show()
        return int(getattr(exc, "exit_code", 2))
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1
    except _USER_ERRORS as exc:
        if debug:
            raise
        typer.secho(f"Error: {_format_user_error(exc)}", err=True, fg="red")
        return 1

    if isinstance(result, int):
        return result
    return 0


if __name__ == "__main__":
    sys.exit(main())
