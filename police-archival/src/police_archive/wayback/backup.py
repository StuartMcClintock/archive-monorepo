"""Incremental private exports of the three append-only SQLite streams."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from police_archive.config import ConfigError
from police_archive.util import atomic_write, fsync_dir, open_regular, read_regular
from police_archive.wayback.history import DATABASE, RECORD, STREAMS, History, chain, encoded
from police_archive.wayback.submit import only_one

MANIFEST = "fingerprints.jsonl"
CHUNK = 16 * 1024 * 1024
BRANCH = "wayback-history"


def filename(part: dict) -> str:
    day, stream = part["day"], part["stream"]
    if stream not in STREAMS or not re.fullmatch(r"\d{4}-\d{2}-\d{2}|undated", day):
        raise ValueError("invalid stream or date")
    return f"{stream}/{day}-{part['first']:012d}.jsonl"


def manifest(root: Path) -> list[dict]:
    path = root / MANIFEST
    if not path.exists():
        return []
    parts = []
    ends = dict.fromkeys(STREAMS, 0)
    with os.fdopen(open_regular(path), "rb") as handle:
        for line in handle:
            part = json.loads(line)
            name = filename(part)
            stream = part["stream"]
            if part["first"] != ends[stream] + 1 or part["last"] < part["first"]:
                raise ValueError(f"gap or overlap at {name}")
            if (root / stream).is_symlink() or (root / name).is_symlink():
                raise ValueError(f"unsafe archive path {name}")
            ends[stream] = part["last"]
            parts.append(part)
    return parts


def verified(root: Path, part: dict) -> bytes:
    name = filename(part)
    data = read_regular(root / name, CHUNK)
    if hashlib.sha256(data).hexdigest() != part["sha256"]:
        raise ValueError(f"checksum mismatch in {name}")
    return data


def export(db: sqlite3.Connection, root: Path) -> list[str]:
    """Capture consistent high water marks briefly. Rows below them never change."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    parts = manifest(root)
    begin = len(parts)
    with db:
        db.execute("BEGIN")
        ends = {s: db.execute(f"SELECT coalesce(max(id),0) FROM {s}").fetchone()[0]
                for s in STREAMS}
    for stream in STREAMS:
        if (root / stream).is_symlink():
            raise ValueError("unsafe archive folder")
        last = 0
        for part in parts:
            if part["stream"] == stream:
                last = part["last"]
                row = db.execute(f"SELECT chain FROM {stream} WHERE id=?", (last,)).fetchone()
                if not row or row[0] != part["chain"]:
                    raise ValueError(f"{stream} does not continue the exported history")
                if not (root / filename(part)).is_file():
                    raise ValueError("missing archived data")
        while last < ends[stream]:
            data = bytearray()
            day = ""
            first = last + 1
            with closing(db.execute(
                f"SELECT id,at,raw,chain FROM {stream} WHERE id>? AND id<=? ORDER BY id",
                (last, ends[stream]),
            )) as rows:
                for number, at, raw, digest in rows:
                    if data and (at[:10] != day or len(data) + len(raw) > CHUNK):
                        break
                    if len(raw) > CHUNK or number != last + 1:
                        raise ValueError(f"oversized or missing {stream} row")
                    day, last, end_hash = at[:10], number, digest
                    data.extend(raw)
            if not data:
                raise ValueError(f"missing {stream} rows")
            part = dict(stream=stream, first=first, last=last, day=day, chain=end_hash,
                        sha256=hashlib.sha256(data).hexdigest())
            path = root / filename(part)
            if path.exists():
                verified(root, part)  # An interrupted export may have written this file.
            else:
                atomic_write(path, [bytes(data)], mode=0o600)
            parts.append(part)
    if len(parts) > begin:
        atomic_write(root / MANIFEST, map(encoded, parts), mode=0o600)
    return [filename(part) for part in parts[begin:]]


def check_public(record: Path, public: Path) -> None:
    if not public.exists():
        return
    digest = hashlib.sha256()
    with record.open("rb") as source:
        for text in public.read_text().splitlines():
            line = json.loads(text)
            while source.tell() < line["bytes"]:
                block = source.read(min(1 << 20, line["bytes"] - source.tell()))
                if not block:
                    raise ValueError("backup predates a published submission fingerprint")
                digest.update(block)
            if digest.hexdigest() != line["sha256"]:
                raise ValueError("published submission fingerprint mismatch")


