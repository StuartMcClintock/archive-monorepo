"""Run the two ends of the finder transfer on temporary files, without AWS."""
import contextlib
import io
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from . import support  # adds scripts/ to the import path
import pull_findings


class FinderTransfer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "source"
        self.source.mkdir()
        self.destination = Path(temp.name) / "local"
        self.file = self.source / "20261225T121314Z-abcdef12.json"
        self.target = self.destination / self.file.name
        self.doc = {"schema_version": 1, "model": "synthetic", "run_id": self.file.stem, "not_found": [],
                    "proposals": [{"ori": "TX1234567", "url": "https://example.org/", "evidence_url": "https://example.org/",
                                   "basis": "Café\n" * 10000}]}
        self.file.write_text(json.dumps(self.doc, ensure_ascii=False))

    def export(self):
        args = shlex.split(json.loads(pull_findings.parameters())["command"][0])
        self.assertEqual(args[:5], ["sudo", "-n", "/usr/bin/python3", "-I", "-c"])
        self.assertEqual(args[-3], "/srv/archival/police/finder/results")
        args[-3] = str(self.source)
        return subprocess.run([sys.executable, *args[3:]], capture_output=True, check=True).stdout

    def receive(self, data):
        stream = io.BytesIO(b"Starting session\r\n" + data.replace(b"\n", b"\r\r\n") + b"Exiting session\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pull_findings.receive(stream, self.destination)
        return out.getvalue()

    def test_repeat_transfer_preserves_exact_bytes(self):
        (self.source / "logs").mkdir()
        (self.source / "logs/run.json").write_text("not a result")
        self.assertIn("1 new", self.receive(self.export()))
        self.assertEqual(self.target.read_bytes(), self.file.read_bytes())
        self.assertIn("1 unchanged", self.receive(self.export()))
        self.assertEqual(list(self.destination.iterdir()), [self.target])

    def test_verifications_are_a_separate_transfer(self):
        self.file.write_text(json.dumps({"schema_version": 1, "run_id": self.file.stem,
                                         "source_sha256": "a" * 64, "checks": []}))
        transfer = self.export()
        with self.assertRaises(ValueError):
            self.receive(transfer)
        with contextlib.redirect_stdout(io.StringIO()):
            pull_findings.receive(io.BytesIO(transfer), self.destination, checks=True)
        self.assertEqual(self.file.read_bytes(), self.target.read_bytes())

    def test_existing_file_is_preserved(self):
        self.destination.mkdir()
        self.target.write_text("my copy")
        with self.assertRaisesRegex(ValueError, "local copy"):
            self.receive(self.export())
        self.assertEqual(self.target.read_text(), "my copy")

    def test_no_partial_or_corrupt_files(self):
        data = self.export()
        digest = data.splitlines()[1].split()[1]
        for bad in (data.split(b"END-FINDER")[0], data.replace(digest, b"0" * 64),
                    data.replace(b"FINDER 1", b"FINDER 2"), data.replace(self.file.name.encode(), b"../bad.json")):
            with self.assertRaises(ValueError):
                self.receive(bad)
            self.assertEqual(list(self.destination.iterdir()), [])

    def test_wrong_run_or_type(self):
        for change in ({"run_id": "another"}, {"proposals": [{}]}, {"schema_version": 2}):
            self.file.write_text(json.dumps({**self.doc, **change}))
            with self.assertRaises(ValueError):
                self.receive(self.export())
            self.assertFalse(self.target.exists())

    def test_links_are_refused_on_both_ends(self):
        self.destination.mkdir()
        self.target.symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.receive(self.export())
        self.file.unlink()
        self.file.symlink_to(self.source / "other")
        (self.source / "other").write_text("private")
        with self.assertRaises(subprocess.CalledProcessError):
            self.export()
