"""The path and the document reach the archive records, and old records can be redone offline."""

from __future__ import annotations

import contextlib
import io
import json
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.config import Mode
from police_archive.models import ManifestEntry
from police_archive.orchestration.runner import run_collection
from police_archive.util import sha256_file
from tests.support.fakes import GAMMATON, OfflineCase, Reply, ScriptedModel, html, link_id, pdf

SITE = "https://gammaton.example"
NEW_FIELDS = (
    "coverage_certainty", "coverage_guess", "coverage_clues", "link_context", "found_through",
)
CSV = {"content-type": "text/csv"}


class PeriodRecordTests(OfflineCase):
    departments = [GAMMATON]

    async def collect(self) -> None:
        """2026 > Quarter 1 > two weekly files and a scan-like file without a name."""
        calls = "\n".join(f"01/{d:02}/2026 10:{n:02},STOP" for d in range(5, 12) for n in range(9))
        self.upstream.replies |= {
            f"{SITE}/pd/dispatch": html("<h2>2026</h2><a href='/q1'>Call logs, Quarter 1</a>"),
            f"{SITE}/q1": html("<title>Quarter 1</title><a href='/a.csv'>Jan. 5 - 11</a>"
                               "<a href='/b.pdf'>Jan. 12 - 18</a><a href='/c.pdf'>Call log</a>"),
            f"{SITE}/a.csv": Reply(f"when,what\n{calls}\n".encode(), headers=CSV),
            f"{SITE}/b.pdf": pdf("calls"),
            f"{SITE}/c.pdf": pdf("more calls"),
        }

        def save(seen: dict[str, Any]) -> list[Any]:
            return [("download_document", {
                "link_id": link_id(seen, text), "classification": "calls_for_service_log",
                "coverage_start": "2026-01-05", "coverage_end": "2026-01-11",
                "coverage_basis": "Quarter 1 below 2026",
            }) for text in ("Jan. 5", "Jan. 12", "Call log")]

        self.configuration = self.make_configuration()
        self.model = ScriptedModel([
            lambda seen: [("fetch_page", {"link_id": link_id(seen, "Quarter 1")}),
                          ("register_source", {"link_id": link_id(seen, "Quarter 1")})],
            save,
        ])
        await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL, self.dependencies()
        )

    def entries(self) -> dict[str, ManifestEntry]:
        found = [
            ManifestEntry.model_validate_json(line)
            for path in self.archive.glob("US/WA/gammaton-pd/*/manifest.jsonl")
            for line in path.read_text().splitlines()
        ]
        return {entry.source_url.rsplit("/", 1)[-1]: entry for entry in found}

    def periods(self, *arguments: str) -> str:
        output = io.StringIO()
        with (
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(cli.main(["periods", *arguments]), 0)
        return output.getvalue()

    async def test_path_and_text_are_recorded(self) -> None:
        await self.collect()
        found = self.entries()
        first, second, third = found["a.csv"], found["b.pdf"], found["c.pdf"]
        self.assertEqual(first.coverage_certainty, "confirmed")
        self.assertEqual(str(first.coverage and first.coverage.end), "2026-01-11")
        self.assertIn("/2026/originals/2026-01-05_to_2026-01-11_", first.original_path)
        self.assertEqual(first.found_through[:3], ["Call logs, Quarter 1", "2026", "Quarter 1"])
        self.assertIn(
            "agent: 2026-01-05 to 2026-01-11, from Quarter 1 below 2026", first.coverage_clues
        )
        # The agent claimed the wrong week. The link's own words win.
        self.assertEqual(second.coverage_certainty, "likely")
        self.assertEqual(str(second.coverage and second.coverage.start), "2026-01-12")
        # Only the folder has a date, so the quarter is a guess and is not counted as covered.
        self.assertEqual((third.coverage_certainty, third.coverage), ("uncertain", None))
        self.assertEqual(str(third.coverage_guess and third.coverage_guess.end), "2026-03-31")
        coverage = json.loads((self.archive / "US/WA/gammaton-pd/coverage.json").read_text())
        self.assertEqual(
            coverage["observed_periods"], [{"start": "2026-01-05", "end": "2026-01-18"}]
        )

    async def test_redoing_new_records_changes_nothing(self) -> None:
        await self.collect()
        before = self.entries()
        self.periods()
        self.assertEqual(self.entries(), before)

    async def test_old_records_are_redone_in_place(self) -> None:
        await self.collect()
        for path in self.archive.glob("US/WA/gammaton-pd/*/manifest.jsonl"):
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            old = [{k: v for k, v in line.items() if k not in NEW_FIELDS} | {"coverage": None}
                   for line in lines]
            path.write_text("".join(json.dumps(line) + "\n" for line in old))

        def files() -> dict[Any, Any]:
            return {p: sha256_file(p) for p in self.archive.glob("US/*/*/*/*/*") if p.is_file()}

        def manifests() -> list[bytes]:
            return [p.read_bytes() for p in sorted(self.archive.glob("US/*/*/*/manifest.jsonl"))]

        kept, before = files(), manifests()
        self.assertIn("nothing was changed", self.periods("--dry-run"))
        self.assertEqual(manifests(), before)

        self.assertIn("0 confirmed, 1 likely, 2 uncertain, 0 unknown", self.periods())
        found = self.entries()
        self.assertEqual(files(), kept)
        # Only the calls have the year. For the other two, the latest one is a guess.
        calls, other = found["a.csv"].coverage, found["b.pdf"].coverage
        self.assertEqual((str(calls and calls.start), other), ("2026-01-05", None))
        self.assertEqual(found["a.csv"].found_through, ["Call logs, Quarter 1"])
        after = manifests()
        self.periods()
        self.assertEqual(manifests(), after)
