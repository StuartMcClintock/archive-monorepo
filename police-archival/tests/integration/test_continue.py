"""Going on with what an earlier run did not finish."""

from __future__ import annotations

import contextlib
import io
import json
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.config import ConfigError
from police_archive.orchestration.unfinished import earlier_run
from tests.support.fakes import OfflineCase

FIRST, SECOND, THIRD = (f"2026123{n}T000000Z-0000000{n}" for n in range(3))


class ContinueTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        self.ids = [department.id for department in self.configuration.departments]

    def run_of(self, name: str, reasons: dict[str, str | None], **more: Any) -> None:
        """A run on disk. A department without a reason was cut off or never began."""
        folder = self.archive / "runs" / name
        (folder / "department-results").mkdir(parents=True)
        (folder / "summary.json").write_text(json.dumps({
            "status": "running", "mode": "backfill", "workers": 4, "no_limits": True,
            "categories": ["meetings"], "departments_requested": list(reasons)} | more))
        for department, reason in reasons.items():
            if reason:
                path = folder / "department-results" / f"{department}.json"
                path.write_text(json.dumps({"stop_reason": reason}))

    def test_what_is_unfinished(self) -> None:
        self.run_of(FIRST, {"a": "finished", "b": "stalled", "c": "stalled", "d": "stalled"})
        self.run_of(SECOND, {"d": "finished"})
        self.run_of(THIRD, {
            "late": None, "a": "finished", "b": "stalled", "c": "time_limit", "d": "stalled",
            "e": "llm_error", "f": "no_accessible_source"})
        earlier = earlier_run(self.archive)
        self.assertEqual(earlier.run_id, THIRD)
        # b made no progress twice in a row. d did in between, and f had only one try.
        self.assertEqual(earlier.unfinished, ["late", "c", "d", "e", "f"])
        self.assertEqual(earlier.stuck, ["b"])
        self.assertEqual(earlier_run(self.archive, FIRST).unfinished, ["b", "c", "d"])

    def test_runs_that_cannot_be_continued(self) -> None:
        with self.assertRaisesRegex(ConfigError, "no such run"):
            earlier_run(self.archive)
        self.run_of(SECOND, {"a": None})
        (self.archive / "runs/strange").mkdir()
        for name in (FIRST, THIRD, "../runs", ""):
            with self.assertRaisesRegex(ConfigError, "no such run"):
                earlier_run(self.archive, name)
        for broken in ("[]", "{", '{"departments_requested": ["a"]}'):
            (self.archive / "runs" / SECOND / "summary.json").write_text(broken)
            with self.assertRaisesRegex(ConfigError, "no readable summary"):
                earlier_run(self.archive)

    async def collect(self, *more: str) -> tuple[int, str]:
        arguments = cli.build_parser().parse_args([
            "collect", "--live", "--llm-provider", "openai", "--llm-backend", "cli",
            "--llm-model", "m", *more])
        services = mock.Mock(
            gateway=self.gateway_client(), broker=self.model, scanner=self.scanner,
            extractor=self.extractor, authentication="subscription", aclose=mock.AsyncMock())
        services.problems = mock.AsyncMock(return_value=[])
        said = io.StringIO()
        with (
            mock.patch.object(cli, "require_live_opt_in"),
            mock.patch.object(cli, "collector_problems", return_value=[]),
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            mock.patch.object(cli, "LiveServices", return_value=services),
            contextlib.redirect_stdout(said),
        ):
            return await cli._collect(arguments), said.getvalue()

    def latest(self) -> dict[str, Any]:
        path = max((self.archive / "runs").glob("*/summary.json"), key=lambda p: p.stat().st_mtime)
        summary: dict[str, Any] = json.loads(path.read_text())
        return summary

    async def test_only_the_rest_is_collected_with_the_same_settings(self) -> None:
        one, two, three = self.ids
        self.run_of(FIRST, {one: "finished", "gone-pd": None, three: None, two: "timeout"})
        code, said = await self.collect("--continue")
        self.assertEqual(code, 0)
        self.assertIn(f"going on with run {FIRST}: 3 of 4 departments are not finished", said)
        self.assertIn("not configured any more: gone-pd", said)
        summary = self.latest()
        self.assertEqual(summary["departments_requested"], [three, two])
        self.assertEqual(
            (summary["mode"], summary["workers"], summary["no_limits"], summary["categories"]),
            ("backfill", 4, True, ["meetings"]))

        # Once all have ended, there is nothing to go on with, and no service is asked.
        self.run_of("20991231T000000Z-00000000", dict.fromkeys(self.ids, "finished"))
        runs = len(list((self.archive / "runs").glob("*")))
        with mock.patch.object(cli, "_preflight", side_effect=AssertionError):
            code, said = await self.collect("--continue")
        self.assertEqual(code, 0)
        self.assertIn("nothing is left to continue", said)
        self.assertEqual(len(list((self.archive / "runs").glob("*"))), runs)

        code, _ = await self.collect(
            "--continue", FIRST, "--workers", "1", "--mode", "incremental", "--limits",
            "--category", "calls")
        summary = self.latest()
        self.assertEqual(
            (summary["mode"], summary["workers"], summary["no_limits"], summary["categories"]),
            ("incremental", 1, False, ["calls"]))

    async def test_wrong_combinations(self) -> None:
        with self.assertRaisesRegex(ConfigError, "--mode is required"):
            await self.collect()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            await self.collect("--continue", "--department", self.ids[0])
