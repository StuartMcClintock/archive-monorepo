"""Execution state and archival metadata in SQLite. Each thread gets its own connection."""
import contextlib
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .logs import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS school (
  institution_id TEXT PRIMARY KEY, name TEXT NOT NULL, folder TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batch (
  batch_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run (
  run_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batch, institution_id TEXT NOT NULL,
  status TEXT NOT NULL, reason TEXT, started_at TEXT NOT NULL, finished_at TEXT,
  provider TEXT, backend TEXT, model TEXT, effort TEXT, usage TEXT, summary TEXT, gaps TEXT);
CREATE TABLE IF NOT EXISTS active_run (institution_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS website (
  run_id TEXT NOT NULL REFERENCES run, url TEXT NOT NULL, role TEXT NOT NULL, source TEXT NOT NULL, evidence TEXT NOT NULL,
  PRIMARY KEY (run_id, url, role));
CREATE TABLE IF NOT EXISTS visit (
  visit_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run, url TEXT NOT NULL, final_url TEXT, method TEXT NOT NULL,
  official INTEGER NOT NULL, outcome TEXT NOT NULL, title TEXT, visited_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS document (
  document_id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES school, source_url TEXT NOT NULL, folder TEXT NOT NULL,
  title TEXT NOT NULL, classification TEXT NOT NULL, relevance TEXT NOT NULL, relevance_reason TEXT NOT NULL,
  applies_to TEXT NOT NULL, applicability_reason TEXT NOT NULL, academic_year TEXT, publication_date TEXT,
  rendered INTEGER NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, UNIQUE (institution_id, source_url));
CREATE TABLE IF NOT EXISTS document_url (
  document_id TEXT NOT NULL REFERENCES document, url TEXT NOT NULL, found_on TEXT, PRIMARY KEY (document_id, url));
CREATE TABLE IF NOT EXISTS version (
  version_id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES document, run_id TEXT NOT NULL REFERENCES run,
  sha256 TEXT NOT NULL, text_sha256 TEXT, folder TEXT NOT NULL, original TEXT NOT NULL, file_type TEXT NOT NULL,
  bytes INTEGER NOT NULL, retrieved_at TEXT NOT NULL, extraction_status TEXT NOT NULL, UNIQUE (document_id, sha256));
CREATE TABLE IF NOT EXISTS run_document (
  run_id TEXT NOT NULL REFERENCES run, document_id TEXT NOT NULL REFERENCES document, version_id TEXT NOT NULL REFERENCES version,
  url TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY (run_id, document_id));
CREATE TABLE IF NOT EXISTS failure (
  failure_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run, stage TEXT NOT NULL, url TEXT, code TEXT NOT NULL,
  detail TEXT, failed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_call (
  call_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run, tool TEXT NOT NULL, arguments TEXT NOT NULL,
  outcome TEXT NOT NULL, seconds REAL NOT NULL, called_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS run_institution ON run (institution_id, started_at);
CREATE INDEX IF NOT EXISTS version_hash ON version (sha256);
CREATE INDEX IF NOT EXISTS visit_run ON visit (run_id);
CREATE INDEX IF NOT EXISTS failure_run ON failure (run_id);
CREATE INDEX IF NOT EXISTS tool_call_run ON tool_call (run_id);
"""


class AlreadyRunning(Exception):
    pass


def new_id(prefix):
    return f"{prefix}-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}"


class State:
    def __init__(self, folder):
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.path = str(Path(folder) / "archive.sqlite")
        self.local = threading.local()
        self.db.executescript(SCHEMA)

    @property
    def db(self):
        if not hasattr(self.local, "db"):
            db = sqlite3.connect(self.path, timeout=60, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA foreign_keys = ON")
            self.local.db = db
        return self.local.db

    def close(self):
        """Close this thread's connection."""
        if hasattr(self.local, "db"):
            self.local.db.close()
            del self.local.db

    @contextlib.contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def rows(self, query, *values):
        return [dict(row) for row in self.db.execute(query, values)]

    def row(self, query, *values):
        found = self.db.execute(query, values).fetchone()
        return dict(found) if found else None

    def add(self, table, replace=False, **values):
        """Table and column names always come from this package, never from outside data."""
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        self.db.execute(f"{verb} INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    def change(self, table, key, identifier, **values):
        self.db.execute(f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in values)} WHERE {key} = ?", [*values.values(), identifier])

    # -------------------------------------------------------------- runs
    def start_run(self, batch_id, institution_id, llm, seconds):
        """Register a run. Only one run per school may be active; an expired claim is left over from a crash."""
        run_id = new_id("run")
        with self.transaction() as db:
            db.execute("DELETE FROM active_run WHERE institution_id = ? AND expires_at < ?", (institution_id, time.time()))
            if db.execute("SELECT 1 FROM active_run WHERE institution_id = ?", (institution_id,)).fetchone():
                raise AlreadyRunning(f"{institution_id} is already being collected")
            self.add("active_run", institution_id=institution_id, run_id=run_id, expires_at=time.time() + seconds)
            db.execute("UPDATE run SET status = 'failed', reason = 'interrupted', finished_at = ? WHERE institution_id = ? AND status = 'running'",
                       (now(), institution_id))
            self.add("run", run_id=run_id, batch_id=batch_id, institution_id=institution_id, status="running", started_at=now(),
                     provider=llm.provider, backend=llm.backend, model=llm.model, effort=llm.effort)
        return run_id

    def finish_run(self, run_id, **values):
        with self.transaction() as db:
            self.change("run", "run_id", run_id, finished_at=now(), **values)
            db.execute("DELETE FROM active_run WHERE run_id = ?", (run_id,))

    def fail(self, run_id, stage, code, url=None, detail=None):
        self.add("failure", run_id=run_id, stage=stage, url=url, code=code, detail=(detail or "")[:500], failed_at=now())
