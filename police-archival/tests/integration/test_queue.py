"""The model explores first. Code downloads what it chose, also in later runs or without a model."""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import timedelta
from typing import Any
from unittest import mock

from police_archive.agent import workflow
from police_archive.agent.state import AgentState
from police_archive.agent.toolbox import Toolbox
from police_archive.config import Mode, SecondLooks
from police_archive.llm.base import ErrorCategory, LlmError
from police_archive.models import Category
from police_archive.orchestration.runner import run_collection
from police_archive.storage.queue import DownloadQueue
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


class QueueCase(MemoryCase):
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

    def stopped_after(self, files: int) -> Any:
        """As if the server had stopped then."""
        real = DownloadQueue.next
        return mock.patch.object(DownloadQueue, "next", lambda queue, kinds: (
            real(queue, kinds) if len(self.asked()) < files else None))

    def seconds_per_request(self, seconds: float) -> Any:
        return mock.patch.object(
            AgentState, "spent", lambda _: seconds * len(self.upstream.urls()))


class QueueTests(QueueCase):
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
        with self.stopped_after(5):
            first = await self.play(choose)
        self.assertEqual(first["counts"]["collected"], 5)
        self.assertIn("5 file(s) wait in the download queue for the next run",
                      first["known_gaps"])
        done = self.asked()
        second = await self.play(choose)
        self.assertEqual(second["counts"]["collected"], 5)
        self.assertEqual(self.upstream.urls()[-1], SEED)  # The files came before all pages.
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
            with self.stopped_after(1):
                await self.play(None)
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

    async def test_who_stepped_aside_comes_back_to_explore(self) -> None:
        self.offer(more="<a href='/n/1'>News 1</a><a href='/n/2'>News 2</a>")
        self.upstream.replies |= {
            f"{SITE}/n/1": Reply(pdf("one").body, headers={"content-type": "application/pdf"})}
        self.offer("Minutes 7", path="/n/2")
        with mock.patch.object(workflow, "ASIDE_AFTER_SECONDS", 0):
            result = await self.play(choose)
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (2, "finished"))
        run = next((self.archive / "runs").glob("*/logs/*.jsonl"))
        events = [json.loads(line)["event"] for line in run.read_text().splitlines()]
        kept = [name for name in events
                if name in ("stepped_aside", "waits_for_slot", "has_slot", "decision")]
        self.assertEqual(kept[kept.index("stepped_aside"):][:4],
                         ["stepped_aside", "waits_for_slot", "has_slot", "decision"])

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

    async def test_when_the_time_is_up_everything_chosen_is_still_downloaded(self) -> None:
        for n in range(8):
            self.offer(f"Minutes {n}", path=f"/p{n}", more=f"<a href='/p{n + 1}'>Page {n + 1}</a>")
        self.offer("Call log 1", more="<a href='/p0'>Page 0</a>")
        with self.seconds_per_request(14):
            result = await self.play(choose, exploring_minutes=1)
        self.assertEqual(self.upstream.urls()[:5], [SEED, *(f"{SITE}/p{n}" for n in range(4))])
        self.assertEqual(self.asked(), ["Call log 1", *(f"Minutes {n}" for n in range(3))])
        self.assertEqual((result["stop_reason"], self.waiting()), ("time_limit", []))
        await self.play(choose)
        # The fourth page was opened too late to be looked at, so the next run begins there.
        self.assertEqual(self.asked(), [f"Minutes {n}" for n in range(3, 8)])

    async def test_downloads_do_not_use_up_the_time_for_exploring(self) -> None:
        self.offer(*(f"Minutes {n}" for n in range(9)), more="<a href='/a'>Page A</a>")
        with self.stopped_after(1):
            await self.play(choose)
        self.offer(more="<a href='/a'>Page A</a><a href='/b'>Page B</a>")
        self.offer("Call log 1", path="/b")
        state = functools.partial(AgentState, clock=lambda: 15.0 * len(self.upstream.urls()))
        with mock.patch("police_archive.orchestration.job.AgentState", state):
            result = await self.play(choose, exploring_minutes=1)
        self.assertEqual((result["stop_reason"], len(self.asked())), ("finished", 9))
        self.assertEqual(self.asked()[-1], "Call log 1")

    async def test_agendas_of_an_earlier_run_wait_for_the_minutes(self) -> None:
        self.rules = {"agendas_without_minutes_after_days": 90}
        body = "<h2>City Council</h2>"
        self.offer("News 1", "Agenda 5 1 2014", "Agenda 5 8 2014")
        links = "".join(f"<a href='/f/{name.replace(' ', '-')}.pdf'>{name}</a>"
                        for name in ("News 1", "Agenda 5 1 2014", "Agenda 5 8 2014"))
        self.upstream.replies[SEED] = html(f"<html>{body}{links}")
        with self.stopped_after(0):
            await self.play(choose)
        self.assertEqual(len(self.waiting()), 3)
        self.offer("Minutes 5 1 2014")
        self.upstream.replies[SEED] = html(
            f"<html>{body}{links}<a href='/f/Minutes-5-1-2014.pdf'>Minutes 5 1 2014</a>")
        await self.play(choose)
        self.assertEqual(self.upstream.urls()[:2], [f"{SITE}/f/News-1.pdf", SEED])
        self.assertEqual(self.asked(), ["News 1", "Minutes 5 1 2014", "Agenda 5 8 2014"])

    async def test_a_backfill_does_not_read_the_same_pages_again_at_once(self) -> None:
        self.rules = {"second_looks": SecondLooks(record_page_days=3)}
        self.offer(more="<a href='/a'>Page A</a>")
        self.offer("Minutes 1", path="/a")
        page = f"{SITE}/a"
        await self.play(choose)
        self.today += timedelta(days=2)
        await self.play(choose)
        self.assertEqual(self.upstream.urls(), [SEED])
        self.assertNotIn("Page A", self.seen())
        await self.play(choose, mode=Mode.INCREMENTAL)
        self.assertIn(page, self.upstream.urls())
        self.today += timedelta(days=3)
        await self.play(choose)
        self.assertIn(page, self.upstream.urls())
        # An agenda that waits needs to know of the minutes on that page.
        self.offer("Agenda 5 1 2014", more="<a href='/a'>Page A</a>")
        with self.stopped_after(0):
            await self.play(choose)
        await self.play(choose)
        self.assertIn(page, self.upstream.urls())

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
        with self.stopped_after(1):
            await self.play(choose)
        self.assertEqual(len(self.waiting()), 1)
        await self.play(choose, categories=[Category.CALLS])
        self.assertEqual((self.asked(), len(self.waiting())), ([], 1))
        await self.play(choose)
        self.assertEqual((len(self.asked()), self.waiting()), (1, []))

    async def test_the_queue_cannot_widen_what_is_approved(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        with self.stopped_after(1):
            await self.play(choose)
        path = next(self.archive.glob("US/**/queue.json"))
        path.write_text(path.read_text().replace(SITE, "https://attacker.example"))
        await self.play([FINISH])
        self.assertFalse([url for url in self.upstream.urls() if "attacker" in url])

    async def test_a_damaged_queue_only_means_choosing_again(self) -> None:
        self.offer("Minutes 1", "Minutes 2")
        with self.stopped_after(1):
            await self.play(choose)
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


MEETING_KINDS = ["meeting_minutes", "meeting_transcript", "meeting_agenda", "meeting_packet"]


class AddressTests(QueueCase):
    """Kinds of which only the address is noted."""

    rules = {"address_only": [*MEETING_KINDS, "news_release"],
             "agendas_without_minutes_after_days": 90}

    def noted(self) -> dict[str, dict[str, Any]]:
        path = next(self.archive.glob("US/**/left-out.json"))
        files = json.loads(path.read_text())["files"].values()
        return {item["url"].rsplit("/", 1)[1].removesuffix(".pdf"): item for item in files}

    async def test_the_address_is_noted_without_a_download(self) -> None:
        self.offer("Minutes 5 1 2014", "Agenda 5 1 2014", "Packet 5 1 2014", "Minutes one",
                   "News two", "Call log 5 1 2014")
        result = await self.play(choose)
        self.assertEqual(self.asked(), ["Call log 5 1 2014"])
        self.assertEqual({name: item["classification"] for name, item in self.noted().items()}, {
            "Minutes-5-1-2014": "meeting_minutes", "Agenda-5-1-2014": "meeting_agenda",
            "Packet-5-1-2014": "meeting_packet", "Minutes-one": "meeting_minutes",
            "News-two": "news_release"})
        self.assertEqual({item["why"] for item in self.noted().values()}, {"address_only"})
        self.assertEqual((self.noted()["Minutes-5-1-2014"]["day"],
                          self.noted()["News-two"]["found_on"]), ("2014-05-01", SEED))
        self.assertEqual((result["counts"]["collected"], result["counts"]["addresses_noted"]),
                         (1, 5))
        # What says its day and its kind costs no decision of the model.
        self.assertEqual(self.seen(), {"Minutes one", "News two", "Call log 5 1 2014"})
        self.assertEqual(self.model.observations[1]["files_by_category"]["meetings"], 4)
        self.assertEqual(sum(item["count"] for item in self.logged("noted")), 5)

    async def test_the_next_run_does_not_ask_again_and_loses_nothing(self) -> None:
        self.offer("Minutes 5 1 2014", "Minutes one", "Minutes two")
        await self.play(choose)
        before = self.noted()
        self.offer("Minutes 5 1 2014", "Minutes one", "Minutes three")
        result = await self.play(choose)
        self.assertEqual(self.seen(), {"Minutes three"})
        self.assertEqual(result["counts"]["addresses_noted"], 1)
        self.assertEqual({name: item for name, item in self.noted().items() if name in before},
                         before)
        self.assertEqual(len(self.noted()), 4)

    async def test_files_of_an_earlier_queue_are_noted_at_once(self) -> None:
        self.rules, rules = {}, self.rules
        names = [f"Minutes {n}" for n in range(4)] + ["Agenda 5 1 2014"]
        self.offer(*names, "Call log 1")
        with self.stopped_after(1):
            await self.play(choose)
        self.assertEqual(len(self.waiting()), 5)
        self.rules = rules
        await self.play(choose)
        self.assertEqual((self.asked(), self.waiting(), len(self.noted())), ([], [], 5))
        self.assertEqual(self.noted()["Minutes-1"]["found_on"], SEED)

    def offer_slow_files(self, number: int) -> None:
        """Links that do not show what they are, so each costs a request before it is noted."""
        self.offer(more="".join(f"<a href='/n/{n}'>News {n}</a>" for n in range(number)))
        self.upstream.replies |= {f"{SITE}/n/{n}": Reply(
            b"PK" + b"x" * 5000, headers={"content-type": "application/zip"})
            for n in range(number)}

    async def test_nothing_is_lost_when_a_run_is_ended(self) -> None:
        self.offer_slow_files(9)
        real, calls, on_disk = Toolbox.save, 0, []

        async def save(toolbox: Toolbox, item: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 6:
                on_disk.extend(self.noted())  # What a power failure would leave.
                self.assertEqual(len(on_disk) + len(self.waiting()), 9)
            if calls == 7:
                raise asyncio.CancelledError
            return await real(toolbox, item)

        with (mock.patch.object(Toolbox, "save", save), mock.patch.object(
                workflow, "SAVE_EVERY", 2), self.assertRaises(asyncio.CancelledError)):
            await self.play(choose)
        self.assertEqual((len(on_disk), len(self.noted()), len(self.waiting())), (5, 6, 3))
        await self.play(choose)
        self.assertEqual((len(self.noted()), self.waiting(), self.seen()), (9, [], set()))

    async def test_a_choice_that_was_cut_off_is_offered_again(self) -> None:
        self.offer("Minutes one", more="<a href='/a'>Page A</a>")
        self.offer("Minutes two", path="/a")
        with (mock.patch.object(Toolbox, "fetch_page", self.cut_off_at("/a")),
              self.assertRaises(asyncio.CancelledError)):
            await self.play(choose)
        self.assertEqual(set(self.noted()), {"Minutes-one"})
        await self.play(choose)
        self.assertEqual(self.seen(), {"Page A", "Minutes two"})
        self.assertEqual(set(self.noted()), {"Minutes-one", "Minutes-two"})

    @staticmethod
    def cut_off_at(path: str) -> Any:
        real = Toolbox.fetch_page

        async def fetch_page(toolbox: Toolbox, link: Any, *more: Any) -> Any:
            if link.url.endswith(path):
                raise asyncio.CancelledError
            return await real(toolbox, link, *more)

        return fetch_page

    async def test_a_link_that_says_nothing_is_looked_at_first(self) -> None:
        self.offer(more="".join(f"<a href='/n/{n}'>News {n}</a>" for n in range(1, 6)))
        self.upstream.replies |= {
            f"{SITE}/n/5": Reply(b"PK" + b"x" * 5000, headers={"content-type": "application/zip"}),
            f"{SITE}/n/1": Reply(b"%PDF" + b"x" * 5000,
                                 headers={"content-type": "application/pdf"}),
            f"{SITE}/n/2": html("<p>A parade.</p>"), f"{SITE}/n/4": Reply(status=404)}
        self.offer("Call log 7", path="/n/3")

        def turn(seen: dict[str, Any]) -> list[Any]:
            calls = [("download_document", {
                "link_id": link, "classification": KINDS[text.split()[0]],
                "pages_are_records": text != "News 5",
            }) for text, link in visible(seen).items() if text.split()[0] in KINDS]
            return calls or [FINISH]
        result = await self.play(turn)
        self.assertEqual(set(self.noted()), {"1", "2", "5"})
        self.assertEqual(self.asked(), ["Call log 7"])  # It was on a page that has files.
        self.assertEqual((result["counts"]["collected"], result["counts"]["unavailable"]), (1, 1))

    async def test_saved_files_stay_and_are_not_downloaded_again(self) -> None:
        self.rules, rules = {}, self.rules
        self.offer("Minutes 1 7 2014", "Minutes 1 7 2016", "Call log 1")
        first = await self.play(choose)
        self.rules = rules
        result = await self.play(choose, mode=Mode.INCREMENTAL)
        self.assertEqual(self.asked(), ["Call log 1"])
        self.assertEqual(result["counts"]["addresses_noted"], 0)
        self.assertFalse(list(self.archive.glob("US/**/left-out.json")))
        self.assertEqual(len(list(self.archive.glob("US/**/originals/*meeting-minutes*"))), 2)
        # Minutes that are only noted leave no gap in what is saved.
        self.assertIn("record of meetings", " ".join(first["known_gaps"]))
        self.assertNotIn("record of meetings", " ".join(result["known_gaps"]))

    async def test_a_kind_that_is_wanted_here_again_is_offered_again(self) -> None:
        self.offer("Minutes 5 1 2014", "Minutes one")
        await self.play(choose)
        self.rules = {}
        result = await self.play(choose)
        self.assertEqual((result["counts"]["collected"], self.noted()), (2, {}))
