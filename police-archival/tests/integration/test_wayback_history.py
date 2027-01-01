"""Offline recovery drills. No keys, Internet Archive calls or GitHub access."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from police_archive.wayback import backup
from police_archive.wayback.history import DAILY, DATABASE, RECORD, STREAMS, History, encoded

NOW = datetime(2026, 12, 31, 20, tzinfo=UTC)
LINE = {"url": "https://a.example/f", "at": "2026-12-31T20:00:00Z",
        "status": "try_again", "code": DAILY}


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "data/wayback"
        self.folder.mkdir(parents=True)
        self.record = self.folder / RECORD
        self.record.write_bytes(encoded(LINE | {"tries": 1}) + encoded(LINE | {"tries": 2}))
        self.public = self.root / "wayback-fingerprints.jsonl"
        self.public.write_bytes(encoded({"bytes": self.record.stat().st_size,
                                         "sha256": hashlib.sha256(
                                             self.record.read_bytes()).hexdigest()}))
        self.archive = self.root / "export"
        self.dest = self.root / "restored"
        self.h = History(self.folder)
        self.addCleanup(self.h.db.close)
        self.h.sync()

    def test_partial_write_and_replay(self):
        with self.record.open("ab") as out:
            out.write(encoded(LINE | {"tries": 3}) + b'{"url":')
        self.h.sync()
        self.h.sync()
        self.assertTrue(self.record.read_bytes().endswith(b'{"url":\n'))
        self.assertEqual(self.h.offset, self.record.stat().st_size)
        self.assertEqual(self.h.db.execute("SELECT count(*) FROM events").fetchone(), (3,))
        last = json.loads(self.h.db.execute("SELECT latest FROM urls").fetchone()[0])
        self.assertEqual(last["tries"], 0)
        self.assertEqual(last["retry_at"], "2027-01-01T00:05:00Z")
        backup.export(self.h.db, self.archive)
        backup.restore(self.archive, self.dest, self.public)
        self.assertEqual(self.record.read_bytes(), (self.dest / RECORD).read_bytes())
        self.record.write_bytes(self.record.read_bytes().replace(b"a.example", b"b.example"))
        with self.assertRaisesRegex(ValueError, "diverges"):
            self.h.sync()
        self.record.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.h.sync()

    def test_incremental_restore_of_all_tables(self):
        self.h.run_id = "one"
        self.h.note("runs", NOW, state="started")
        self.h.note("events", NOW, scope="submit", code="http_429",
                    retry_at="2026-12-31T20:05:00Z")
        files = backup.export(self.h.db, self.archive)
        old = {name: (self.archive / name).read_bytes() for name in files}
        self.assertEqual(backup.export(self.h.db, self.archive), [])
        self.h.note("runs", NOW, state="complete")
        with self.record.open("ab") as out:
            for day in (1, 2):
                out.write(encoded({"url": LINE["url"], "at": f"2027-01-0{day}T12:00:00Z",
                                   "status": "saved", "first_copy_before": "none",
                                   "size": 123, "timestamp": str(day)}))
        self.h.sync()
        self.assertEqual(len(backup.export(self.h.db, self.archive)), 3)
        for name, data in old.items():
            self.assertEqual((self.archive / name).read_bytes(), data)
        backup.restore(self.archive, self.dest, self.public)
        self.assertEqual((self.dest / RECORD).read_bytes(), self.record.read_bytes())
        restored = History(self.dest)
        with closing(restored.db):
            restored.sync()
            self.assertEqual(restored.cooldown("submit", NOW)["code"], "http_429")
            for table in (*STREAMS, "urls", "versions", "checkpoint"):
                query = f"SELECT * FROM {table} ORDER BY rowid"
                self.assertEqual(restored.db.execute(query).fetchall(),
                                 self.h.db.execute(query).fetchall())
        with self.assertRaisesRegex(ValueError, "fresh"):
            backup.restore(self.archive, self.dest, self.public)

    def test_tampering_or_older_backup_does_not_install_files(self):
        files = backup.export(self.h.db, self.archive)
        self.public.write_bytes(encoded({"bytes": 10000, "sha256": "old"}))
        with self.assertRaisesRegex(ValueError, "predates"):
            backup.restore(self.archive, self.dest, self.public)
        (self.archive / files[0]).write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.restore(self.archive, self.dest, self.public)
        self.assertFalse((self.dest / RECORD).exists())
        self.assertFalse((self.dest / DATABASE).exists())

    def test_refuse_public_destination(self):
        with mock.patch.object(subprocess, "check_output", return_value="public\n"):
            with self.assertRaisesRegex(ValueError, "private"):
                backup.github("org/repo", self.archive, upload=True)
        self.assertFalse(self.archive.exists())

    def test_snapshot(self):
        with mock.patch.object(sys, "argv", ["backup", "snapshot", str(self.folder)]):
            backup.main()
        with closing(sqlite3.connect(self.folder.parent / "wayback-snapshot.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (2,))

    @unittest.skipUnless(shutil.which("git"), "Git is absent in the submitter image")
    def test_private_backup_and_fresh_clone(self):
        remote = self.root / "local.git"
        subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": f"url.{remote.as_uri()}.insteadOf",
               "GIT_CONFIG_VALUE_0": "https://github.com/org/test.git",
               "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.org",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.org"}
        original = subprocess.check_output

        def local(args, **kwargs):
            if args[0] == "gh":
                return "private"
            return original(args, **kwargs)

        def run(action, folder):
            argv = ["backup", action, str(folder), "--github", "org/test"]
            with mock.patch.object(sys, "argv", argv):
                backup.main()

        with mock.patch.dict(os.environ, env), mock.patch.object(
                subprocess, "check_output", local):
            run("backup", self.folder)
            self.h.note("runs", NOW, state="started")
            run("backup", self.folder)
            run("restore", self.dest / "data/wayback")
        self.assertEqual((self.dest / "data/wayback" / RECORD).read_bytes(),
                         self.record.read_bytes())
