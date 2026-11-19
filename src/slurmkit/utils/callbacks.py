"""Load user-provided Python callbacks from files."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Union


def load_callback(
    file_path: Union[str, Path],
    function_name: str,
    *,
    label: str = "callback",
) -> Callable[..., Any]:
    """Import ``function_name`` from a Python file.

    Each load uses a unique module name, so two callback files never shadow
    each other, and the file's directory is importable while it loads.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"{label} file not found: {path}")

    module_name = f"slurmkit_user_{path.stem}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    parent = str(path.resolve().parent)
    added = parent not in sys.path
    if added:
        sys.path.insert(0, parent)
    try:
        spec.loader.exec_module(module)
    finally:
        if added:
            try:
                sys.path.remove(parent)
            except ValueError:
                pass

    callback = getattr(module, function_name, None)
    if callback is None:
        raise AttributeError(f"{label} function '{function_name}' not found in {path}")
    if not callable(callback):
        raise TypeError(f"{label} '{function_name}' in {path} is not callable")
    return callback
