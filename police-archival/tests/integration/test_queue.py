"""The model explores first. Code downloads what it chose, also in later runs or without a model."""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

from police_archive.agent.state import AgentState
from police_archive.config import Mode
from police_archive.llm.base import ErrorCategory, LlmError
from police_archive.models import Category
from police_archive.orchestration.runner import run_collection
from tests.support.fakes import Reply, ScriptedModel, html, pdf
from tests.integration.test_memory import FINISH, SEED, SITE, MemoryCase, visible

KINDS = {"Call": "calls_for_service_log", "Sale": "property_sale_notice",
         "Minutes": "meeting_minutes", "News": "news_release", "Agenda": "meeting_agenda"}


def choose(seen: dict[str, Any]) -> list[Any]:
    """Takes all files by the first word of their name, opens all pages, then finishes."""
    calls = [("fetch_page", {"link_id": link}) if text.startswith("Page") else
             ("download_document", {"link_id": link, "classification": KINDS[text.split()[0]]})
             for text, link in visible(seen).items() if text.split()[0] in {*KINDS, "Page"}]
    return calls or [FINISH]


class QueueTests(MemoryCase):
    def offer(self, *names: str, path: str = "", more: str = "") -> None:
        links = "".join(f"<a href='/f/{name.replace(' ', '-')}.pdf'>{name}</a>" for name in names)
        self.upstream.replies |= {f"{SITE}{path}" if path else SEED: html(f"<html>{links}{more}")}
        self.upstream.replies |= {
            f"{SITE}/f/{name.replace(' ', '-')}.pdf": pdf(name) for name in names}

    def asked(self) -> list[str]:
        """Files that were requested, in their order."""
        return [url.rsplit("/", 1)[1][:-4].replace("-", " ")
                for url in self.upstream.urls() if "/f/" in url]

    def waiting(self) -> list[dict[str, Any]]:
        return json.loads(next(self.archive.glob("US/**/queue.json")).read_text())["files"]

    def seconds_per_request(self, seconds: float) -> Any:
        return mock.patch.object(
            AgentState, "spent", lambda _: seconds * len(self.upstream.urls()))

    async def test_exploring_comes_first_then_the_most_urgent_files(self) -> None:
        self.offer("Minutes 5 1 2020", "Minutes 5 1 2024", "Call log 5 2 2024",
                   more="<a href='/a'>Page A</a>")
        self.offer("Sale 5 1 2024", "News 5 1 2024", "Call log 5 1 2024", path="/a")
        result = await self.play(choose)
        self.assertEqual(self.upstream.urls()[:2], [SEED, f"{SITE}/a"])
        self.assertEqual(self.asked(), [
            "Call log 5 1 2024", "Call log 5 2 2024", "Sale 5 1 2024", "News 5 1 2024",
            "Minutes 5 1 2024", "Minutes 5 1 2020"])
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (6, "finished"))
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.model.observations[1]["files_waiting_for_download"],
                         {"calls": 1, "meetings": 2})

    async def test_the_next_run_goes_on_without_choosing_again(self) -> None:
        names = [f"Minutes 5 {day} 2024" for day in range(1, 11)]
        self.offer(*names)
        with self.seconds_per_request(10):
            first = await self.play(choose, department_minutes=1)
        self.assertEqual((first["stop_reason"], first["counts"]["collected"]), ("time_limit", 5))
        self.assertIn("5 file(s) wait in the download queue for the next run",
                      first["known_gaps"])
        done = self.asked()
        second = await self.play(choose)
        self.assertEqual(second["counts"]["collected"], 5)
        self.assertEqual(sorted(done + self.asked()), sorted(names))
        self.assertEqual(self.seen(), set())  # The model saw none of them again.

    async def test_a_model_that_is_not_available_does_not_stop_the_downloads(self) -> None:
        self.offer("Minutes 1", "Minutes 2", "Minutes 3")
        error = LlmError(ErrorCategory.SUBSCRIPTION_EXHAUSTED)
        turns = [choose, error]
        with mock.patch("tests.integration.test_memory.ScriptedModel",
                        lambda _: ScriptedModel(turns)):
            result = await self.play(None)
            self.assertEqual((result["status"], result["counts"]["collected"]), ("failed", 3))
            # What waits from an earlier run needs no model at all.
            self.offer("Minutes 4", "Minutes 5")
            turns[:] = [choose, [FINISH]]
            with self.seconds_per_request(40):
                await self.play(None, department_minutes=1)
            self.assertEqual(len(self.waiting()), 1)
            turns[:] = [error]
            result = await self.play(None)
        self.assertEqual((result["status"], result["counts"]["collected"]), ("failed", 1))
        self.assertEqual(self.waiting(), [])

    async def test_a_link_that_was_a_page_goes_back_to_the_model(self) -> None:
        self.offer(more="<a href='/n/1'>News 1</a><a href='/n/2'>News 2</a>")
        self.upstream.replies |= {
            f"{SITE}/n/1": Reply(pdf("one").body, headers={"content-type": "application/pdf"})}
        self.offer("Minutes 7", path="/n/2")
        result = await self.play(choose)
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (2, "finished"))
        self.assertEqual(self.asked(), ["Minutes 7"])
        self.assertIn("Minutes 7", self.seen())

    async def test_a_file_that_fails_is_tried_in_three_runs(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        self.upstream.replies[f"{SITE}/f/Minutes-1.pdf"] = Reply(status=500)
        self.upstream.replies[f"{SITE}/f/Minutes-2.pdf"] = Reply(status=404)
        for run in range(4):
            result = await self.play(choose)
            self.assertEqual(set(self.asked()), [
                {"Minutes 1", "Minutes 2"}, {"Minutes 1"}, {"Minutes 1"}, set()][run])
            self.assertEqual(result["status"], "completed_with_gaps")  # Never forgotten.
        gaps = [gap for gap in result["known_gaps"] if "could_not_be_saved" in gap]
        self.assertEqual(len(gaps), 2)

    async def test_a_long_exploration_is_interrupted_for_the_downloads(self) -> None:
        self.offer("Call log 1", more="<a href='/p0'>Page 0</a>")
        for n in range(8):
            self.offer(path=f"/p{n}", more=f"<a href='/p{n + 1}'>Page {n + 1}</a>")
        self.offer("Minutes 9", path="/p8")
        with self.seconds_per_request(14):
            result = await self.play(choose, department_minutes=3)
        order = [url.rsplit("/", 1)[1] for url in self.upstream.urls()]
        self.assertLess(order.index("Call-log-1.pdf"), order.index("p7"))
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (2, "finished"))

    async def test_an_agenda_is_dropped_when_its_minutes_turn_up_later(self) -> None:
        self.rules = {"agendas_without_minutes_after_days": 90}
        council = "<h2>City Council</h2>"
        self.offer("Agenda 5 1 2014", path="/x", more="<a href='/a'>Page A</a>")
        self.upstream.replies[SEED] = html(
            f"<html>{council}<a href='/f/Agenda-5-1-2014.pdf'>Agenda 5 1 2014</a>"
            "<a href='/a'>Page A</a>")
        self.offer("Minutes 5 1 2014", path="/a")
        self.upstream.replies[f"{SITE}/a"] = html(
            f"<html>{council}<a href='/f/Minutes-5-1-2014.pdf'>Minutes 5 1 2014</a>")
        await self.play(choose)
        self.assertEqual(self.model.observations[1]["files_waiting_for_download"], {"meetings": 1})
        self.assertEqual((self.asked(), self.waiting()), (["Minutes 5 1 2014"], []))

    async def test_files_beyond_the_limit_of_a_run_are_a_gap(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        self.configuration = self.make_configuration(max_files=1)
        for left in (1, 0):
            self.model = ScriptedModel([choose] * 9)
            summary = await run_collection(
                self.configuration, self.configuration.departments, Mode.BACKFILL,
                self.dependencies())
            result = summary["departments"]["gammaton-pd"]
            self.assertEqual((result["stop_reason"], result["status"], len(self.waiting())), (
                "finished", "completed_with_gaps" if left else "completed", left))

    async def test_a_narrow_run_leaves_other_files_in_the_queue(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        with self.seconds_per_request(40):
            await self.play(choose, department_minutes=1)
        self.assertEqual(len(self.waiting()), 1)
        await self.play(choose, categories=[Category.CALLS])
        self.assertEqual((self.asked(), len(self.waiting())), ([], 1))
        await self.play(choose)
        self.assertEqual((len(self.asked()), self.waiting()), (1, []))

    async def test_the_queue_cannot_widen_what_is_approved(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        with self.seconds_per_request(40):
            await self.play(choose, department_minutes=1)
        path = next(self.archive.glob("US/**/queue.json"))
        path.write_text(path.read_text().replace(SITE, "https://attacker.example"))
        await self.play([FINISH])
        self.assertFalse([url for url in self.upstream.urls() if "attacker" in url])

    async def test_a_damaged_queue_only_means_choosing_again(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        with self.seconds_per_request(40):
            await self.play(choose, department_minutes=1)
        next(self.archive.glob("US/**/queue.json")).write_text("{broken")
        result = await self.play(choose)
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertEqual(len(self.logged("queue_unreadable")), 1)

    async def test_files_that_are_left_out_are_listed(self) -> None:
        self.rules = {"agendas_without_minutes_after_days": 90, "leave_out": ["meeting_packet"]}
        self.offer("Agenda 5 1 2014", "Minutes 5 1 2014", "Packet 5 1 2014", "Agenda 5 8 2014")
        with mock.patch.dict(self.rules):
            await self.play(choose, mode=Mode.BACKFILL)
        self.assertEqual(set(self.asked()), {"Minutes 5 1 2014", "Agenda 5 8 2014"})
        path = next(self.archive.glob("US/**/left-out.json"))
        listed = json.loads(path.read_text())["files"].values()
        self.assertEqual({(item["label"], item["why"], item["found_on"]) for item in listed}, {
            ("Agenda 5 1 2014", "its_meeting_has_minutes", SEED),
            ("Packet 5 1 2014", "kind_left_out_for_now", SEED)})
        self.rules = {}
        with mock.patch.dict(KINDS, {"Packet": "meeting_packet"}):
            await self.play(choose)
        self.assertEqual(json.loads(path.read_text())["files"], {})
        self.assertEqual(set(self.asked()), {"Agenda 5 1 2014", "Packet 5 1 2014"})
