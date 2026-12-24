"""Releases, builds and starts by the "archival" command, in temporary folders. Docker and every other program is replaced by a record."""
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import os
import tarfile
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from .support import INFRASTRUCTURE

from host_core import Refused

FIRST, SECOND = "1" * 40, "2" * 40
CLI = "ARCHIVE_LLM_PROVIDER=openai\nARCHIVE_LLM_BACKEND=cli\n"
LIVE = "POLICE_ARCHIVE_LIVE=I-AM-AUTHORIZED-TO-COLLECT\n"


class HostCommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        loader = importlib.machinery.SourceFileLoader("archival_command", str(INFRASTRUCTURE / "host/archival"))
        with mock.patch("sys.dont_write_bytecode", True), mock.patch("sys.path", list(__import__("sys").path)):
            self.host = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(self.host)
        for name in ("CONFIG", "DATA", "RELEASES", "CURRENT", "STATE", "INCOMING", "LOGS"):
            path = self.root / name.lower()
            path.mkdir()
            setattr(self.host, name, path)
        for path in (self.host.CONFIG / "police", self.host.DATA / "police/config"):
            path.mkdir(parents=True)
        self.settings(CLI + LIVE)
        self.composed = []
        services = {name: {"image": "x"} for name in ("browser", "gateway", "collector", "processor", "test", "clamd")}
        services["llm-openai-cli"] = {"build": {"args": {"CLI_NAME": "codex"}}}
        for name, value in {
            "need_volume": lambda: None, "enough_space": lambda: None, "fetch_images": lambda images: None, "containers": lambda *a, **k: [],
            "check_policy": lambda project, release: {"services": services}, "run": lambda *a, **k: mock.Mock(stdout="PINS=1\n", returncode=0),
            "compose": lambda project, *arguments, **options: self.composed.append(arguments),
        }.items():
            setattr(self.host, name, value)

    def settings(self, text):
        (self.host.CONFIG / "police/compose.env").write_text(text)

    def call(self, function, **arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            function(Namespace(**arguments))
        return output.getvalue()

    def install(self, commit):
        source = self.root / "source"
        for name in ("police-archival/config/departments.example.yaml", "police-archival/config/deployment-attestation.example.yaml", "images/pins.py"):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(commit)
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as tar:
            for name in ("police-archival", "images"):
                tar.add(source / name, name)
        checksum = hashlib.sha256(packed.getvalue()).hexdigest()
        incoming = self.host.INCOMING / checksum
        incoming.mkdir()
        (incoming / "1.part").write_bytes(__import__("base64").b64encode(packed.getvalue()))
        unpack = tarfile.TarFile.extractall   # macOS brings a Python that does not know "filter" yet. The instance has 3.12.
        with mock.patch.object(tarfile.TarFile, "extractall", lambda tar, path, members, filter: unpack(tar, path, members)):
            self.call(self.host.install_release, project="police", commit=commit, sha256=checksum, parts=1)
        return self.host.CURRENT / "police/police-archival/vendor/codex"

    def build(self, *services):
        return self.call(self.host.build, project="police", service=list(services))

    def up(self, *profiles):
        self.composed.clear()
        self.call(self.host.up, project="police", profile=list(profiles) or None, alongside=False)
        return [argument for argument in self.composed[-1] if argument.startswith("--profile")]

    def test_periods_need_a_built_release_and_no_running_job(self):
        self.install(FIRST)
        with self.assertRaisesRegex(Refused, "not built"):
            self.call(self.host.redo_periods, project="police", dry_run=True)
        self.build()
        self.host.compose = lambda project, *arguments, **options: self.composed.append(arguments) or mock.Mock(stdout="1 likely\x1b[31m\n")
        self.assertNotIn("\x1b", self.call(self.host.redo_periods, project="police", dry_run=True))
        self.assertEqual(self.composed[-1][-3:], ("collector", "periods", "--dry-run"))
        self.assertIn("--no-deps", self.composed[-1])
        self.host.containers = lambda *a, **k: [{"Names": "job"}]
        with self.assertRaisesRegex(Refused, "a collection is running"):
            self.call(self.host.redo_periods, project="police", dry_run=False)

    def test_the_codex_program_moves_on_to_the_next_release(self):
        codex = self.install(FIRST)
        self.assertIn("vendor/codex is missing", self.build())
        with self.assertRaisesRegex(Refused, "llm-openai-cli is not built"):
            self.up()
        codex.parent.mkdir()
        codex.write_text("program")
        self.assertIn("llm-openai-cli", self.build())
        self.assertEqual(self.up(), ["--profile=openai-cli"])
        for commit in (SECOND, SECOND, FIRST):
            self.assertEqual(self.install(commit).read_text(), "program")
            with self.assertRaisesRegex(Refused, "is not built"):   # each release needs its own build
                self.up()
            self.build()
            self.assertEqual(self.up(), ["--profile=openai-cli"])

    def test_without_a_configured_model(self):
        self.settings(LIVE)
        self.install(FIRST)
        self.assertNotIn("llm-", self.build())
        self.assertEqual(self.up(), [])
        with self.assertRaisesRegex(Refused, "llm-openai-cli is not built"):
            self.up("openai-cli")
        self.build("llm-openai-cli")
        self.assertEqual(self.up("openai-cli"), ["--profile=openai-cli"])

    def test_the_live_phrase_is_still_needed(self):
        self.settings("")
        self.install(FIRST)
        self.build()
        with self.assertRaisesRegex(Refused, "live phrase"):
            self.up()


if __name__ == "__main__":
    unittest.main()
