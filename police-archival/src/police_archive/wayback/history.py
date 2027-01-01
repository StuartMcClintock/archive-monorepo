"""SQLite scheduling state and operational history beside the fingerprinted submission log.

A submission reaches the append-only file first. Its byte offset and the derived state commit
together, so a crash at any point leaves at most a suffix to replay on the next start.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from police_archive.storage.memory import stable_url
from police_archive.util import iso, open_regular

DATABASE = "wayback.sqlite3"
RECORD = "submissions.jsonl"
DAILY = "too-many-daily-captures"
SESSION = "user-session-limit"
STREAMS = ("submissions", "events", "runs")
SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoint (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), bytes INTEGER, digest TEXT
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY, at TEXT, raw BLOB NOT NULL, chain TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS urls (
    key TEXT PRIMARY KEY, latest TEXT NOT NULL, first_save TEXT, status TEXT, at TEXT,
    size INTEGER, retry_at TEXT
);
CREATE INDEX IF NOT EXISTS daily ON urls(status, at);
CREATE INDEX IF NOT EXISTS deferred ON urls(retry_at);
CREATE TABLE IF NOT EXISTS versions (
    url TEXT, version TEXT, size INTEGER, PRIMARY KEY(url, version)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT, scope TEXT, code TEXT, retry_at TEXT,
    raw BLOB NOT NULL, chain TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS recent ON events(at);
CREATE INDEX IF NOT EXISTS by_code ON events(code, id);
CREATE INDEX IF NOT EXISTS cooldown ON events(scope, retry_at);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, at TEXT, run_id TEXT, raw BLOB NOT NULL, chain TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_run ON runs(run_id);
"""


def tomorrow(now: datetime) -> datetime:
    return (now + timedelta(days=1)).astimezone(UTC).replace(
        hour=0, minute=5, second=0, microsecond=0)


