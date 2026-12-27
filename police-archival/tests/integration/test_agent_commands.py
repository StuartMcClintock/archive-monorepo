"""The scout and find-websites commands from the command line to the files they leave."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
from collections import Counter
from types import SimpleNamespace
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.config import ConfigError
from police_archive.llm.base import Decision, ErrorCategory, LlmError
from police_archive.security import preflight
from tests.support.fakes import OfflineCase, ScriptedModel

SCOUT = [
    lambda seen: [("set_police_page", {"page_id": seen["current_page"]["id"]}),
                  ("finish", {"summary": "done"})],
]


class Broker(ScriptedModel):
    async def check(self) -> str:
        return "api_key"

    async def aclose(self) -> None:
        return None


class Lookup:
    def __init__(self) -> None:
        self.searches: Counter[str] = Counter()

    async def check(self, wanted: str, free: list[str]) -> list[str]:
        self.order = free if wanted == "free" else ["brave" if wanted == "auto" else wanted]
        self.provider = self.order[0]
        return self.order

    async def aclose(self) -> None:
        return None

    async def search(self, query: str) -> list[dict[str, str]]:
        self.searches[self.provider] += 1
        return [{"id": "R1", "url": "https://a.example/pd", "title": "A", "description": ""}]

    async def open(self, result: str) -> tuple[str, str, bytes]:
        return "https://a.example/pd", "text/html", b"<title>Aville, TX</title>"


class CommandTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        self.extractor.service.heartbeat()
        live = {preflight.LIVE_VARIABLE: preflight.LIVE_VALUE}
        for patch in (
            mock.patch.dict("os.environ", live),
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            mock.patch.object(cli, "load_settings", return_value=self.configuration.settings),
            mock.patch.object(cli, "collector_problems", return_value=[]),
            mock.patch.object(cli.GatewayClient, "connect", lambda url: self.gateway_client()),
            mock.patch.object(cli, "ClamdScanner", return_value=self.scanner),
            mock.patch.object(cli, "SpoolExtractor", return_value=self.extractor),
        ):
            self.enterContext(patch)

    async def run_command(self, broker: Broker, *arguments: str) -> tuple[int, str]:
        args: argparse.Namespace = cli.build_parser().parse_args([
            *arguments, "--live", "--llm-provider", "anthropic", "--llm-backend", "api",
            "--llm-model", "fixture-model"])
        connect = mock.Mock(return_value=broker)
        action = cli._scout if args.command == "scout" else cli._find_websites
        output = io.StringIO()
        with (mock.patch.object(cli.BrokerClient, "connect", connect),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            code = await action(args)
        self.agent = connect.call_args.args[2] if connect.called else None
        return code, output.getvalue()

    async def test_scout(self) -> None:
        # Neither the scanner nor the document processor is running, and neither is needed.
        code, text = await self.run_command(Broker(SCOUT), "scout", "--department", "gammaton-pd")
        self.assertEqual((code, self.agent), (0, "scout"), text)
        self.assertIn("gammaton-pd: mapped (finished)", text)
        found = json.loads((self.archive / "maps/gammaton-pd.json").read_text())
        self.assertEqual(found["police_page"], "https://gammaton.example/pd/dispatch")

    async def test_scout_reports_an_early_stop(self) -> None:
        stopped = LlmError(ErrorCategory.API_QUOTA_EXHAUSTED)
        code, text = await self.run_command(Broker([stopped]), "scout", "--workers", "1")
        self.assertEqual((code, "api_quota_exhausted" in text), (4, True))

    def test_workers_also_set_the_model_requests(self) -> None:
        select = ["--llm-provider", "anthropic", "--llm-backend", "cli", "--llm-model", "m"]
        settings = self.configuration.settings
        for command in (["collect", "--mode", "backfill"], ["scout"], ["find-websites"]):
            for extra, expected in (
                ([], (settings.run.workers, 1)),
                (["--workers", "3"], (3, 3)),
                (["--workers", "3", "--llm-max-concurrency", "2"], (3, 2)),
            ):
                args = cli.build_parser().parse_args([*command, *select, *extra])
                workers, llm = cli._parallel(args, settings)
                self.assertEqual((workers, llm.max_concurrency), expected, (command, extra))
            for wrong in ("0", str(settings.run.max_workers + 1)):
                args = cli.build_parser().parse_args([*command, *select, "--workers", wrong])
                with self.assertRaisesRegex(ConfigError, "--workers must be between"):
                    cli._parallel(args, settings)

    async def test_several_departments_at_once(self) -> None:
        active = peak = 0

        class Slow(Broker):
            async def decide(self, observation: str) -> Decision:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.05)
                active -= 1
                return await super().decide(observation)

        code, text = await self.run_command(Slow(SCOUT * 3), "scout", "--workers", "3")
        self.assertEqual((code, peak), (0, 3), text)
        self.assertEqual(len(list((self.archive / "maps").glob("*.json"))), 3)
        self.assertIn("3 of 3 department(s) surveyed", text)

    async def test_find_websites(self) -> None:
        folder = self.tmp / "finder"
        folder.mkdir()
        self.configuration.settings.finder.folder = folder
        agency: dict[str, Any] = {"ori": "TX0000001", "name": "Aville Police Department",
                                  "type": "City", "place": "AVILLE", "state": "TX"}
        (folder / "agencies.json").write_text(
            json.dumps({"schema_version": 1, "agencies": [agency]}))
        self.enterContext(mock.patch.object(cli, "LookupClient", SimpleNamespace(
            connect=lambda url: Lookup())))
        turns = [[("search_web", {"query": "aville police"})],
                 [("open_result", {"result_id": "R1"})],
                 [("propose_website", {"result_id": "R1", "basis": "City"})]]
        code, text = await self.run_command(Broker(turns), "find-websites")
        self.assertEqual((code, self.agent), (0, "finder"), text)
        self.assertIn("1 proposed, 0 not found", text)
        self.assertIn("web search: brave", text)
        code, text = await self.run_command(Broker([]), "find-websites")
        self.assertEqual((code, self.agent), (0, None))
        self.assertIn("tried before", text)
        code, text = await self.run_command(
            Broker(turns), "find-websites", "--again", "--search", "free")
        self.assertEqual(code, 0, text)
        self.assertIn("web search: tavily, then exa, then youcom, then serper", text)
        self.assertRegex(text, r"searches: 1 with tavily\. Model tokens: \d+")
        used = [json.loads(path.read_text()) for path in folder.glob("results/*.json")]
        self.assertEqual(sorted(str(run["searches"]) for run in used),
                         ["{'brave': 1}", "{'tavily': 1}"])
