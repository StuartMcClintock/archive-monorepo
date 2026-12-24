"""Versioned, content-agnostic handoff to a future persistence pipeline.

A handoff file is written last, atomically, after re-hashing every listed file. Its existence is
the completion marker. See docs/handoff-format.md.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from police_archive.models import DepartmentResult, JobStatus, ManifestEntry, Strict
from police_archive.util import (
    UnsafePathError,
    atomic_write_json,
    iso,
    resolve_inside,
    sha256_file,
)

HANDOFF_VERSION = "1.0"
PROJECT_TYPE = "police-calls"
ELIGIBLE = frozenset({JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_GAPS})


class HandoffFile(Strict):
    path: str
    size: int
    sha256: str


class Handoff(Strict):
    handoff_version: Literal["1.0"] = "1.0"
    collection_id: str
    project_type: str
    department_id: str
    run_id: str
    started_at: str
    finished_at: str
    created_at: str
    location: str
    status: Literal["completed"] = "completed"
    coverage: Literal["partial", "unknown"]
    files: list[HandoffFile]


class HandoffError(Exception):
    """The collection is not eligible, or its files did not verify."""


def handoff_dir(root: Path, department_id: str) -> Path:
    return root / "handoff" / department_id


def previously_handed_off(root: Path, department_id: str) -> set[str]:
    paths: set[str] = set()
    for path in handoff_dir(root, department_id).glob("*.json"):
        try:
            handoff = Handoff.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, ValidationError) as exc:
            raise HandoffError(f"unreadable existing handoff: {path.name}") from exc
        paths.update(item.path for item in handoff.files)
    return paths


def write_handoff(
    root: Path,
    location: str,
    result: DepartmentResult,
    entries: list[ManifestEntry],
    run_files: list[str],
) -> Path:
    """Publish everything finalized for a department that no earlier handoff listed.

    Including older entries matters: files archived by a run that later failed are valid, but that
    run produced no handoff, and the next run sees them only as unchanged.
    """
    if result.status not in ELIGIBLE:
        raise HandoffError(f"status {result.status.value} is not eligible for handoff")
    done = previously_handed_off(root, result.department_id)
    expected: dict[str, tuple[str, int] | None] = dict.fromkeys(run_files)
    for entry in entries:
        expected[entry.original_path] = (entry.sha256, entry.size)
        for derived in entry.extracted:
            expected[derived.path] = (derived.sha256, derived.size)

    files = []
    for relative, recorded in sorted(expected.items()):
        if relative in done:
            continue
        try:
            actual = sha256_file(resolve_inside(root, relative))
        except UnsafePathError as exc:
            raise HandoffError(str(exc)) from exc
        if recorded is not None and actual != recorded:
            raise HandoffError(f"archived file does not match its manifest: {relative}")
        files.append(HandoffFile(path=relative, size=actual[1], sha256=actual[0]))

    collection_id = f"{result.run_id}--{result.department_id}"
    handoff = Handoff(
        collection_id=collection_id,
        project_type=PROJECT_TYPE,
        department_id=result.department_id,
        run_id=result.run_id,
        started_at=result.started_at,
        finished_at=result.finished_at,
        created_at=iso(),
        location=location,
        coverage="partial" if result.coverage_status == "partial" else "unknown",
        files=files,
    )
    path = handoff_dir(root, result.department_id) / f"{collection_id}.json"
    atomic_write_json(path, handoff.model_dump(mode="json"))
    return path