def encoded(row: dict) -> bytes:
    return (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def chain(previous: str, raw: bytes) -> str:
    return hashlib.sha256(bytes.fromhex(previous) + raw).hexdigest()


class History:
    def __init__(self, folder: Path, *, read_only: bool = False) -> None:
        path = folder / DATABASE
        if path.is_symlink():
            raise ValueError("unsafe Wayback database")
        self.digest = hashlib.sha256()
        self.offset = 0
        self.record = folder / RECORD
        self.read_only = read_only
        self.run_id: str | None = None
        if read_only and path.is_file():
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            self.db.execute("PRAGMA trusted_schema=OFF")
            saved = self.db.execute("SELECT bytes FROM checkpoint").fetchone()
            if saved and self.record.is_file() and saved[0] == self.record.stat().st_size:
                self.offset = saved[0]
                return
            self.db.close()
        # A dry run over legacy or newly pulled data must not modify the writer's files.
        self.db = sqlite3.connect("" if read_only else path, timeout=15)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.executescript(SCHEMA)

    def sync(self) -> None:
        """Verify the already indexed prefix, then import older or newly pulled records."""
        if self.read_only and self.offset:
            return
        saved = self.db.execute("SELECT bytes,digest FROM checkpoint").fetchone()
        self.digest = hashlib.sha256()
        self.offset = 0
        if not self.record.exists() and not saved:
            return
        with os.fdopen(open_regular(self.record), "rb") as handle, self.db:
            if saved:
                size, expected = saved
                while self.offset < size:
                    chunk = handle.read(min(1 << 20, size - self.offset))
                    if not chunk:
                        raise ValueError("Wayback record was truncated")
                    self.digest.update(chunk)
                    self.offset += len(chunk)
                if self.digest.hexdigest() != expected:
                    raise ValueError("Wayback record diverges from SQLite history")
            for raw in handle:
                if not raw.endswith(b"\n") and not self.read_only:
                    # Preserve incomplete bytes, but never join them to the next record.
                    with self.record.open("ab") as out:
                        out.write(b"\n")
                        out.flush()
                        os.fsync(out.fileno())
                    self.index(raw + b"\n")
                    break
                self.index(raw)

    def _insert(self, table: str, columns: str, values: tuple, raw: bytes) -> None:
        prior = self.db.execute(f"SELECT chain FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
        digest = chain(prior[0] if prior else "", raw)
        marks = ",".join("?" for _ in values)
        self.db.execute(f"INSERT INTO {table}({columns},raw,chain) VALUES({marks},?,?)",
                        (*values, raw, digest))

    def operation(self, table: str, raw: bytes) -> None:
        row = json.loads(raw)
        if table == "events":
            self._insert("events", "at,scope,code,retry_at",
                         (row["at"], row["scope"], row["code"], row.get("retry_at")), raw)
        elif table == "runs":
            self._insert("runs", "at,run_id", (row["at"], row["run_id"]), raw)
        else:
            raise ValueError("unknown history stream")

    def note(self, table: str, at: datetime, **fields: Any) -> None:
        with self.db:
            self.operation(table, encoded({"at": iso(at), "run_id": self.run_id, **fields}))

    def index(self, raw: bytes, *, restoring: bool = False) -> dict:
        """Caller owns the transaction. Keep even a torn line for byte-exact recovery."""
        self.digest.update(raw)
        self.offset += len(raw)
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?,?)",
                        (self.offset, self.digest.hexdigest()))
        try:
            line = json.loads(raw)
        except ValueError:
            line = None
        if not isinstance(line, dict) or not isinstance(line.get("url"), str):
            self._insert("submissions", "at", ("undated",), raw)
            return {}
        at = line.get("at", "undated")
        self._insert("submissions", "at", (at,), raw)
        key, status = stable_url(line["url"]), line.get("status")
        if line.get("code") == DAILY:
            until = line.get("retry_at") or iso(tomorrow(datetime.fromisoformat(at)))
            if "retry_at" not in line:
                # Older versions charged a daily refusal as a failed attempt.
                previous = self.db.execute("SELECT latest FROM urls WHERE key=?", (key,)).fetchone()
                line["tries"] = json.loads(previous[0]).get("tries", 0) if previous else 0
            line["retry_at"] = until
            if not restoring:
                self.operation("events", encoded({
                    "at": at, "scope": "url", "code": DAILY, "url": key, "retry_at": until,
                    "run_id": line.get("run_id"), "service": line.get("service", "unknown"),
                }))
        latest = json.dumps(line, ensure_ascii=False)
        first = latest if status == "saved" and line.get("first_copy_before") == "none" else None
        self.db.execute("""
            INSERT INTO urls VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET latest=excluded.latest,
            first_save=coalesce(excluded.first_save,urls.first_save), status=excluded.status,
            at=excluded.at,size=excluded.size,retry_at=excluded.retry_at
        """, (key, latest, first, status, at, line.get("size"), line.get("retry_at")))
        if status == "saved":
            version = line.get("sha256") or line.get("timestamp") or ""
            self.db.execute("""
                INSERT INTO versions VALUES(?,?,?) ON CONFLICT(url,version) DO UPDATE SET
                size=coalesce(nullif(versions.size,0),excluded.size)
            """, (line["url"], version, line.get("size")))
        return line

    def last_session_limit(self) -> dict:
        row = self.db.execute(
            "SELECT raw FROM events WHERE code=? ORDER BY id DESC LIMIT 1", (SESSION,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def cooldown(self, scope: str, now: datetime) -> dict:
        row = self.db.execute("""
            SELECT raw FROM events WHERE scope=? AND retry_at>? ORDER BY retry_at DESC LIMIT 1
        """, (scope, iso(now))).fetchone()
        return json.loads(row[0]) if row else {}

    def bytes_of(self, day: str) -> int:
        return self.db.execute("""
            SELECT coalesce(sum(size),0) FROM urls WHERE status='saved' AND at>=? AND at<?
        """, (day, day + "Z")).fetchone()[0]
