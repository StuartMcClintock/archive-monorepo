"""What the review found out about each saved call log. Used by the review and by the submission.

One line per review, by the checksum of the file. The latest line about a file counts. A verdict
says which questions led to it, and never repeats anything from the log.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Callable, Iterable, Iterator
from enum import StrEnum
from pathlib import Path
from typing import Any

from police_archive.config import ConfigError

NAME = "verdicts.jsonl"
RULES = 1  # Raise it when the patterns or the questions change. Then older verdicts do not count.


class Verdict(StrEnum):
    SAFE = "safe"
    UNCLEAR = "unclear"
    PRIVATE = "private"


# What --privacy-level lets through. None stands for a log that nobody reviewed.
LEVELS: dict[int, frozenset[Verdict | None]] = {
    1: frozenset({Verdict.PRIVATE, Verdict.UNCLEAR, Verdict.SAFE, None}),
    2: frozenset({Verdict.UNCLEAR, Verdict.SAFE}),
    3: frozenset({Verdict.SAFE}),
}
STRICTEST = 3
_SEVERITY = (Verdict.SAFE, Verdict.UNCLEAR, None, Verdict.PRIVATE)


def strictest(verdicts: Iterable[Verdict | None]) -> Verdict | None:
    """Of all versions of one address. The Wayback Machine takes the one that is there by then."""
    return max(verdicts, key=_SEVERITY.index)


def verdict_of(record: Any) -> Verdict | None:
    """None unless the record is from a review with the present rules."""
    if not isinstance(record, dict) or record.get("rules") != RULES:
        return None
    try:
        return Verdict(record.get("verdict"))
    except ValueError:
        return None


def read_records(folder: Path) -> dict[str, dict[str, Any]]:
    """By checksum. A line that a crash cut off is skipped, so its log is reviewed again."""
    records = {}
    try:
        with (folder / NAME).open("rb") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get("sha256"), str):
                    records[record["sha256"]] = record
    except FileNotFoundError:
        pass
    return records


@contextlib.contextmanager
def writer(folder: Path) -> Iterator[Callable[[dict[str, Any]], None]]:
    """Adds lines, each of which is on the disk before the next log is judged."""
    descriptor = os.open(
        folder / NAME, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ConfigError("another review is running") from exc
        size = handle.seek(0, os.SEEK_END)
        if size:
            handle.seek(size - 1)
            if handle.read(1) != b"\n":
                handle.write(b"\n")

        def add(record: dict[str, Any]) -> None:
            handle.write(json.dumps(record, sort_keys=True).encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        yield add
