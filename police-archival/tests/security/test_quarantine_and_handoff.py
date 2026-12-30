"""Fail-closed release, quarantine isolation, safe paths and handoff eligibility."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from police_archive.config import Mode
from police_archive.llm.base import ErrorCategory, LlmError
from police_archive.models import DepartmentResult, ManifestEntry
from police_archive.orchestration.runner import run_collection
from police_archive.processing.protocol import ProcessorJob
from police_archive.storage.handoff import HandoffError, previously_handed_off, write_handoff
from police_archive.util import UnsafePathError, resolve_inside, safe_relative, sha256_file
from tests.support.documents import make_encrypted_pdf
from tests.support.fakes import (
    ALPHAVILLE,
    GAMMATON,
    FixtureExtractor,
    FixtureScanner,
    OfflineCase,
    Reply,
    ScriptedModel,
    html,
    in_process_worker,
    pdf,
)

JAN5 = "https://police.alphaville.example/files/call-log-2023-01-05.pdf"


class ReleaseCase(OfflineCase):
    departments = [ALPHAVILLE]

    async def collect(self, mode: Mode = Mode.BACKFILL) -> dict[str, Any]:
        summary = await run_collection(
            self.configuration, self.configuration.departments, mode, self.dependencies()
        )
        return summary["departments"][self.departments[0]["id"]]

    def handoffs(self) -> list[dict[str, Any]]:
        return [json.loads(p.read_text()) for p in sorted(self.archive.glob("handoff/*/*.json"))]

    def archived(self) -> list[Path]:
        return sorted(self.archive.glob("US/*/*/*/originals/*"))

    def rejected(self) -> list[dict[str, Any]]:
        return [json.loads(p.read_text()) for p in self.quarantine.glob("rejected/*/*.json")]


class FailClosedTests(ReleaseCase):
    async def test_scanner_outage_releases_nothing(self) -> None:
        self.scanner = FixtureScanner(error=True)
        result = await self.collect()
        self.assertEqual(self.archived(), [])
        self.assertEqual(result["counts"]["quarantined"], 5)
        self.assertEqual({item["reason"] for item in self.rejected()}, {"scanner_error"})
        # Nothing may reach the parser before a clean verdict.
        self.assertEqual(list((self.staging / "results").iterdir()), [])

    async def test_parser_crash_and_silence_release_nothing(self) -> None:
        def crash(job: ProcessorJob, source: Path, output: Path, recognize: bool) -> None:
            raise subprocess.CalledProcessError(-11, "worker")

        self.extractor = FixtureExtractor(self.quarantine, self.staging, crash)
        await self.collect()
        self.assertEqual(self.archived(), [])
        self.assertIn("worker_crashed", self.rejected()[0]["detail"])

        self.extractor = FixtureExtractor(self.quarantine, self.staging)
        self.extractor.service.process_pending = lambda: 0  # type: ignore[method-assign]
        self.extractor._timeout = 0.02
        await self.collect()
        self.assertEqual(self.archived(), [])
        self.assertIn("processor_error", {item["reason"] for item in self.rejected()})

    async def test_lying_processor_output_is_refused(self) -> None:
        def tamper(job: ProcessorJob, source: Path, output: Path, recognize: bool) -> None:
            in_process_worker(job, source, output)
            (output / "text.txt").unlink()
            (output / "text.txt").symlink_to("/etc/hosts")

        self.extractor = FixtureExtractor(self.quarantine, self.staging, tamper)
        await self.collect()
        self.assertEqual(self.archived(), [])

    async def test_output_changed_after_hashing_is_refused(self) -> None:
        process = self.extractor.service.process_pending

        def process_then_alter() -> int:
            count = process()
            for path in (self.staging / "results").glob("*/text.txt"):
                path.write_text("altered")
            return count

        self.extractor.service.process_pending = process_then_alter  # type: ignore[method-assign]
        result = await self.collect()
        self.assertEqual(self.archived(), [])
        self.assertEqual({item["reason"] for item in self.rejected()}, {"processor_error"})
        self.assertNotEqual(result["stop_reason"], "internal_error")

    async def test_encrypted_documents_are_quarantined(self) -> None:
        self.upstream.replies[JAN5] = Reply(
            make_encrypted_pdf(), headers={"content-type": "application/pdf"}
        )
        result = await self.collect()
        self.assertEqual(result["counts"]["quarantined"], 1)
        self.assertEqual(self.rejected()[0]["detail"], "encrypted_pdf")

    async def test_hostile_filenames_never_become_paths(self) -> None:
        good = pdf("SYN calls Jan 5")
        good.headers["content-disposition"] = 'attachment; filename="../../../../etc/cron.d/x.pdf"'
        self.upstream.replies[JAN5] = good
        await self.collect()
        for path in self.archived():
            self.assertRegex(path.name, r"^[a-z0-9_-]+\.pdf$")
        manifest = self.archive / "US/TX/alphaville-pd/2023/manifest.jsonl"
        names = [json.loads(x)["source_filename"] for x in manifest.read_text().splitlines()]
        self.assertIn("x.pdf", names)

    async def test_storage_limits(self) -> None:
        self.configuration = self.make_configuration(max_department_bytes=1000)
        result = await self.collect()
        self.assertGreater(result["counts"]["failed"], 0)
        size = sum(path.stat().st_size for path in self.archived())
        self.assertLessEqual(size, 1000)

    async def test_a_full_storage_ends_the_work_at_once(self) -> None:
        """No more downloads, and the reason is recorded. What the model chose is not forgotten."""
        links = "".join(f"<a href='/files/{n}.pdf'>Call log 1/{n}/2023</a>" for n in range(1, 10))
        seed = self.configuration.departments[0].seed_urls[0]
        self.upstream.replies[seed] = html(f"<html>{links}</html>")
        for n in range(1, 10):
            self.upstream.replies[f"https://police.alphaville.example/files/{n}.pdf"] = pdf(f"{n}")
        size = len(pdf("1").body)

        def everything(seen: dict[str, Any]) -> list[Any]:
            ids = ", ".join(link["id"] for link in seen["current_page"]["links"])
            return [("download_series", {"links": ids, "classification": "dispatch_log"})] * 2

        async def collect(department: int, total: int, mode: Mode = Mode.BACKFILL) -> Any:
            self.upstream.requests.clear()
            self.configuration = self.make_configuration(max_department_bytes=department)
            self.configuration.settings.storage.max_total_bytes = total
            self.model = ScriptedModel([everything] * 5)
            summary = await run_collection(
                self.configuration, self.configuration.departments, mode, self.dependencies()
            )
            files = [url for url in self.upstream.urls() if "/files/" in url]
            return summary["departments"]["alphaville-pd"], len(files), len(self.model.observations)

        result, files, turns = await collect(1_000 + 3 * size, 10**9)
        self.assertEqual(result["stop_reason"], "department_storage_limit")
        self.assertEqual(result["status"], "completed_with_gaps")
        self.assertTrue(any("max_department_bytes" in gap for gap in result["known_gaps"]))
        kept = len(self.archived())
        self.assertGreater(kept, 0)
        self.assertEqual(files, kept + 1)  # One refusal is enough.
        self.assertTrue(any(f"{9 - kept} file(s) wait" in gap for gap in result["known_gaps"]))
        self.assertIsNotNone(result["handoff"])

        # The next run has a new allowance and goes on with the files that are missing.
        await collect(1_000 + 3 * size, 10**9)
        self.assertGreater(len(self.archived()), kept)

        # The archive as a whole is full from the start: not even a page is opened.
        before = len(self.archived())
        for mode in Mode:
            result, files, turns = await collect(10**9, 1_000, mode)
            self.assertEqual(result["stop_reason"], "archive_storage_limit")
            self.assertEqual((self.upstream.requests, turns), ([], 0))
        self.assertTrue(any("max_total_bytes" in gap for gap in result["known_gaps"]))
        self.assertEqual(len(self.archived()), before)


class HandoffTests(ReleaseCase):
    async def test_contents_verify_and_exclude_everything_else(self) -> None:
        result = await self.collect()
        (handoff,) = self.handoffs()
        self.assertEqual(handoff["handoff_version"], "1.0")
        self.assertEqual(handoff["project_type"], "police-calls")
        self.assertEqual(handoff["coverage"], "partial")
        expected = f"handoff/alphaville-pd/{handoff['collection_id']}.json"
        self.assertEqual(result["handoff"], expected)
        for item in handoff["files"]:
            path = resolve_inside(self.archive, item["path"])
            self.assertEqual(sha256_file(path), (item["sha256"], item["size"]))
        originals = {f"{p.relative_to(self.archive)}" for p in self.archived()}
        self.assertLessEqual(originals, {item["path"] for item in handoff["files"]})

    async def test_later_runs_hand_off_only_what_is_new(self) -> None:
        await self.collect()
        (first,) = self.handoffs()
        self.upstream.replies[JAN5] = pdf("SYN calls Jan 5 REVISED", '"a5-2"')
        await self.collect(Mode.INCREMENTAL)
        (second,) = [item for item in self.handoffs() if item["run_id"] != first["run_id"]]
        originals = [item["path"] for item in second["files"] if "/originals/" in item["path"]]
        self.assertEqual([path.rsplit("_", 1)[-1] for path in originals], ["v002.pdf"])

    async def test_files_from_a_failed_run_reach_the_next_handoff(self) -> None:
        good = self.model
        decide = good.decide

        async def fail_second(observation: str):  # type: ignore[no-untyped-def]
            if good.observations:
                raise LlmError(ErrorCategory.AUTHENTICATION_FAILURE, "http_401")
            return await decide(observation)

        good.decide = fail_second
        result = await self.collect()
        self.assertEqual(result["status"], "failed")
        stranded = {str(path.relative_to(self.archive)) for path in self.archived()}
        self.assertTrue(stranded)
        self.assertEqual(self.handoffs(), [])
        # Refused before trying, not merely because writing the handoff raised an error.
        self.assertIsNone(result["handoff_error"])
        path = next(self.archive.glob("runs/*/department-results/alphaville-pd.json"))
        failed = DepartmentResult.model_validate_json(path.read_text())
        with self.assertRaisesRegex(HandoffError, "not eligible"):
            write_handoff(self.archive, "US/TX/alphaville-pd", failed, [], [])

        good.decide = decide
        good.observations.clear()
        await self.collect()
        (handoff,) = self.handoffs()
        self.assertLessEqual(stranded, {item["path"] for item in handoff["files"]})

    async def test_tampered_or_linked_files_block_the_handoff(self) -> None:
        self.model.choose = lambda seen: []  # Archive nothing in this first run.
        await self.collect()
        del self.model.choose
        await self.collect()
        entries = [
            ManifestEntry.model_validate_json(line)
            for path in self.archive.glob("US/*/*/*/manifest.jsonl")
            for line in path.read_text().splitlines()
        ]
        for path in self.archive.glob("handoff/*/*.json"):
            path.unlink()
        result_path = next(self.archive.glob("runs/*/department-results/alphaville-pd.json"))
        result = DepartmentResult.model_validate_json(result_path.read_text())
        target = self.archive / entries[0].original_path
        original = target.read_bytes()

        target.write_bytes(original + b"tampered")
        with self.assertRaisesRegex(HandoffError, "does not match"):
            write_handoff(self.archive, "US/TX/alphaville-pd", result, entries, [])
        target.unlink()
        target.symlink_to("/etc/hosts")
        with self.assertRaises(HandoffError):
            write_handoff(self.archive, "US/TX/alphaville-pd", result, entries, [])
        self.assertEqual(previously_handed_off(self.archive, "alphaville-pd"), set())


class QuarantineExclusionTests(ReleaseCase):
    departments = [GAMMATON]

    async def test_quarantined_files_appear_in_no_manifest_or_handoff(self) -> None:
        await self.collect()
        hashes = {item["sha256"] for item in self.rejected()}
        self.assertEqual(len(hashes), 2)  # The disguised program and the malware stand-in.
        for path in self.archive.rglob("*"):
            if path.is_file():
                self.assertNotIn(sha256_file(path)[0], hashes)
        listed = {f["sha256"] for handoff in self.handoffs() for f in handoff["files"]}
        self.assertFalse(listed & hashes)
        for path in self.quarantine.glob("rejected/*/*.bin"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o400)


class PathTests(unittest.TestCase):
    def test_relative_paths(self) -> None:
        self.assertEqual(str(safe_relative("US/TX/a/file.pdf")), "US/TX/a/file.pdf")
        for value in ("", "/etc/x", "../x", "a/../../x", "a//b", "./a", "a\\b", "a\x00b", "a/"):
            with self.subTest(value), self.assertRaises(UnsafePathError):
                safe_relative(value)

    def test_special_files_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            os.mkfifo(root / "pipe")
            (root / "link").symlink_to("/etc")
            for name in ("pipe", "link", "missing"):
                with self.subTest(name), self.assertRaises(UnsafePathError):
                    sha256_file(root / name)
            with self.assertRaises(UnsafePathError):
                resolve_inside(root, "link/hosts")
