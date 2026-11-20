"""Write-once fact storage.

The only operation that changes state is :meth:`Store.publish`: create a file with a given
name and body if no file of that name exists. It writes the body to a temporary file, flushes
it to disk, then hard-links it to the final name. ``link(2)`` fails if the name exists, and the
filesystem server checks that atomically, so publishing is also an exclusive claim across
nodes (measured on GPFS; see the design, section 12). Because the body is complete before the
name appears, a reader never sees a partial fact. Nothing is ever modified or deleted.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import socket
from pathlib import Path
from typing import Any

__all__ = ["MemoryStore", "Store", "StoreError"]


class StoreError(OSError):
    """The state folder cannot be written as required."""


def _check_name(name: str) -> None:
    if (
        not name
        or name.startswith(".")
        or "/" in name
        or "\0" in name
        or len(name.encode()) > 255
    ):
        raise ValueError(f"Invalid fact name {name!r}")


class _Base:
    """Shared helpers on top of ``publish``/``read``/``names``."""

    def publish(self, name: str, body: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, name: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def names(self) -> list[str]:  # pragma: no cover - interface
        raise NotImplementedError

    def claim(self, name: str, body: str) -> tuple[bool, str]:
        """Publish ``body`` under ``name``; return (we won, the winning body)."""
        if self.publish(name, body):
            return True, body
        return False, self.read(name)

    def publish_json(self, name: str, data: Any) -> bool:
        return self.publish(name, json.dumps(data, sort_keys=True))

    def claim_json(self, name: str, data: Any) -> tuple[bool, Any]:
        won, body = self.claim(name, json.dumps(data, sort_keys=True))
        return won, json.loads(body)

    def read_json(self, name: str) -> Any:
        return json.loads(self.read(name))


class Store(_Base):
    """Facts of one collection, in one folder on a shared filesystem."""

    def __init__(self, folder: str | os.PathLike):
        self.folder = Path(folder)
        self._cache: dict[str, str] = {}
        self._host = socket.gethostname().split(".")[0] or "host"

    def __repr__(self) -> str:
        return f"Store({str(self.folder)!r})"

    def publish(self, name: str, body: str) -> bool:
        _check_name(name)
        final = self.folder / name
        if name in self._cache or final.exists():
            return False
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.folder / f".tmp~{self._host}~{os.getpid()}~{secrets.token_hex(6)}"
        data = body.encode()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, final)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                raise StoreError(
                    exc.errno,
                    f"{self.folder} does not support hard links, which slurmkit needs for safe claims. "
                    "Set paths.state_dir in .slurmkit/config.toml to a folder on a POSIX filesystem.",
                ) from None
            raise
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        self._cache[name] = body
        return True

    def read(self, name: str) -> str:
        _check_name(name)
        body = self._cache.get(name)
        if body is None:
            body = (self.folder / name).read_text()
            self._cache[name] = body
        return body

    def exists(self, name: str) -> bool:
        return name in self._cache or (self.folder / name).exists()

    def names(self) -> list[str]:
        try:
            entries = os.listdir(self.folder)
        except FileNotFoundError:
            return []
        return sorted(n for n in entries if not n.startswith("."))


class MemoryStore(_Base):
    """In-memory store with the same semantics, for tests and simulations."""

    def __init__(self) -> None:
        self.facts: dict[str, str] = {}

    def publish(self, name: str, body: str) -> bool:
        _check_name(name)
        if name in self.facts:
            return False
        self.facts[name] = body
        return True

    def read(self, name: str) -> str:
        return self.facts[name]

    def exists(self, name: str) -> bool:
        return name in self.facts

    def names(self) -> list[str]:
        return sorted(self.facts)
