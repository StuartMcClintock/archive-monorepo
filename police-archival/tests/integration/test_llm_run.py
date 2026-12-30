"""Model access across a whole run: limits, retries, halting, resuming and reporting."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import functools
import io
import json
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.agent.state import AgentState
from police_archive.config import Mode
from police_archive.llm.base import Decision, ErrorCategory, LlmError, ToolCall
from police_archive.llm.contract import LlmConfig
from police_archive.llm.session import RunModel
from police_archive.orchestration.runner import run_collection
from tests.support.fakes import ALPHAVILLE, GAMMATON, OfflineCase, html, pdf

CONFIG = LlmConfig(provider="openai", backend="cli", model="fixture-model", max_concurrency=2)
C = ErrorCategory


class RunCase(OfflineCase):
    llm = CONFIG

    async def collect(self, mode: Mode = Mode.BACKFILL, workers: int = 1) -> dict[str, Any]:
        return await run_collection(
            self.configuration, self.configuration.departments, mode, self.dependencies(), workers
        )


class ManyDepartmentsTests(RunCase):
    departments = [
        ALPHAVILLE | {"id": f"dept-{n}", "seed_urls": [f"https://pd{n}.example.org/logs"],
                      "approved_hosts": [f"pd{n}.example.org"], "third_party_hosts": []}
        for n in range(8)
    ]

    def setUp(self) -> None:
        super().setUp()
        for n in range(8):
            self.upstream.replies[f"https://pd{n}.example.org/logs"] = html("<p>nothing</p>")

    async def test_eight_workers_never_exceed_two_requests(self) -> None:
        active = peak = 0
        decide = self.model.decide

        async def tracked(observation: str) -> Decision:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.005)
            active -= 1
            return await decide(observation)

        self.model.decide = tracked
        summary = await self.collect(workers=8)
        self.assertEqual((peak, summary["workers"]), (2, 8))
        self.assertEqual(summary["llm"]["requests"], 8)

    async def test_a_run_wide_failure_stops_every_later_request(self) -> None:
        calls = 0

        async def exhausted(observation: str) -> Decision:
            nonlocal calls
            calls += 1
            raise LlmError(C.SUBSCRIPTION_EXHAUSTED)

        self.model.decide = exhausted
        summary = await self.collect()
        self.assertEqual(calls, 1)
        # Later departments are not even opened, because nothing could decide what to collect.
        self.assertEqual(self.upstream.urls(), ["https://pd0.example.org/logs"])
        self.assertEqual({d["status"] for d in summary["departments"].values()}, {"failed"})
        self.assertEqual(summary["llm"]["quota_termination"], "subscription_exhausted")


class SingleDepartmentTests(RunCase):
    departments = [ALPHAVILLE]

    async def test_completed_work_survives_exhaustion_and_the_next_run_continues(self) -> None:
        decide = self.model.decide
        turns = 0

        async def limited(observation: str) -> Decision:
            nonlocal turns
            turns += 1
            if turns > 1:
                raise LlmError(C.SUBSCRIPTION_EXHAUSTED)
            return await decide(observation)

        self.model.decide = limited
        first = await self.collect()
        kept = first["totals"]["collected"]
        self.assertGreater(kept, 0)
        self.assertEqual(len(list(self.archive.glob("US/*/*/*/originals/*"))), kept)
        self.assertEqual(list(self.archive.glob("handoff/*/*")), [])
        self.model.decide = decide
        self.model.observations.clear()
        second = await self.collect()
        self.assertIsNone(second["llm"]["halted_by"])
        self.assertEqual(second["departments"]["alphaville-pd"]["status"], "completed_with_gaps")
        self.assertEqual(len(list(self.archive.glob("handoff/*/*"))), 1)

    async def test_summary_reports_what_was_used(self) -> None:
        summary = await self.collect()
        llm = summary["llm"]
        self.assertEqual(
            (llm["provider"], llm["backend"], llm["requested_model"], llm["effort"]),
            ("openai", "cli", "fixture-model", "provider default"),
        )
        self.assertEqual(llm["actual_models"], {"not reported": llm["requests"]})
        self.assertEqual(llm["successful_requests"], llm["requests"])
        self.assertEqual(llm["usage"]["input_tokens"]["reported_total"], 100 * llm["requests"])
        self.assertIsNone(llm["usage"]["cached_input_tokens"]["reported_total"])
        self.assertEqual(llm["cost"]["billing"], "subscription")
        self.assertIsNone(llm["cost"]["provider_reported_charge_usd"])
        run = self.archive / "runs" / summary["run_id"]
        self.assertEqual(json.loads((run / "summary.json").read_text())["llm"], llm)
        text = (run / "summary.md").read_text()
        self.assertIn("- Provider and backend: openai, cli", text)
        self.assertIn("(not reported cached)", text)
        self.assertIn("actual charge not reported", text)

    async def test_unreported_usage_still_counts_against_the_budget(self) -> None:
        self.configuration = self.make_configuration(token_budget=5_000)
        self.model.choose = lambda seen: []

        async def silent(observation: str) -> Decision:
            return Decision(calls=[{"name": "check_archive", "arguments": {"link_id": "L1"}}])

        self.model.decide = silent
        summary = await self.collect()
        department = summary["departments"]["alphaville-pd"]
        self.assertEqual(department["stop_reason"], "token_budget")
        self.assertIsNone(department["usage"]["input_tokens"])
        self.assertGreater(department["usage"]["agent_turns_without_token_usage"], 0)

    async def test_exit_status(self) -> None:
        self.configuration.settings.llm.provider = "openai"
        arguments = cli.build_parser().parse_args(
            ["collect", "--live", "--mode", "backfill", "--llm-backend", "cli", "--llm-model", "m"]
        )
        for category, expected in ((C.SUBSCRIPTION_EXHAUSTED, 4), (C.CLI_FAILURE, 1), (None, 0)):
            with self.subTest(category):
                code, _ = await self.run_command(arguments, category)
                self.assertEqual(code, expected)

    async def run_command(
        self, arguments: argparse.Namespace, category: ErrorCategory | None
    ) -> tuple[int, str]:
        decide = self.model.decide

        async def maybe(observation: str) -> Decision:
            if category:
                raise LlmError(category)
            return await decide(observation)

        services = mock.Mock(
            gateway=self.gateway_client(), broker=mock.Mock(decide=maybe), scanner=self.scanner,
            extractor=self.extractor, authentication="chatgpt_subscription",
            aclose=mock.AsyncMock(), problems=mock.AsyncMock(return_value=[]),
        )
        output = io.StringIO()
        with (
            mock.patch.object(cli, "require_live_opt_in"),
            mock.patch.object(cli, "collector_problems", return_value=[]) as problems,
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            mock.patch.object(cli, "LiveServices", return_value=services),
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(output),
        ):
            code = await cli._collect(arguments)
        problems.assert_called_once_with(Path(cli.DEFAULT_ATTESTATION), cli_backend=True)
        text = output.getvalue()
        for shown in ("provider: openai", "backend: cli", "model: m", "effort: provider default",
                      "timeout: 180 seconds", "retries: 2", "concurrent requests: 1",
                      "billing warning", "authentication: chatgpt_subscription"):
            self.assertIn(shown, text)
        return code, text


class RetryTests(OfflineCase):
    async def play(self, *errors: LlmError, retries: int = 2) -> tuple[Any, list[float], RunModel]:
        script = list(errors)
        waits: list[float] = []

        class Client:
            async def decide(self, observation: str) -> Decision:
                if script:
                    raise script.pop(0)
                return Decision(calls=[])

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        config = CONFIG.model_copy(update={"max_retries": retries})
        model = RunModel(Client(), config, max_retry_after=60, sleep=sleep, jitter=lambda: 1.0)
        try:
            outcome: Any = await model.decide("{}")
        except LlmError as exc:
            outcome = exc
        return outcome, waits, model

    async def test_transient_failures_are_retried_within_bounds(self) -> None:
        transient = LlmError(C.TRANSIENT_FAILURE)
        outcome, waits, model = await self.play(transient, transient)
        self.assertIsInstance(outcome, Decision)
        self.assertEqual(waits, [1.0, 2.0])
        report = model.report()
        self.assertEqual((report["requests"], report["failed_requests"], report["retries"]),
                         (3, 2, 2))
        outcome, waits, model = await self.play(*[transient] * 5)
        self.assertIs(outcome, transient)
        self.assertEqual((len(waits), model.halted), (2, None))
        self.assertEqual((await self.play(transient, retries=0))[1], [])

    async def test_provider_waits_are_respected_or_given_up_on(self) -> None:
        _, waits, _ = await self.play(LlmError(C.RATE_LIMITED, retry_after=30))
        self.assertEqual(waits, [31.0])
        outcome, waits, _ = await self.play(LlmError(C.RATE_LIMITED, retry_after=3600))
        self.assertEqual((outcome.category, waits), (C.RATE_LIMITED, []))

    async def test_permanent_failures_are_never_retried(self) -> None:
        for category in (
            C.INVALID_CONFIGURATION, C.UNSUPPORTED_MODEL_OR_EFFORT, C.MISSING_EXECUTABLE,
            C.MISSING_AUTHENTICATION, C.INCOMPATIBLE_AUTHENTICATION, C.AUTHENTICATION_FAILURE,
            C.SUBSCRIPTION_EXHAUSTED, C.API_QUOTA_EXHAUSTED, C.SECURITY_VIOLATION,
        ):
            with self.subTest(category):
                outcome, waits, model = await self.play(LlmError(category))
                self.assertEqual((outcome.category, waits), (category, []))
                with self.assertRaises(LlmError) as caught:
                    await model.decide("{}")
                self.assertEqual(caught.exception.code, "run_halted")
                self.assertEqual(model.report()["requests"], 1)


class PauseTests(OfflineCase):
    """A plan with a limit that resets after some hours, on a clock that only waiting moves."""

    departments = [GAMMATON]
    llm = CONFIG

    def setUp(self) -> None:
        super().setUp()
        self.now = 0.0
        self.said: list[str] = []
        self.asked: list[float] = []

    def plan(self, limits: list[tuple[float, float]], told: bool = True,
             answer: Any = None, longest: float = 21_600) -> RunModel:
        """Every request between the two times of a limit is refused."""
        case = self

        class Client:
            async def decide(self, observation: str) -> Decision:
                case.asked.append(case.now)
                await asyncio.sleep(0)
                for start, end in limits:
                    if start <= case.now < end:
                        raise LlmError(C.SUBSCRIPTION_EXHAUSTED,
                                       retry_after=end - case.now if told else 1800)
                return answer(json.loads(observation)) if answer else Decision(calls=[])

        async def sleep(seconds: float) -> None:
            until = self.now + seconds
            await asyncio.sleep(0)
            self.now = max(self.now, until)

        return RunModel(Client(), CONFIG, max_pause=longest, sleep=sleep, say=self.said.append,
                        clock=lambda: self.now)

    async def test_all_requests_wait_once_for_the_reset(self) -> None:
        model = self.plan([(0, 7200)])
        await asyncio.gather(*(model.decide("{}") for _ in range(5)))
        self.assertEqual(len([at for at in self.asked if at < 7200]), 2)  # Those already running.
        self.assertEqual(self.now, 7260)
        report = model.report()
        self.assertEqual((report["pauses"], report["paused_seconds"], len(self.said)),
                         (1, 7260, 1))
        self.assertIsNone(report["halted_by"])

    async def test_without_a_time_it_tries_again_every_half_hour(self) -> None:
        model = self.plan([(0, 7000)], told=False)
        await model.decide("{}")
        self.assertEqual(self.asked, [0, 1860, 3720, 5580, 7440])

    async def test_a_limit_that_lasts_too_long_ends_the_run(self) -> None:
        for limits, told in ([(0, 90_000)], True), ([(0, 90_000)], False):
            self.now, self.asked = 0, []
            model = self.plan(limits, told)
            with self.subTest(told=told), self.assertRaises(LlmError):
                await model.decide("{}")
            self.assertEqual(model.report()["quota_termination"], "subscription_exhausted")
            self.assertLessEqual(self.now, 21_600)
        # Several limits in one run are fine, if there is an answer between them.
        self.now = 0
        model = self.plan([(0, 18_000), (20_000, 38_000)])
        await model.decide("{}")
        self.now = 20_000
        await model.decide("{}")
        self.assertEqual(model.report()["pauses"], 2)

    async def test_the_queue_is_downloaded_during_the_wait(self) -> None:
        site = "https://gammaton.example"
        names = ("a", "b", "c")
        self.upstream.replies |= {
            f"{site}/pd/dispatch": html("<html>" + "".join(
                f"<a href='/{n}.pdf'>Minutes {n}</a>" for n in names)),
            **{f"{site}/{n}.pdf": pdf(n) for n in names}}
        done: list[float] = []

        def answer(seen: dict[str, Any]) -> Decision:
            if len(self.asked) == 1:
                self.now = 100  # The limit is reached after the first answer.
                calls = [ToolCall(name="download_document", arguments={
                    "link_id": link["id"], "classification": "meeting_minutes"})
                    for link in seen["current_page"]["links"]]
            elif not done:  # One more turn, which would be too late if the wait counted.
                done.extend([self.now, len(list(self.archive.glob("US/*/*/*/originals/*")))])
                calls = [ToolCall(name="list_links", arguments={"page_id": "P1"})]
            else:
                calls = [ToolCall(name="finish_collection", arguments={"summary": "done"})]
            return Decision(calls=calls)

        model = self.plan([(50, 18_000)], answer=answer)
        self.configuration.settings.run.no_limits = True
        self.configuration.settings.run.department_minutes = 60
        dependencies = dataclasses.replace(self.dependencies(), model=model)
        state = functools.partial(AgentState, clock=lambda: self.now)
        with mock.patch("police_archive.orchestration.job.AgentState", state):
            summary = await run_collection(
                self.configuration, self.configuration.departments, Mode.BACKFILL, dependencies)
        result = summary["departments"]["gammaton-pd"]
        self.assertEqual((result["stop_reason"], result["counts"]["collected"]), ("finished", 3))
        self.assertEqual(done, [18_060, 3])  # All were saved before the model answered again.
        self.assertEqual((summary["llm"]["pauses"], result["usage"]["agent_turns"]), (1, 3))

    async def test_the_wait_does_not_use_up_the_time_of_a_department(self) -> None:
        finish = [ToolCall(name="finish_collection", arguments={"summary": "done"})]
        model = self.plan([(0, 7200)], answer=lambda _: Decision(calls=finish))
        sleep = model._sleep

        async def slow(seconds: float) -> None:
            await asyncio.sleep(0.4)
            await sleep(seconds)

        model._sleep = slow
        self.configuration = self.make_configuration(agent_timeout_seconds=0.3)
        dependencies = dataclasses.replace(self.dependencies(), model=model)
        summary = await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL, dependencies)
        self.assertEqual(summary["departments"]["gammaton-pd"]["stop_reason"], "finished")


if __name__ == "__main__":
    unittest.main()
