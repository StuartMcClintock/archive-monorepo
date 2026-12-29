"""Untrusted downloads live here until released, and stay here for good when refused."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path
from typing import Any

from police_archive.util import atomic_write_json, iso


class StorageLimitError(Exception):
    """A configured byte budget would be exceeded."""


class ByteBudget:
    """Counts bytes against a limit, and against an optional shared parent budget.

    Used only from the event loop thread, so no lock is needed.
    """

    def __init__(self, limit: int, used: int = 0, parent: ByteBudget | None = None) -> None:
        self._limit = limit
        self._used = used
        self.parent = parent
        self._refused = False

    @property
    def used(self) -> int:
        return self._used

    @property
    def full(self) -> bool:
        """This budget or its parent refused something or is used up, whatever was given back."""
        own = self._refused or self._used >= self._limit
        return own or (self.parent is not None and self.parent.full)

    def take(self, amount: int) -> None:
        if self._used + amount > self._limit:
            self._refused = True
            raise StorageLimitError(f"storage budget of {self._limit} bytes reached")
        if self.parent:
            self.parent.take(amount)
        self._used += amount

    def give_back(self, amount: int) -> None:
        self._used -= amount
        if self.parent:
            self.parent.give_back(amount)


def directory_bytes(root: Path) -> int:
    total = 0
    for directory, _, names in os.walk(root, followlinks=False):
        for name in names:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except FileNotFoundError:
                continue
    return total


class Quarantine:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._incoming = root / "incoming"
        self._rejected = root / "rejected"

    def discard_interrupted(self) -> None:
        """Drop partial downloads left by a crash. Call only while holding the run lock."""
        shutil.rmtree(self._incoming, ignore_errors=True)

    def new_incoming(self, run_id: str, department_id: str) -> Path:
        directory = self._incoming / run_id / department_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{secrets.token_hex(16)}.bin"

    def reject(self, path: Path, department_id: str, sha256: str, record: dict[str, Any]) -> None:
        """Move a refused file aside under a neutral name, with a sidecar explaining why."""
        directory = self._rejected / department_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{sha256}.bin"
        os.replace(path, target)
        os.chmod(target, 0o400)
        atomic_write_json(
            directory / f"{sha256}.json", record | {"sha256": sha256, "quarantined_at": iso()}
        )
