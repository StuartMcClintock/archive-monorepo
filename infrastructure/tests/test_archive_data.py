"""Tests of archive_data.py on temporary folders with invented contents."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from .support import INFRASTRUCTURE

import archive_data
from host_core import Refused

FIRST, SECOND = "20261224T063718Z-ac8216d8", "20261225T180000Z-0123abcd"


class Fixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve() / "police"
        self.archive = self.base / "archive"
        self.archive.mkdir(parents=True)
        self.archive.chmod(0o755)
        self.data = archive_data.Data("police", self.base)

    def pull(self, name, *files, status="finished"):
        run = self.archive / "runs" / name
        run.mkdir(parents=True)
        (run / "summary.json").write_text(json.dumps({"status": status, "totals": {"collected": len(files)}}, indent=2))
        place = self.archive / "US/CA/x-pd/2026"
        (place / "originals").mkdir(parents=True, exist_ok=True)
        with open(place / "manifest.jsonl", "a") as manifest:
            for file in files:
                (place / "originals" / file).write_text(name)
                manifest.write(json.dumps({"run_id": name, "original_path": f"US/CA/x-pd/2026/originals/{file}", "version": 1}) + "\n")


class ArchiveDataTests(Fixture):
    def contents(self, folder):
        return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    def test_pulls_are_listed_with_their_time_and_files(self):
        self.pull(FIRST, "a_v001.pdf")
        self.pull(SECOND, "a_v002.pdf", "b_v001.pdf", status="running")
        (self.archive / "runs/not-a-run").mkdir()
        found = archive_data.pulls(self.archive)
        self.assertEqual([(p["id"], f"{p['at']:%Y-%m-%d %H:%M}", p["status"]) for p in found],
                         [(FIRST, "2026-12-24 06:37", "finished"), (SECOND, "2026-12-25 18:00", "not finished")])
        self.assertEqual(found[0]["totals"], {"collected": 1})
        names = [Path(entry["original_path"]).name for entry in archive_data.files_of(self.archive, SECOND)]
        self.assertEqual(names, ["a_v002.pdf", "b_v001.pdf"])
        for wrong in ("20200101T000000Z-00000000", "../..", ""):
            with self.assertRaises(Refused):
                archive_data.files_of(self.archive, wrong)

    def test_set_aside_and_restore_keep_every_byte(self):
        self.pull(FIRST, "a.pdf")
        self.pull(SECOND, "b.pdf")
        before = self.contents(self.archive)
        tag = self.data.set_aside()
        self.assertEqual(tag, "20261225T180000Z")
        self.assertEqual((list(self.archive.iterdir()), self.archive.stat().st_mode & 0o777), ([], 0o755))
        self.assertEqual(self.contents(self.base / "previous" / tag / "archive"), before)
        with self.assertRaisesRegex(Refused, "already empty"):
            self.data.set_aside()
        self.pull(FIRST, "c.pdf")
        with self.assertRaisesRegex(Refused, "holds files"):
            self.data.restore(tag)
        self.assertEqual(self.data.set_aside(), "20261224T063718Z")
        self.data.restore(tag)
        self.assertEqual(self.contents(self.archive), before)
        self.assertEqual(self.data.aside(), ["20261224T063718Z"])

    def test_the_same_pull_can_be_set_aside_twice(self):
        for expected in ("20261224T063718Z", "20261224T063718Z-2"):
            self.pull(FIRST, "a.pdf")
            self.assertEqual(self.data.set_aside(), expected)

    def test_delete_removes_only_what_was_named(self):
        self.pull(FIRST, "a.pdf")
        first = self.data.set_aside()
        self.pull(SECOND, "b.pdf")
        outside = self.base / "outside.txt"
        outside.write_text("keep")
        os.symlink(self.base, self.base / "previous" / first / "archive/link")
        for wrong in ("current", "..", "../archive", "", ".", "20200101T000000Z"):
            with self.assertRaises(Refused):
                self.data.delete(wrong)
        self.data.delete(first)
        self.assertEqual((self.data.aside(), outside.read_text(), len(archive_data.pulls(self.archive))), ([], "keep", 1))
        self.assertEqual(list((self.base / "previous").iterdir()), [])

    def test_links_out_of_the_archive_are_not_followed(self):
        secret = self.base / "secret.json"
        secret.write_text(json.dumps({"status": "finished", "totals": {"secret": 1}}))
        (self.archive / "runs" / FIRST).mkdir(parents=True)
        os.symlink(secret, self.archive / "runs" / FIRST / "summary.json")
        self.assertEqual(archive_data.pulls(self.archive)[0]["totals"], {})

    def test_curriculum_keeps_its_parts_together(self):
        base = self.base.parent / "curriculum"
        for name in archive_data.FOLDERS["curriculum"]:
            (base / name).mkdir(parents=True)
            (base / name / "x").write_text(name)
        (base / "data/registry.sqlite").write_text("registry")
        data = archive_data.Data("curriculum", base)
        tag = data.set_aside()
        self.assertEqual(archive_data.measure(*data.folders)[0], 0)
        self.assertTrue((base / "data/registry.sqlite").exists())
        data.restore(tag)
        self.assertEqual([(base / name / "x").read_text() for name in data.names], list(data.names))


class CommandTests(Fixture):
    """The "archival" command itself, with these folders and without Docker."""

    def setUp(self):
        super().setUp()
        loader = importlib.machinery.SourceFileLoader("archival_command", str(INFRASTRUCTURE / "host/archival"))
        with mock.patch("sys.dont_write_bytecode", True), mock.patch("sys.path", list(__import__("sys").path)):
            self.command = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(self.command)
        self.mounts = []
        for name, value in {"DATA": self.base.parent, "STATE": self.base.parent / "state", "need_volume": lambda: None,
                            "containers": lambda project=None, jobs=False: [{"ID": "x"}], "run": self.inspect}.items():
            setattr(self.command, name, value)

    def inspect(self, *command, **_options):
        self.assertEqual(command, ("docker", "inspect", "x"))
        return mock.Mock(stdout=json.dumps([{"Name": "/job", "Mounts": [{"Source": source} for source in self.mounts]}]))

    def archival(self, *arguments, answer=None):
        output = io.StringIO()
        with mock.patch("sys.argv", ["archival", *arguments]), mock.patch("os.geteuid", lambda: 0), mock.patch("os.umask"), \
                mock.patch("sys.stdin", mock.Mock(isatty=lambda: answer is not None)), mock.patch("builtins.input", lambda _: answer), \
                contextlib.redirect_stdout(output):
            self.command.main()
        return output.getvalue()

    def test_commands(self):
        self.assertIn("no pull yet", self.archival("pulls", "police"))
        self.pull(FIRST, "a.pdf")
        self.assertIn(f"{FIRST}  2026-12-24 06:37 UTC  finished: 1 collected", self.archival("pulls", "police"))
        self.assertIn("originals/a.pdf", self.archival("pulls", "police", FIRST))
        self.mounts = [str(self.archive)]
        for action in (["set-aside"], ["delete", "current"]):
            with self.assertRaisesRegex(Refused, "job is using the archive"):
                self.archival("data", "police", *action, answer="delete police current")
        self.mounts = ["/somewhere/else"]
        self.assertIn("set aside as 20261224T063718Z", self.archival("data", "police", "set-aside"))
        self.assertIn("20261224T063718Z: 3 files", self.archival("data", "police"))
        self.archival("data", "police", "restore", "20261224T063718Z")
        for wrong in (["set-aside", "x"], ["restore"], ["delete"]):
            with self.assertRaises(Refused):
                self.archival("data", "police", *wrong, answer="")
        for answer in (None, "yes"):
            with self.assertRaises(Refused):
                self.archival("data", "police", "delete", "current", answer=answer)
        self.assertEqual(len(archive_data.pulls(self.archive)), 1)
        self.assertIn("deleted", self.archival("data", "police", "delete", "current", answer="delete police current"))
        self.assertIn("current: 0 files", self.archival("data", "police"))
        self.assertEqual(self.data.aside(), [])
