"""End-to-end collection over synthetic sites, using the real gateway, spool and archive code."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from typing import Any

from police_archive.config import Mode
from police_archive.models import ManifestEntry
from police_archive.orchestration.runner import run_collection
from police_archive.util import sha256_file
from tests.support.fakes import OfflineCase, Reply, RuleModel, pdf

ALPHA = "https://police.alphaville.example"


class CollectionCase(OfflineCase):
    async def collect(self, mode: Mode = Mode.BACKFILL, workers: int = 3) -> dict[str, Any]:
        self.model = RuleModel()
        return await run_collection(
            self.configuration,
            self.configuration.departments,
            mode,
            self.dependencies(),
            workers,
        )

    def manifest(self, department: str) -> list[ManifestEntry]:
        return [
            ManifestEntry.model_validate_json(line)
            for path in sorted(self.archive.glob(f"US/*/{department}/*/manifest.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def result(self, summary: dict[str, Any], department: str) -> dict[str, Any]:
        path = self.archive / "runs" / summary["run_id"] / "department-results"
        return json.loads((path / f"{department}.json").read_text())


class BackfillTests(CollectionCase):
    async def test_discovers_archives_and_reports_across_layouts(self) -> None:
        summary = await self.collect()

        alpha = self.manifest("alphaville-pd")
        self.assertEqual(
            sorted(entry.original_path.split("/")[3] for entry in alpha),
            ["2021", "2022", "2022", "2023", "2023"],
        )
        counts = summary["departments"]["alphaville-pd"]["counts"]
        self.assertEqual(counts["collected"], 5)
        self.assertEqual(counts["unsupported"], 1)  # The ZIP archive.
        self.assertEqual(counts["pending_domain_approval"], 1)
        self.assertNotIn(f"{ALPHA}/files/arrest-log-2023-01-05.pdf", self.upstream.urls())

        beta = {entry.format.value: entry for entry in self.manifest("betatown-pd")}
        self.assertEqual(set(beta), {"csv", "json", "xlsx"})
        self.assertNotIn("https://www.betatown.example/finance/budget.pdf", self.upstream.urls())

        text = (self.archive / "runs" / summary["run_id"] / "summary.md").read_text()
        self.assertIn("Observed coverage of calls: 2021-01-01 to 2021-12-31; 2022-11-01", text)
        self.assertIn("records.cloudshare.example", text)

    async def test_original_bytes_derivatives_and_provenance(self) -> None:
        await self.collect()
        served = self.upstream.replies[f"{ALPHA}/files/call-log-2023-01-05.pdf"]
        assert isinstance(served, Reply)
        entry = next(e for e in self.manifest("alphaville-pd") if "01-05" in e.source_url)

        self.assertEqual((self.archive / entry.original_path).read_bytes(), served.body)
        self.assertEqual(sha256_file(self.archive / entry.original_path)[0], entry.sha256)
        extracted = self.archive / entry.extracted[0].path
        self.assertIn("SYN calls Jan 5", extracted.read_text())
        self.assertEqual(sha256_file(extracted)[0], entry.extracted[0].sha256)

        self.assertEqual(entry.publishing_agency, "Alphaville Police Department")
        self.assertEqual(entry.source_filename, "call-log-2023-01-05.pdf")
        self.assertNotIn("call-log-2023-01-05", entry.original_path)
        self.assertEqual(entry.discovered_on, f"{ALPHA}/records/call-logs")
        self.assertEqual(entry.source_time_zone, "America/Chicago")
        self.assertEqual(str(entry.coverage and entry.coverage.start), "2023-01-05")
        self.assertTrue(entry.collected_at.endswith("Z"))
        self.assertEqual(entry.scan.status, "clean")

    async def test_dataset_formats_and_unknown_coverage(self) -> None:
        await self.collect()
        entries = self.manifest("betatown-pd")
        xlsx = next(entry for entry in entries if entry.format.value == "xlsx")
        sheet = (self.archive / xlsx.extracted[0].path).read_text()
        self.assertIn("SYN-2,-5", sheet)
        current = next(entry for entry in entries if "cfs-current" in entry.source_url)
        self.assertIsNone(current.coverage)
        self.assertIn("/unknown-coverage/originals/undated_", current.original_path)
        self.assertEqual(current.extraction_status.value, "native_machine_readable")

    async def test_failures_are_classified_distinctly(self) -> None:
        summary = await self.collect()
        result = self.result(summary, "gammaton-pd")
        by_name = {r["source_url"].rsplit("/", 1)[-1]: r for r in result["resources"]}
        self.assertEqual(by_name["call-log-2021-02.pdf"]["status"], "pending_domain_approval")
        self.assertEqual(by_name["call-log-2021-01.pdf"]["status"], "failed")
        self.assertEqual(by_name["call-log-2020-12.pdf"]["status"], "access_denied")
        self.assertEqual(by_name["call-log-2020-11.pdf"]["status"], "unavailable")
        self.assertEqual(by_name["call-log-2020-10.pdf"]["status"], "quarantined")
        self.assertEqual(by_name["call-log-2020-09.pdf"]["code"], "malware_detected")
        self.assertEqual(result["status"], "completed_with_gaps")
        self.assertEqual(result["coverage_status"], "unknown")
        hosts = {pending["host"] for pending in result["pending_domains"]}
        self.assertIn("storage.elsewhere.example", hosts)

    async def test_index_matches_manifests(self) -> None:
        await self.collect()
        connection = sqlite3.connect(self.archive / "archive-index.sqlite")
        self.addCleanup(connection.close)
        rows = Counter(row[0] for row in connection.execute("SELECT department_id FROM versions"))
        self.assertEqual(rows["alphaville-pd"], len(self.manifest("alphaville-pd")))
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM department_runs").fetchone()[0], 3
        )

    async def test_repeated_backfill_is_idempotent(self) -> None:
        await self.collect()
        before = {p: p.read_bytes() for p in self.archive.glob("US/*/*/*/originals/*")}
        summary = await self.collect()
        after = {p: p.read_bytes() for p in self.archive.glob("US/*/*/*/originals/*")}
        self.assertEqual(before, after)
        self.assertEqual(summary["totals"]["collected"], 0)
        self.assertEqual(summary["departments"]["alphaville-pd"]["counts"]["unchanged"], 5)


class IncrementalTests(CollectionCase):
    departments = CollectionCase.departments[:1]

    async def test_uses_validators_and_keeps_every_version(self) -> None:
        await self.collect()
        url = f"{ALPHA}/files/call-log-2023-01-06.pdf"
        original = next(e for e in self.manifest("alphaville-pd") if e.source_url == url)
        self.upstream.replies[url] = pdf("SYN calls Jan 6 REVISED")
        self.upstream.requests.clear()

        summary = await self.collect(Mode.INCREMENTAL)
        versions = [e for e in self.manifest("alphaville-pd") if e.source_url == url]
        self.assertEqual([entry.version for entry in versions], [1, 2])
        self.assertEqual(versions[1].previous_version_id, original.version_id)
        for entry in versions:
            self.assertEqual(sha256_file(self.archive / entry.original_path)[0], entry.sha256)
        self.assertEqual(summary["totals"]["collected"], 1)
        self.assertEqual(summary["totals"]["unchanged"], 4)
        conditional = [
            headers["If-None-Match"]
            for _, seen, headers in self.upstream.requests
            if seen.endswith("01-05.pdf")
        ]
        self.assertEqual(conditional, ['"a5"'])

        # An agency restoring earlier bytes is not a third version.
        self.upstream.replies[url] = pdf("SYN calls Jan 6")
        await self.collect(Mode.INCREMENTAL)
        versions = [e for e in self.manifest("alphaville-pd") if e.source_url == url]
        self.assertEqual(len(versions), 2)

    async def test_finds_new_documents(self) -> None:
        await self.collect()
        page = self.upstream.replies[f"{ALPHA}/records/call-logs"]
        assert isinstance(page, Reply)
        row = b'<a href="/files/call-log-2023-01-07.pdf">Daily Call Log January 7, 2023</a></table>'
        page.body = page.body.replace(b"</table>", row)
        self.upstream.replies[f"{ALPHA}/files/call-log-2023-01-07.pdf"] = pdf("SYN calls Jan 7")
        summary = await self.collect(Mode.INCREMENTAL)
        self.assertEqual(summary["totals"]["collected"], 1)
        self.assertEqual(len(self.manifest("alphaville-pd")), 6)

    async def test_identical_bytes_at_another_url_are_not_stored_twice(self) -> None:
        self.upstream.replies[f"{ALPHA}/files/call-log-2023-01-06.pdf"] = pdf("SYN calls Jan 5")
        summary = await self.collect()
        self.assertEqual(summary["totals"]["collected"], 4)
        self.assertEqual(summary["totals"]["unchanged"], 1)
        sources = json.loads((self.archive / "US/TX/alphaville-pd/sources.json").read_text())
        self.assertIn(f"{ALPHA}/files/call-log-2023-01-06.pdf", sources["documents"])


class RecoveryTests(CollectionCase):
    departments = CollectionCase.departments[:1]
    url = f"{ALPHA}/files/call-log-2023-01-05.pdf"

    async def test_interrupted_download_is_retried_and_never_archived_short(self) -> None:
        good = pdf("SYN calls Jan 5")
        self.upstream.replies[self.url] = [
            Reply(good.body, headers=good.headers, fail_after=100),
            Reply(good.body[:300], headers=good.headers | {"content-length": str(len(good.body))}),
            good,
        ]
        summary = await self.collect()
        self.assertEqual(summary["totals"]["collected"], 5)
        self.assertEqual(self.upstream.urls().count(self.url), 3)
        entry = next(e for e in self.manifest("alphaville-pd") if e.source_url == self.url)
        self.assertEqual((self.archive / entry.original_path).read_bytes(), good.body)

    async def test_exhausted_retries_leave_no_partial_file(self) -> None:
        good = pdf("SYN calls Jan 5")
        self.upstream.replies[self.url] = Reply(good.body, headers=good.headers, fail_after=100)
        summary = await self.collect()
        self.assertEqual(summary["totals"]["failed"], 1)
        self.assertEqual(self.upstream.urls().count(self.url), 3)  # One try and two retries.
        leftovers = [p for p in (self.quarantine / "incoming").rglob("*") if p.is_file()]
        self.assertEqual(leftovers, [])

    async def test_crash_leftovers_are_cleared_and_index_is_rebuilt(self) -> None:
        await self.collect()
        stale = self.quarantine / "incoming" / "old-run" / "alphaville-pd" / "partial.bin"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"partial")
        (self.archive / "archive-index.sqlite").unlink()
        (self.archive / "US/TX/alphaville-pd/sources.json").unlink()
        await self.collect(Mode.INCREMENTAL)
        self.assertFalse(stale.exists())
        self.assertEqual(len(self.manifest("alphaville-pd")), 5)
        connection = sqlite3.connect(self.archive / "archive-index.sqlite")
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 5)
