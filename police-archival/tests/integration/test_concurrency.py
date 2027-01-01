"""Parallel jobs, isolation between departments, locking and real server streaming."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import sqlite3
import tempfile
import weakref
from pathlib import Path
from unittest import mock

import httpx
import uvicorn

from police_archive.agent import workflow
from police_archive.agent.toolbox import Toolbox
from police_archive.config import Mode
from police_archive.fetch.client import FetchError, GatewayClient
from police_archive.gateway.app import create_app
from police_archive.gateway.core import GatewayCore
from police_archive.network.throttle import HostThrottle
from police_archive.orchestration import runner
from police_archive.orchestration.runner import RunLockedError, run_collection, run_lock
from police_archive.orchestration.slots import Place
from police_archive.wayback.submit import is_collecting
from tests.support.fakes import (
    ALPHAVILLE,
    BETATOWN,
    GAMMATON,
    OfflineCase,
    Reply,
    html,
    no_sleep,
    pdf,
)


def department(number: int) -> dict[str, object]:
    host = f"pd{number}.example.org"
    return ALPHAVILLE | {
        "id": f"dept-{number}",
        "seed_urls": [f"https://{host}/logs"],
        "approved_hosts": [host],
        "third_party_hosts": [],
    }


class ParallelTests(OfflineCase):
    departments = [department(number) for number in range(8)]

    def setUp(self) -> None:
        super().setUp()
        for n in range(8):
            links = "".join(
                f"<a href='/{m}.pdf'>Call Log 2022-{m:02d}</a>" for m in range(1, 13)
            )
            self.upstream.replies[f"https://pd{n}.example.org/logs"] = html(links)
            for m in range(1, 13):
                # The same bytes across departments are deliberately stored for each of them.
                self.upstream.replies[f"https://pd{n}.example.org/{m}.pdf"] = pdf(f"SYN {m}")

    async def test_concurrent_jobs_finalize_consistently(self) -> None:
        active = peak = 0
        decide = self.model.decide

        async def tracked(observation: str):  # type: ignore[no-untyped-def]
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.005)
            active -= 1
            return await decide(observation)

        self.model.decide = tracked
        summary = await run_collection(
            self.configuration,
            self.configuration.departments,
            Mode.BACKFILL,
            self.dependencies(),
            workers=4,
        )
        self.assertEqual(peak, 4)
        self.assertEqual(summary["totals"]["collected"], 96)
        connection = sqlite3.connect(self.archive / "archive-index.sqlite")
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 96)
        for n in range(8):
            manifest = self.archive / f"US/TX/dept-{n}/2022/manifest.jsonl"
            self.assertEqual(len(manifest.read_text().splitlines()), 12)
            self.assertEqual(len(list(self.archive.glob(f"handoff/dept-{n}/*.json"))), 1)
        self.assertEqual(list(self.archive.rglob(".tmp-*")), [])

    async def test_a_long_run_keeps_only_what_the_summary_says(self) -> None:
        """Thousands of departments would fill the memory if their results waited for the end."""
        real_run, results, alive = runner.run_department, [], []

        async def run(context: object, department: object, place: Place) -> object:
            gc.collect()
            alive.append(sum(result() is not None for result in results))
            report = await real_run(context, department, place)  # type: ignore[arg-type]
            report.result.known_gaps = [f"gap {n}" for n in range(300)]
            results.append(weakref.ref(report.result))
            return report

        with mock.patch.object(runner, "run_department", run):
            summary = await run_collection(
                self.configuration, self.configuration.departments, Mode.BACKFILL,
                self.dependencies(), workers=1,
            )
        self.assertEqual(alive, [0] * 8)
        self.assertEqual(summary["totals"]["collected"], 96)
        gaps = summary["departments"]["dept-0"]["known_gaps"]
        self.assertEqual(
            gaps[49:52], ["gap 49", "and 200 more in the department result file", "gap 250"]
        )
        self.assertEqual((len(gaps), gaps[-1]), (101, "gap 299"))

    async def with_a_slow_website(self, no_limits: bool) -> tuple[list[str], list[str]]:
        """What ended, in this order, with one worker. The files of dept-0 wait for dept-2."""
        real_save, real_run = Toolbox.save, runner.run_department
        ended, aside, others = [], [], asyncio.Event()

        async def save(toolbox: Toolbox, item: object) -> object:
            result = await real_save(toolbox, item)  # type: ignore[arg-type]
            if toolbox._state.department.id == "dept-0" and no_limits and aside:
                await asyncio.wait_for(others.wait(), 10)
            return result

        async def run(context: object, department: object, place: Place) -> object:
            leave = place.leave

            def noted() -> bool:
                left = leave()
                aside.extend([department.id] if left else [])  # type: ignore[attr-defined]
                return left

            place.leave = noted  # type: ignore[method-assign]
            report = await real_run(context, department, place)  # type: ignore[arg-type]
            ended.append(department.id)  # type: ignore[attr-defined]
            if department.id == "dept-2":  # type: ignore[attr-defined]
                others.set()
            return report

        with (mock.patch.object(Toolbox, "save", save),
              mock.patch.object(runner, "run_department", run),
              mock.patch.object(workflow, "ASIDE_AFTER_SECONDS", 0)):
            summary = await run_collection(
                self.configuration, self.configuration.departments[:4], Mode.BACKFILL,
                self.dependencies(), workers=1, no_limits=no_limits)
        self.assertEqual(summary["totals"]["collected"], 48)
        self.assertEqual({item["stop_reason"] for item in summary["departments"].values()},
                         {"finished"})
        return ended, aside

    async def test_a_slow_website_does_not_hold_up_the_others(self) -> None:
        ended, aside = await self.with_a_slow_website(no_limits=True)
        self.assertEqual(ended[:2], ["dept-1", "dept-2"])
        self.assertIn("dept-0", ended[2:])
        self.assertEqual(aside[0], "dept-0")
        log = next(self.archive.glob("runs/*/logs/dept-0.jsonl")).read_text()
        self.assertEqual(log.count('"stepped_aside"'), 1)

    async def test_with_work_limits_nobody_steps_aside(self) -> None:
        ended, aside = await self.with_a_slow_website(no_limits=False)
        self.assertEqual((ended, aside), ([f"dept-{n}" for n in range(4)], []))

    async def test_the_summary_says_how_long_pages_waited_for_a_tab(self) -> None:
        chosen = self.configuration.departments[:4]
        for number, department in enumerate(chosen[:3]):
            reply = self.upstream.replies[department.seed_urls[0]]
            assert isinstance(reply, Reply)
            reply.waited = float(number)
        # Two waits for one page: 7 for the redirect, 2 for the page.
        moved = chosen[2].seed_urls[0]
        self.upstream.replies[f"{moved}/new"] = self.upstream.replies[moved]
        self.upstream.replies[moved] = Reply(
            status=302, headers={"location": f"{moved}/new"}, waited=7.0)
        timeout = FetchError("timeout", "too late", retryable=True)
        real = Toolbox._read_page

        async def read_page(toolbox: Toolbox, url: str) -> object:
            if url == chosen[3].seed_urls[0]:
                raise timeout
            return await real(toolbox, url)

        with mock.patch.object(Toolbox, "_read_page", read_page):
            summary = await run_collection(
                self.configuration, chosen, Mode.BACKFILL, self.dependencies(), workers=4)
        self.assertEqual(summary["browser"], {
            "pages": 3, "median_wait_seconds": 1.0, "wait_seconds_of_19_in_20": 9.0,
            "longest_wait_seconds": 9.0, "timeouts": 1})
        text = next(self.archive.glob("runs/*/summary.md")).read_text()
        self.assertIn("3 pages: half at most 1.0 s, 19 of 20 at most 9.0 s, longest 9.0 s", text)

    async def test_worker_bounds(self) -> None:
        for workers in (0, 99):
            with self.assertRaises(ValueError):
                await run_collection(
                    self.configuration, [], Mode.BACKFILL, self.dependencies(), workers
                )


class IsolationTests(OfflineCase):
    departments = [ALPHAVILLE, BETATOWN, GAMMATON]

    async def test_one_broken_department_does_not_affect_others(self) -> None:
        folder = self.archive / "US/OH/betatown-pd/2020"
        folder.mkdir(parents=True)
        (folder / "manifest.jsonl").write_text("not json\n")
        self.upstream.replies["https://gammaton.example/pd/dispatch"] = Reply(status=500)
        summary = await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL, self.dependencies()
        )
        status = {name: item["status"] for name, item in summary["departments"].items()}
        self.assertEqual(
            status,
            {
                "alphaville-pd": "completed_with_gaps",
                "betatown-pd": "failed",
                "gammaton-pd": "failed",
            },
        )
        self.assertIsNone(summary["departments"]["gammaton-pd"]["handoff"])

    async def test_department_timeout_is_a_failure(self) -> None:
        self.configuration = self.make_configuration(agent_timeout_seconds=0.05)

        async def hang(observation: str) -> None:
            await asyncio.sleep(5)

        self.model.decide = hang
        summary = await run_collection(
            self.configuration,
            self.configuration.departments[:1],
            Mode.BACKFILL,
            self.dependencies(),
        )
        self.assertEqual(summary["departments"]["alphaville-pd"]["stop_reason"], "timeout")
        self.assertEqual(list(self.archive.glob("handoff/*/*")), [])

    async def test_runs_are_exclusive_and_interruption_is_visible(self) -> None:
        with run_lock(self.staging), self.assertRaises(RunLockedError):
            await run_collection(self.configuration, [], Mode.BACKFILL, self.dependencies())

        async def interrupt(observation: str) -> None:
            self.assertTrue(is_collecting(self.archive))  # The Wayback job looks for this.
            raise asyncio.CancelledError

        self.model.decide = interrupt
        with self.assertRaises(asyncio.CancelledError):
            await run_collection(
                self.configuration,
                self.configuration.departments[:1],
                Mode.BACKFILL,
                self.dependencies(),
                run_id="interrupted-run",
            )
        summary = json.loads((self.archive / "runs/interrupted-run/summary.json").read_text())
        self.assertEqual(summary["status"], "running")
        self.assertIn("exploring_minutes", summary)  # The dashboard says how much is left of it.
        self.assertFalse(is_collecting(self.archive))


class RealServerTests(OfflineCase):
    """The gateway on a real HTTP server, reached over a Unix socket instead of a network."""

    async def test_streams_and_aborts_like_production(self) -> None:
        url = "https://police.alphaville.example/files/call-log-2023-01-05.pdf"
        body = b"%PDF-" + b"x" * 200_000
        core = GatewayCore(self.configuration, self.upstream, HostThrottle(sleep=no_sleep))
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = str(Path(directory) / "gw.sock")
            config = uvicorn.Config(
                create_app(self.configuration, core),
                uds=path,
                log_level="critical",
                lifespan="off",
            )
            server = uvicorn.Server(config)
            server.capture_signals = contextlib.nullcontext  # type: ignore
            task = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.01)
            client = GatewayClient(
                httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=path), base_url="http://gateway:8080"
                )
            )
            limits = self.configuration.settings.limits

            async def download() -> bytes:
                async with client.stream("alphaville-pd", url, "document", limits) as (_, chunks):
                    return b"".join([chunk async for chunk in chunks])

            try:
                self.upstream.replies[url] = Reply(body)
                self.assertEqual(await download(), body)
                # No declared length, so only the aborted transfer itself reveals the truncation.
                self.upstream.replies[url] = Reply(
                    body, headers={"content-length": ""}, fail_after=100_000
                )
                with self.assertRaises(FetchError) as caught:
                    await download()
                self.assertEqual(caught.exception.code, "interrupted")
                self.assertEqual(
                    await client.policy_fingerprint(), self.configuration.policy_fingerprint()
                )
            finally:
                await client.aclose()
                server.should_exit = True
                await task
