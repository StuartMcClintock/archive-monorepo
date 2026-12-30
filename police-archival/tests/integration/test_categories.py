"""Minutes, news and the other categories, from links as city websites really offer them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, get_args

from pydantic import ValidationError

from police_archive import cli
from police_archive.agent import tools
from police_archive.config import Mode, RunSettings
from police_archive.models import Category, Classification
from police_archive.orchestration.periods import redo_periods
from police_archive.orchestration.runner import run_collection
from police_archive.processing.protocol import ProcessorJob
from tests.support.documents import make_docx
from tests.support.fakes import (
    GAMMATON,
    FixtureExtractor,
    OfflineCase,
    Reply,
    ScriptedModel,
    html,
    in_process_worker,
    pdf,
)

SITE = "https://gammaton.example"
SEED = f"{SITE}/pd/dispatch"
MENU = "<html><a href='/home'>Home</a><a href='/files/map.pdf'>Map</a>"


def ids(seen: dict[str, Any], text: str) -> str:
    links = seen["current_page"]["links"]
    return ", ".join(link["id"] for link in links if text in link["text"])


class CategoryTests(OfflineCase):
    departments = [GAMMATON]

    async def play(
        self, *turns: Any, mode: Mode = Mode.BACKFILL, categories: Any = None
    ) -> dict[str, Any]:
        self.model = ScriptedModel(turns)
        self.summary = await run_collection(
            self.configuration, self.configuration.departments, mode, self.dependencies(),
            categories=categories,
        )
        return self.summary["departments"]["gammaton-pd"]

    def results(self, turn: int = -1) -> list[str]:
        return [item["result"] for item in self.model.observations[turn]["results_of_last_turn"]]

    def entries(self) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for path in sorted(self.archive.glob("US/WA/gammaton-pd/*/manifest.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def council(self) -> None:
        """Three meetings: a file without an extension, a Word file, and a missing file."""
        center = "/AgendaCenter/ViewFile/Minutes"
        self.upstream.replies |= {
            SEED: html(f"{MENU}<h2>City Council</h2>"
                       f"<a href='{center}/_01122026-1'>January 12, 2026 Minutes</a>"
                       f"<a href='/feb.docx'>February 9, 2026 Minutes</a>"
                       f"<a href='{center}/_08102026-3'>August 10, 2026 Minutes</a>"
                       f"<a href='{center}/_09142026-4'>September 14, 2026 Minutes</a>"),
            f"{SITE}{center}/_01122026-1": pdf("Minutes January 12, 2026"),
            f"{SITE}/feb.docx": Reply(make_docx(["Minutes", "February 9, 2026", "Due 5/1/2025"])),
            f"{SITE}{center}/_08102026-3": pdf("Minutes August 10, 2026"),
        }

    def test_every_classification_has_a_category_and_can_be_chosen(self) -> None:
        self.assertEqual({item.category for item in Classification}, set(Category))
        self.assertEqual(list(get_args(tools.Kind)), [item.value for item in Classification])

    def test_links_of_a_series(self) -> None:
        self.assertEqual(tools.expand_links("L3-L5, L9,L4"), ["L3", "L4", "L5", "L9"])
        for wrong in ("L5-L3", "L1-L101", "L1-L60, L100-L160"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                tools.expand_links(wrong)
        for wrong in ("", "3-5", "L1 L2", "https://evil.example/", "L1-", "L1,,L2"):
            with self.subTest(wrong), self.assertRaises(tools.InvalidToolCall):
                tools.parse_call(
                    "download_series", {"links": wrong, "classification": "meeting_minutes"}
                )

    async def test_a_series_of_minutes(self) -> None:
        self.council()
        result = await self.play(lambda seen: [
            ("download_series", {"links": ids(seen, "2026"), "classification": "meeting_minutes"})
        ])
        self.assertEqual(self.results(), ["4 queued"])
        self.assertEqual((result["counts"]["collected"], result["counts"]["unavailable"]), (3, 1))
        found = {entry["source_url"].rsplit("/", 1)[-1]: entry for entry in self.entries()}
        self.assertEqual(
            {name: (entry["coverage"]["start"], entry["coverage_certainty"], entry["format"])
             for name, entry in found.items()},
            {"_01122026-1": ("2026-01-12", "confirmed", "pdf"),
             "feb.docx": ("2026-02-09", "confirmed", "docx"),
             "_08102026-3": ("2026-08-10", "confirmed", "pdf")},
        )
        self.assertIn("2026-02-09_meeting-minutes_", found["feb.docx"]["original_path"])

        # Meetings are no call records, and monthly meetings are no gaps. A silence of months is.
        self.assertEqual((result["observed_periods"], result["coverage_status"]), ([], "partial"))
        self.assertEqual(result["coverage_by_category"], {"meetings": {
            "files": 3, "undated": 0, "first": "2026-01-12", "last": "2026-08-10"}})
        gaps = [gap for gap in result["known_gaps"] if "no archived" in gap]
        self.assertEqual(len(gaps), 1)
        self.assertIn("meetings is dated within 2026-02-10 to 2026-08-09", gaps[0])
        text = (self.archive / "runs" / self.summary["run_id"] / "summary.md").read_text()
        self.assertIn("In the archive, meetings: 3 file(s), 2026-01-12 to 2026-08-10", text)

        await self.play()
        seen = self.model.observations[0]
        self.assertEqual(seen["files_by_category"]["meetings"], 3)
        self.assertEqual(seen["wanted_categories"], [category.value for category in Category])

        output = self.archive / "US/WA/gammaton-pd"
        before = [path.read_bytes() for path in sorted(output.glob("*/manifest.jsonl"))]
        list(redo_periods(self.configuration))
        self.assertEqual(
            [path.read_bytes() for path in sorted(output.glob("*/manifest.jsonl"))], before
        )

    async def test_records_that_are_web_pages(self) -> None:
        """Releases are kept at once. A page with a new file, or a list, is opened instead."""
        self.upstream.replies |= {
            SEED: html(f"{MENU}<h2>News</h2><a href='/n/1'>Release: arrest after pursuit</a>"
                       "<a href='/n/2'>Release: road closed by flood</a>"
                       "<a href='/n/3'>Release: report published</a>"
                       "<a href='/roster'>Jail roster release</a>"),
            f"{SITE}/n/1": html(f"<title>Release</title>{MENU}<p>October 5, 2026</p>"),
            f"{SITE}/n/2": html(f"<title>Release</title>{MENU}<p>October 6, 2026</p>"),
            f"{SITE}/n/3": html(f"{MENU}<a href='/files/report.pdf'>The report</a>"),
        }
        call = {"classification": "news_release", "pages_are_records": True}
        result = await self.play(
            lambda seen: [("download_series", call | {"links": ids(seen, "elease")})]
        )
        # The first shows that these links are records. The others wait for the end.
        self.assertEqual(self.results(1), [
            "2 queued, 1 collected:new_document, 1 out_of_scope:excluded_record_type"
        ])
        self.assertEqual(self.results()[-1], "downloads_done:2;were_pages_and_opened:1")
        self.assertEqual(self.model.observations[-1]["current_page"]["links"][0]["text"],
                         "The report")
        self.assertNotIn(f"{SITE}/roster", self.upstream.urls())
        self.assertEqual((result["usage"]["files"], result["usage"]["pages"]), (2, 2))
        self.assertEqual(
            {(entry["format"], entry["coverage"]["start"]) for entry in self.entries()},
            {("html", "2026-10-05"), ("html", "2026-10-06")},
        )
        # Without the claim, nothing changes: a page is opened first.
        self.upstream.replies[SEED] = html("<a href='/n/9'>Release: lost dog</a>")
        self.upstream.replies[f"{SITE}/n/9"] = html("<html><p>October 7, 2026</p>")
        await self.play(lambda seen: [("download_series", {
            "links": ids(seen, "lost dog"), "classification": "news_release"})])
        self.assertEqual(self.results(1), ["1 not_a_file_opened_as_page"])

    async def test_only_the_wanted_categories(self) -> None:
        self.council()

        def both(seen: dict[str, Any]) -> list[Any]:
            links = ids(seen, "January") or "L1"
            return [
                ("download_series", {"links": links, "classification": kind})
                for kind in ("meeting_minutes", "newsletter")
            ]

        await self.play(both, categories=[Category.NEWSLETTERS])
        self.assertEqual(self.results(),
                         ["1 category_not_wanted", "1 queued"])
        self.assertEqual(self.model.observations[0]["wanted_categories"], ["newsletters"])
        self.assertEqual(self.summary["categories"], ["newsletters"])

        # An update rechecks only files of the wanted categories.
        self.upstream.requests.clear()
        await self.play(mode=Mode.INCREMENTAL, categories=[Category.CALLS])
        self.assertEqual(self.upstream.urls(), [SEED])
        await self.play(mode=Mode.INCREMENTAL, categories=[Category.NEWSLETTERS])
        self.assertTrue(any("_01122026-1" in url for url in self.upstream.urls()))

        arguments = cli.build_parser().parse_args(
            ["collect", "--mode", "backfill", "--category", "calls", "--category", "notices"]
        )
        self.assertEqual(arguments.category, [Category.CALLS, Category.NOTICES])
        self.assertEqual(RunSettings().categories, list(Category))
        with self.assertRaises(ValidationError):
            RunSettings(categories=[])

    async def test_a_scan_that_breaks_text_recognition_is_kept(self) -> None:
        asked = []

        def worker(job: ProcessorJob, source: Path, output: Path, recognize: bool) -> None:
            asked.append(recognize)
            if recognize:
                raise subprocess.TimeoutExpired("worker", 240)
            in_process_worker(job, source, output, recognize)

        self.council()
        self.extractor = FixtureExtractor(self.quarantine, self.staging, worker)
        await self.play(lambda seen: [("download_series", {
            "links": ids(seen, "January"), "classification": "meeting_minutes"})])
        self.assertEqual((len(self.entries()), asked), (1, [True, False]))
