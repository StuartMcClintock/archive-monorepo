"""Which departments an earlier run did not finish, so that another one can go on with them."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from police_archive.config import ConfigError, Mode
from police_archive.models import Category
from police_archive.util import UnsafePathError, read_regular

RUN = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
LATEST = "latest"
FINISHED = "finished"
# Another try can help after a bad moment of a website. After two in a row it would only cost.
NO_PROGRESS = frozenset({"stalled", "no_accessible_source"})
MAX_FILE = 64 * 1024 * 1024


@dataclass(frozen=True)
class Earlier:
    run_id: str
    requested: list[str]
    unfinished: list[str]  # In the order of the run.
    stuck: list[str]  # No progress in this run and in the one before it. Not in `unfinished`.
    mode: Mode
    workers: int
    no_limits: bool
    categories: list[Category]


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(read_regular(path, MAX_FILE))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _reason(run: Path, department: str) -> str | None:
    """Why a department ended in that run, or None if it did not. Written when it ends, so this
    also works for a run that was stopped or cut off."""
    try:
        return str(_load(run / "department-results" / f"{department}.json")["stop_reason"])
    except (OSError, ValueError, KeyError, UnsafePathError):
        return None


def earlier_run(archive: Path, run_id: str = LATEST) -> Earlier:
    runs = sorted(
        path for path in (archive / "runs").glob("*")
        if RUN.fullmatch(path.name) and (path / "summary.json").is_file())
    if run_id != LATEST:
        runs = [path for path in runs if path.name <= run_id]
    if not runs or run_id not in (LATEST, runs[-1].name):
        raise ConfigError("there is no such run to continue")
    *before, run = runs
    try:
        summary = _load(run / "summary.json")
        requested = [str(item) for item in summary["departments_requested"]]
        reasons = {item: _reason(run, item) for item in requested}
        left = [item for item in requested if reasons[item] != FINISHED]
        stuck = [
            item for item in left if reasons[item] in NO_PROGRESS
            and next(filter(None, (_reason(path, item) for path in reversed(before))), None)
            in NO_PROGRESS]
        return Earlier(
            run.name, requested, [item for item in left if item not in stuck], stuck,
            Mode(summary["mode"]), int(summary["workers"]), bool(summary["no_limits"]),
            [Category(item) for item in summary["categories"]])
    except (OSError, ValueError, KeyError, TypeError, UnsafePathError) as exc:
        raise ConfigError(f"run {run.name} has no readable summary") from exc