def restore(root: Path, folder: Path, public: Path) -> None:
    """Verify everything in isolation before installing either file. Never replace live data."""
    parts = manifest(root)
    if not parts:
        raise ValueError("no Wayback archive in this directory")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with only_one(folder), tempfile.TemporaryDirectory(dir=folder) as temp:
        names = (RECORD, DATABASE, "progress.json", DATABASE + "-journal",
                 DATABASE + "-wal", DATABASE + "-shm")
        if any(os.path.lexists(folder / name) for name in names):
            raise ValueError("restore needs a fresh Wayback folder")
        stage = Path(temp)
        history = History(stage)
        heads = dict.fromkeys(STREAMS, "")
        with closing(history.db) as db, (stage / RECORD).open("xb") as out, db:
            for part in parts:
                stream = part["stream"]
                data = verified(root, part)
                count = part["last"] - part["first"] + 1
                if not data.endswith(b"\n") or data.count(b"\n") != count:
                    raise ValueError("invalid record boundaries")
                for raw in data.splitlines(keepends=True):
                    heads[stream] = chain(heads[stream], raw)
                    if stream == "submissions":
                        out.write(raw)
                        history.index(raw, restoring=True)
                    else:
                        history.operation(stream, raw)
                if heads[stream] != part["chain"]:
                    raise ValueError(f"broken {stream} history")
            out.flush()
            os.fsync(out.fileno())
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("failed SQLite integrity check")
        check_public(stage / RECORD, public)
        os.link(stage / DATABASE, folder / DATABASE)
        try:
            os.link(stage / RECORD, folder / RECORD)
        except BaseException:
            (folder / DATABASE).unlink()
            raise
        fsync_dir(folder)


@contextmanager
def reader(folder: Path):
    """Export a running writer's committed rows, or import a legacy log while idle."""
    path = folder / DATABASE
    if not path.exists():
        if not (folder / RECORD).is_file():
            raise ValueError("no Wayback history yet")
        with only_one(folder):
            history = History(folder)
            with closing(history.db):
                history.sync()
    if path.is_symlink():
        raise ValueError("unsafe Wayback database")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        # A live writer fsyncs the file just before committing its SQLite transaction.
        for _ in range(4):
            row = db.execute("SELECT bytes FROM checkpoint").fetchone()
            size = (folder / RECORD).stat().st_size if (folder / RECORD).exists() else 0
            if size == (row[0] if row else 0):
                break
            time.sleep(0.1)
        else:
            raise ValueError("unindexed submissions. Run ./infra wayback migrate and retry")
        yield db


def github(repo: str, root: Path, *, upload: bool) -> str:
    """Use a dedicated Git checkout. Never push to the source repository's remote."""
    if not re.fullmatch(r"[\w-]+/[\w-][\w.-]*", repo, re.ASCII):
        raise ValueError("specify a private GitHub repository as OWNER/REPO")
    visibility = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "repos/" + repo, "--jq", ".visibility"],
        text=True).strip()
    if visibility != "private":
        raise ValueError("Wayback backups require a private GitHub repository")
    url = f"https://github.com/{repo}.git"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    if not (root / ".git").is_dir():
        if any(root.iterdir()):
            raise ValueError("expected an empty private backup checkout")
        git("init", "-b", BRANCH)
    if git("branch", "--show-current") != BRANCH or git("status", "--porcelain"):
        raise ValueError(f"inspect unfinished changes in {root} before retrying")
    if git("ls-remote", "--heads", url, BRANCH):
        git("fetch", url, BRANCH)
        git("merge", "--ff-only", "FETCH_HEAD")
    elif not upload:
        raise ValueError("no remote wayback-history branch")
    return url


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["migrate", "export", "backup", "restore", "snapshot"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--github", metavar="OWNER/REPO")
    args = parser.parse_args()
    folder = args.folder
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = folder.parent / "wayback-history"
    with (folder / ".backup").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.github:
            if args.action not in ("backup", "restore"):
                parser.error("--github applies to backup and restore")
            root = folder.parent / "wayback-private" / args.github
            url = github(args.github, root, upload=args.action == "backup")
        elif args.action == "backup":
            parser.error("backup needs --github OWNER/REPO")
        if args.action == "restore":
            restore(root, folder, folder.parents[1] / "wayback-fingerprints.jsonl")
            print("Restored Wayback history. Refresh addresses with ./infra wayback list")
            return
        if args.action == "migrate":
            with only_one(folder):
                history = History(folder)
                with closing(history.db):
                    history.sync()
                    print(history.db.execute("SELECT count(*) FROM urls").fetchone()[0],
                          "addresses indexed")
            return
        with reader(folder) as db:
            if args.action == "snapshot":
                path = folder.parent / "wayback-snapshot.sqlite3"
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    staged = Path(tmp) / DATABASE
                    with closing(sqlite3.connect(staged)) as copy:
                        db.backup(copy)
                    staged.replace(path)
                print(path)
                return
            files = export(db, root)
        print(f"{len(files)} new Wayback history files in {root}")
        if args.action == "backup":
            git = ["git", "-C", str(root)]
            if files:
                subprocess.run([*git, "add", "--", MANIFEST, *files], check=True)
                subprocess.run([*git, "commit", "-m", "Archive Wayback history"], check=True)
            if (root / MANIFEST).exists():
                subprocess.run([*git, "push", url, f"HEAD:refs/heads/{BRANCH}"], check=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, ConfigError, sqlite3.Error, subprocess.CalledProcessError,
            KeyError, TypeError) as error:
        sys.exit(f"Wayback archive failed: {error}")
