"""SQLite search index. Manifests and run files are authoritative; this can be rebuilt."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path

from police_archive.models import DepartmentResult, ManifestEntry

_SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    version_id TEXT NOT NULL,
    department_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    classification TEXT NOT NULL,
    coverage_start TEXT,
    coverage_end TEXT,
    publication_date TEXT,
    source_url TEXT NOT NULL,
    format TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    original_path TEXT NOT NULL,
    extraction_status TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    PRIMARY KEY (department_id, version_id)
);
CREATE INDEX IF NOT EXISTS versions_by_coverage ON versions (department_id, coverage_start);
CREATE TABLE IF NOT EXISTS department_runs (
    run_id TEXT NOT NULL,
    department_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    counts TEXT NOT NULL,
    PRIMARY KEY (run_id, department_id)
);
"""


class ArchiveIndex:
    """One connection shared by all workers behind a lock."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        # Rollback journal, not WAL: WAL's shared memory is unreliable on some bind mounts.
        self._connection.execute("PRAGMA journal_mode=DELETE")
        with self._connection:
            self._connection.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def add_versions(self, entries: Iterable[ManifestEntry]) -> None:
        rows = [
            (
                entry.version_id,
                entry.department_id,
                entry.document_id,
                entry.version,
                entry.classification.value,
                entry.coverage.start.isoformat() if entry.coverage else None,
                entry.coverage.end.isoformat() if entry.coverage else None,
                entry.publication_date.isoformat() if entry.publication_date else None,
                entry.source_url,
                entry.format.value,
                entry.size,
                entry.sha256,
                entry.original_path,
                entry.extraction_status.value,
                entry.collected_at,
                entry.run_id,
            )
            for entry in entries
        ]
        with self._lock, self._connection:
            self._connection.executemany(
                f"INSERT OR REPLACE INTO versions VALUES ({','.join('?' * 16)})", rows
            )

    def add_result(self, result: DepartmentResult) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO department_runs VALUES (?,?,?,?,?,?,?)",
                (
                    result.run_id,
                    result.department_id,
                    result.mode,
                    result.status.value,
                    result.started_at,
                    result.finished_at,
                    json.dumps(result.counts, sort_keys=True),
                ),
            )
