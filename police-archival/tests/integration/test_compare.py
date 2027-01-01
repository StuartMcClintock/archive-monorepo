"""The same departments with several model settings."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.agent.state import HAS_MINUTES, LEFT_OUT
from police_archive.config import ConfigError, Mode
from police_archive.llm.base import Decision, ErrorCategory, LlmError
from police_archive.llm.contract import LlmConfig
from police_archive.models import Classification
from police_archive.orchestration.compare import (
    Trial,
    _found,
    differences,
    parse_settings,
    render,
)
from police_archive.orchestration.runner import run_collection
from police_archive.security.preflight import SecurityConfigurationError
from police_archive.storage.queue import ADDRESS_ONLY, AddressList, DownloadQueue, QueuedFile
from tests.support.fakes import OfflineCase, RuleModel

BASE = LlmConfig(provider="anthropic", backend="cli", model="claude-sonnet-5-6", max_concurrency=8)
CALLS = "combined_incident_call_log"
MEDIUM, HIGH = "claude-sonnet-5-6:medium", "claude-sonnet-5-6:high"


def trial(name: str, **departments: dict[str, str] | None) -> Trial:
    """What a setting chose: a kind per address. None is a department that failed."""
    return Trial(
        name, Path(name),
        {"departments": {item: {"status": "completed" if found is not None else "failed",
                                "stop_reason": "finished", "usage": {"pages": 2}}
                         for item, found in departments.items()},
         "llm": {"request_seconds": 1.2, "halted_by": None,
                 "cost": {"api_equivalent_estimate_usd": None}}},
        {item: {url: {"url": url, "kind": kind, "label": "L"}
                for url, kind in (found or {}).items()}
         for item, found in departments.items()})


class ReportTests(OfflineCase):
    def test_settings(self) -> None:
        one, two = parse_settings([MEDIUM, "claude-opus-5-6:high"], BASE)
        self.assertEqual((one.model, one.effort, one.max_concurrency),
                         ("claude-sonnet-5-6", "medium", 8))
        self.assertEqual((two.model, two.effort), ("claude-opus-5-6", "high"))
        for wrong in ([MEDIUM], [MEDIUM, "claude-sonnet-5-6"], [MEDIUM, "claude-sonnet-5-6:great"],
                      [MEDIUM, "gpt-9:high"], [MEDIUM, ":high"]):
            with self.assertRaises(ConfigError):
                parse_settings(wrong, BASE)

    def test_numbers(self) -> None:
        trials = [
            trial("one", a={"u1": CALLS, "u2": "meeting_minutes"}, b={"v": "newsletter"}, c={}),
            trial("two", a={"u1": "incident_log", "u3": CALLS, "u4": CALLS}, b=None, c={})]
        text = render(trials, ["a", "b", "c"], ["a", "c"])
        for line in (
            "2 of 3 departments ended with every setting",
            "they failed with at least one: b",
            "| Records chosen | 2 | 3 |",
            "| Average share of what any setting chose | 50% | 75% |",  # Nothing was found in c.
            "| Pages opened | 4 | 4 |",
            "| meetings | 1 | 0 |",
            "| one | - | 1 |\n| two | 2 | - |",  # Missing from the other.
            "| one | - | 1 |\n| two | 1 | - |",  # Another kind.
            "| b | 1 (finished) | 0 (finished) |",
        ):
            self.assertIn(line, text)
        lines = differences(trials, ["a", "c"])
        self.assertEqual([line["url"] for line in lines], ["u1", "u2", "u3", "u4"])
        self.assertEqual(lines[1]["kinds"], {"one": "meeting_minutes", "two": None})
        self.assertEqual(differences([trials[0], trials[0]], ["a", "c"]), [])  # All agree.

    def test_what_counts_as_chosen(self) -> None:
        department = self.configuration.departments[0]
        folder = self.archive / "US" / department.state / department.id
        results = self.archive / "runs/r/department-results"
        for path in (folder, results):
            path.mkdir(parents=True)

        addresses = AddressList(folder)
        for name, why in (("noted", ADDRESS_ONLY), ("rule", LEFT_OUT), ("has", HAS_MINUTES)):
            link = mock.Mock(text=name, heading=None, row=None)
            addresses.note(f"https://x.org/{name}", why, Classification.MEETING_AGENDA, link,
                           None, None)
        addresses.save()
        queue = DownloadQueue(folder)
        queue.add(QueuedFile(url="https://x.org/waits", classification=Classification.DISPATCH_LOG))
        queue.save()
        (results / f"{department.id}.json").write_text(json.dumps({"resources": [
            {"source_url": "https://x.org/failed", "classification": CALLS, "label": "F"},
            {"source_url": "https://x.org/unknown", "classification": None, "label": None}]}))
        found = _found(self.archive, "r", department)
        self.assertEqual({key: item["kind"] for key, item in found.items()}, {
            "https://x.org/noted": "meeting_agenda", "https://x.org/waits": "dispatch_log",
            "https://x.org/failed": CALLS})
        self.assertEqual(_found(self.archive, "none", self.configuration.departments[1]), {})


class CompareTests(OfflineCase):
    def arguments(self, *more: str) -> argparse.Namespace:
        return cli.build_parser().parse_args([
            "collect", "--live", "--mode", "backfill", "--llm-provider", "anthropic",
            "--llm-backend", "cli", "--llm-model", "claude-sonnet-5-6", *more])

    async def compare(
        self, models: dict[str, Any], *more: str, refused: str | None = None
    ) -> tuple[int, str]:
        """`models` answers for each effort."""
        def connect(url: str, llm: LlmConfig) -> Any:
            wrong = LlmError(ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT)
            error = wrong if llm.effort == refused else None
            return mock.Mock(decide=models[str(llm.effort)].decide,
                             check=mock.AsyncMock(side_effect=error), aclose=mock.AsyncMock())

        services = mock.Mock(
            gateway=self.gateway_client(), scanner=self.scanner, extractor=self.extractor,
            authentication="subscription", aclose=mock.AsyncMock())
        services.problems = mock.AsyncMock(return_value=[])
        said = io.StringIO()
        with (
            mock.patch.object(cli, "require_live_opt_in"),
            mock.patch.object(cli, "collector_problems", return_value=[]),
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            mock.patch.object(cli, "LiveServices", return_value=services),
            mock.patch.object(cli.BrokerClient, "connect", side_effect=connect),
            contextlib.redirect_stdout(said), contextlib.redirect_stderr(said),
        ):
            return await cli._compare(self.arguments(*more)), said.getvalue()

    def files(self) -> dict[str, bytes]:
        return {str(path.relative_to(self.archive)): path.read_bytes()
                for path in self.archive.rglob("*")
                if path.is_file() and "comparisons" not in path.parts}

    async def test_each_setting_starts_from_nothing_and_the_archive_stays(self) -> None:
        department = self.configuration.departments[0]
        await run_collection(
            self.configuration, [department], Mode.BACKFILL, self.dependencies())
        before = self.files()
        lazy = RuleModel()
        lazy.choose = lambda seen: []
        code, said = await self.compare(
            {"medium": RuleModel(), "high": lazy}, "--department", department.id,
            "--compare", MEDIUM, "--compare", HIGH, "--compare", MEDIUM)
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), before)
        [folder] = (self.archive / "comparisons").iterdir()
        report = json.loads((folder / "report.json").read_text())
        names = ["1-claude-sonnet-5-6-medium", "2-claude-sonnet-5-6-high",
                 "3-claude-sonnet-5-6-medium"]
        self.assertEqual([item["name"] for item in report["settings"]], names)
        self.assertEqual(
            [item["summary"]["llm"]["effort"] for item in report["settings"]],
            ["medium", "high", "medium"])
        collected = [item["summary"]["totals"]["collected"] for item in report["settings"]]
        self.assertGreater(collected[0], 0)  # Although the real archive has them all.
        self.assertEqual(collected, [collected[0], 0, collected[0]])
        lines = [
            json.loads(line) for line in (folder / "differences.jsonl").read_text().splitlines()]
        self.assertTrue(lines)
        for line in lines:
            self.assertIsNone(line["kinds"][names[1]])
            self.assertIsNotNone(line["kinds"][names[0]])
            self.assertEqual(line["kinds"][names[0]], line["kinds"][names[2]])
        self.assertIn("# Comparison of model settings", said)
        self.assertIn(f"{folder}", said)

    async def test_a_plan_limit_keeps_what_ended(self) -> None:
        class Exhausted:
            async def decide(self, observation: str) -> Decision:
                raise LlmError(ErrorCategory.SUBSCRIPTION_EXHAUSTED)

        ids = [item for one in self.configuration.departments[:2]
               for item in ("--department", one.id)]
        code, said = await self.compare(
            {"medium": RuleModel(), "high": Exhausted()}, *ids,
            "--compare", MEDIUM, "--compare", HIGH, "--compare", MEDIUM)
        self.assertEqual(code, 4)
        self.assertIn("stopped the comparison early: subscription_exhausted", said)
        self.assertIn("0 of 2 departments ended with every setting", said)
        [folder] = (self.archive / "comparisons").iterdir()
        self.assertEqual(len(json.loads((folder / "report.json").read_text())["settings"]), 2)

    async def test_refused_before_anything_is_collected(self) -> None:
        both = ("--compare", MEDIUM, "--compare", HIGH)
        models = {"medium": RuleModel(), "high": RuleModel()}
        with self.assertRaisesRegex(ConfigError, "named with --department"):
            await self.compare(models, *both)
        one = ("--department", self.configuration.departments[0].id)
        with self.assertRaises(SecurityConfigurationError) as caught:
            await self.compare(models, *one, *both, refused="high")
        self.assertIn("claude-sonnet-5-6, high", caught.exception.problems[0])
        self.configuration.settings.storage.max_total_bytes = 1_000_000
        with self.assertRaisesRegex(ConfigError, "too little"):
            await self.compare(models, *one, *both)
        self.assertFalse((self.archive / "comparisons").exists())
        self.assertEqual(self.upstream.urls(), [])

    def test_collect_with_compare_never_collects_normally(self) -> None:
        with (mock.patch.object(cli, "_compare", mock.AsyncMock(return_value=0)) as compare,
              mock.patch.object(cli, "_collect", mock.AsyncMock(return_value=0)) as collect):
            cli.main(["collect", "--live", "--mode", "backfill", "--compare", MEDIUM])
            self.assertEqual((compare.call_count, collect.call_count), (1, 0))
            cli.main(["collect", "--live", "--mode", "backfill"])
            self.assertEqual((compare.call_count, collect.call_count), (1, 1))
