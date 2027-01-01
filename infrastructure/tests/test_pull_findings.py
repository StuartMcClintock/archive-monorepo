"""Run the two ends of the finder transfer on temporary files, without AWS."""
import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
            pull_findings.receive(io.BytesIO(transfer), self.destination, "checks")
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

    def test_maps_and_newer_maps(self):
        self.file.unlink()
        file, target = self.source / "huron-pd-oh0220100.json", self.destination / "huron-pd-oh0220100.json"
        doc = {"schema_version": 1, "department_id": "huron-pd-oh0220100", "status": "mapped", "model": "m",
               "scouted_at": "2026-12-28T01:00:00Z", "documents": [{}], "outside_hosts": []}

        def pull(**changes):
            file.write_text(json.dumps({**doc, **changes}))
            args = shlex.split(json.loads(pull_findings.parameters("maps"))["command"][0])
            self.assertEqual(args[-3], "/srv/archival/police/archive/maps")
            args[-3] = str(self.source)
            data = subprocess.run([sys.executable, *args[3:]], capture_output=True, check=True).stdout
            with contextlib.redirect_stdout(io.StringIO()) as out:
                pull_findings.receive(io.BytesIO(data), self.destination, "maps")
            return out.getvalue()

        self.assertIn("1 new, 0 unchanged", pull())
        self.assertIn("1 series of records", pull())
        self.assertIn("0 new, 1 replaced by a newer map, 0 unchanged", pull(scouted_at="2026-12-29T01:00:00Z"))
        self.assertEqual(target.read_bytes(), file.read_bytes())
        for wrong in ({"status": "older"}, {"department_id": "another"}, {"documents": None}):
            with self.assertRaises(ValueError):
                pull(**wrong)
        self.assertIn("2026-12-29", target.read_text())

    def test_the_record_of_submissions_only_grows(self):
        self.file.unlink()
        file, target = self.source / "submissions.jsonl", self.destination / "submissions.jsonl"
        lines = [json.dumps({"url": f"https://example.org/{n}", "status": status, "first_copy_before": before}) + "\n"
                 for n, status, before in ((1, "sent", "none"), (1, "saved", "none"), (2, "saved", "20200101000000"), (3, "already_there", "20200101000000"), (1, "saved", "20261230000000"))]

        (self.source / "progress.json").write_text("{}")   # for the dashboard only

        def pull(text):
            file.write_text(text)
            args = shlex.split(json.loads(pull_findings.parameters("submissions"))["command"][0])
            self.assertEqual(args[-3], "/srv/archival/police/wayback")
            args[-3] = str(self.source)
            data = subprocess.run([sys.executable, *args[3:]], capture_output=True, check=True).stdout
            with contextlib.redirect_stdout(io.StringIO()) as out:
                pull_findings.receive(io.BytesIO(data), self.destination, "submissions")
            return out.getvalue()

        self.assertIn("1 addresses, 1 of them not", pull("".join(lines[:2])))
        self.assertIn("1 replaced by a newer record", pull("".join(lines[:2]) + '{"cut o\n' + "".join(lines[2:])))
        self.assertIn("3 addresses, 1 of them not", pull(file.read_text()))
        before = target.read_bytes()
        self.assertIn("goes further than the one on the instance", pull(lines[0]))   # This Mac has submitted since.
        self.assertEqual(target.read_bytes(), before)
        for wrong in ("".join(lines[1:]), lines[0].replace("sent", "lost"), ""):
            with self.assertRaisesRegex(ValueError, "local copy differs"):
                pull(wrong)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(self.destination.iterdir()), [target])

    def test_the_list_for_this_mac(self):
        docker, folder = self.source / "bin/docker", self.source / "US/TX/x-pd"
        for path in (docker, folder / "2026/manifest.jsonl"):
            path.parent.mkdir(parents=True)
        (folder / "left-out.json").write_text(json.dumps({"files": {"1": {"url": "https://x.example/a", "classification": "news_release", "label": "secret"}, "2": 5}}))
        (folder / "2026/manifest.jsonl").write_text(json.dumps({"source_url": "https://x.example/b", "version": 1, "classification": "complaint_record", "sha256": "a", "size": 5, "link_label": "secret"}) + "\n[1]\nbroken")

        def pull(running=""):
            docker.write_text(f"#!/bin/sh\necho '{running}'\n")
            docker.chmod(0o755)
            args = shlex.split(json.loads(pull_findings.parameters("addresses"))["command"][0])
            self.assertEqual(args.pop(), "/srv/archival/police/reviews")
            self.assertEqual(args[-1], "/srv/archival/police/archive")
            args[-1:] = [str(self.source), str(self.source / "reviews")]
            data = subprocess.run([sys.executable, *args[3:]], capture_output=True, check=True, env={"PATH": f"{docker.parent}:{os.environ['PATH']}"}).stdout
            with contextlib.redirect_stdout(io.StringIO()) as out:
                pull_findings.receive(io.BytesIO(data), self.destination, "addresses")
            return out.getvalue()

        with mock.patch.multiple(pull_findings, LIMIT=100):   # The list may be larger than every other file.
            few = (folder / "left-out.json").read_text()
            (folder / "left-out.json").write_text(json.dumps({"files": {str(n): {"url": f"https://x.example/{n}", "classification": "news_release"} for n in range(50)}}))
            self.assertIn("51 addresses", pull())
            with mock.patch.multiple(pull_findings, LIST_LIMIT=2000), self.assertRaisesRegex(ValueError, "checksum or size"):
                pull()
            (folder / "left-out.json").write_text(few)
        self.assertIn("2 addresses of 1 departments", pull("archival-job-police-1"))
        text = (self.destination / "addresses.json").read_text()
        self.assertEqual(json.loads(text)["departments"], {"x-pd": {
            "noted": [{"url": "https://x.example/a", "classification": "news_release"}],
            "saved": [{"source_url": "https://x.example/b", "version": 1, "classification": "complaint_record", "sha256": "a", "size": 5}]}})
        (self.source / "reviews").mkdir()
        (self.source / "reviews/verdicts.jsonl").write_text("".join(json.dumps(line) + "\n" for line in (
            {"sha256": "a", "verdict": "safe", "rules": 1, "reasons": []}, {"sha256": "a", "verdict": "private", "rules": 1, "reasons": ["private_name"]}, {"sha256": "b"})) + "{cut")
        (folder / "left-out.json").unlink()
        self.assertIn("1 replaced by a newer list", pull())
        (entry,) = json.loads((self.destination / "addresses.json").read_text())["departments"]["x-pd"]["saved"]
        self.assertEqual(entry["review"], {"verdict": "private", "rules": 1})
        with self.assertRaisesRegex(ValueError, "only one place may submit"):
            pull("archival-wayback-police-20261230t202316")

    def test_a_fingerprint_of_the_record(self):
        folder = self.destination / "police-archival/data/wayback"
        folder.mkdir(parents=True)
        record, path = folder / "submissions.jsonl", self.destination / "police-archival" / pull_findings.FINGERPRINTS
        lines = [json.dumps({"url": f"https://example.org/{n}", "status": "saved", "first_copy_before": before}) + "\n" for n, before in enumerate(("none", "20200101000000", "none"))]
        record.write_text(lines[0])
        self.assertTrue(pull_findings.add_fingerprint(record, path))
        self.assertFalse(pull_findings.add_fingerprint(record, path))   # nothing new
        record.write_text("".join(lines))
        self.assertTrue(pull_findings.add_fingerprint(record, path))
        first, second = map(json.loads, path.read_text().splitlines())
        self.assertEqual([(line["addresses"], line["new_to_wayback"]) for line in (first, second)], [(1, 1), (3, 2)])
        for line in (first, second):   # as docs/wayback.md says how to check it
            self.assertEqual(hashlib.sha256(record.read_bytes()[:line["bytes"]]).hexdigest(), line["sha256"])
        self.assertNotIn("example.org", path.read_text())   # it does not say which addresses
        before = path.read_text()
        for wrong in ("".join(lines).replace("example", "exempla"), lines[0]):
            record.write_text(wrong)
            with self.assertRaisesRegex(ValueError, "does not continue"):
                pull_findings.add_fingerprint(record, path)
        self.assertEqual(path.read_text(), before)

        # The whole command, as pull-findings.sh runs it.
        def run():
            data = "".join(lines).encode()
            transfer = b"FINDER 1\nsubmissions.jsonl %s %s\nEND-FINDER\n" % (hashlib.sha256(data).hexdigest().encode(), base64.b64encode(gzip.compress(data)))
            return subprocess.run([sys.executable, "-I", pull_findings.__file__, "verify", str(folder), "--submissions"], input=transfer, capture_output=True, check=True).stdout.decode()
        path.unlink()
        record.unlink()
        text = run()
        self.assertIn(f"git add police-archival/{pull_findings.FINGERPRINTS}", text)
        self.assertIn("git switch -c wayback-fingerprint-", text)
        self.assertIn("noted already", run())
        again = subprocess.run([sys.executable, "-I", pull_findings.__file__, "fingerprint", str(folder)], capture_output=True, check=True).stdout.decode()
        self.assertIn("noted already", again)   # as ./infra wayback run ends
        self.assertEqual(len(path.read_text().splitlines()), 1)
