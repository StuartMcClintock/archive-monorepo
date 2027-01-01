"""Several runs of one website: what later runs remember, and what they look at again."""

from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from typing import Any
from unittest import mock

from police_archive.agent import state as agent_state
from police_archive.agent.relevance import meeting_part
from police_archive.config import Mode
from police_archive.models import Category, Classification
from police_archive.orchestration.runner import run_collection
from police_archive.storage.memory import stable_url
from tests.support.fakes import GAMMATON, OfflineCase, Reply, ScriptedModel, html, pdf

SITE = "https://gammaton.example"
SEED = f"{SITE}/pd/dispatch"
FINISH = ("finish_collection", {"summary": "done"})


def visible(seen: dict[str, Any]) -> dict[str, str]:
    """Every link that the model can act on, by its text."""
    links = [*(seen["current_page"] or {"links": []})["links"],
             *seen["promising_links_on_other_pages"],
             *seen.get("decide_before_you_finish", {}).get("links_passed_over", [])]
    return {link["text"]: link["id"] for link in links}


class MemoryCase(OfflineCase):
    departments = [GAMMATON]
    rules: dict[str, Any] = {}

    def setUp(self) -> None:
        super().setUp()
        self.today = date(2026, 1, 1)
        fake = mock.Mock(wraps=date)
        fake.today = lambda: self.today
        for name in ("police_archive.orchestration.job.date", ):
            patch = mock.patch(name, fake)
            patch.start()
            self.addCleanup(patch.stop)

    async def play(self, turn: Any, mode: Mode = Mode.BACKFILL, **run: Any) -> dict[str, Any]:
        self.configuration = self.make_configuration()
        settings = self.configuration.settings
        changed = settings.run.model_copy(update=self.rules | run)
        self.configuration.settings = settings.model_copy(update={"run": changed})
        self.model = ScriptedModel([turn] * 40)
        self.upstream.requests.clear()
        summary = await run_collection(
            self.configuration, self.configuration.departments, mode,
            self.dependencies(), no_limits=True, categories=run.get("categories"),
        )
        return summary["departments"]["gammaton-pd"]

    def seen(self) -> set[str]:
        return {text for turn in self.model.observations for text in visible(turn)}

    def memory(self) -> dict[str, Any]:
        return json.loads(next(self.archive.glob("US/**/memory.json")).read_text())

    def logged(self, event: str) -> list[dict[str, Any]]:
        run = max((self.archive / "runs").iterdir(), key=lambda path: path.stat().st_mtime_ns)
        lines = (run / "logs" / "gammaton-pd.jsonl").read_text().splitlines()
        return [item for line in lines if (item := json.loads(line))["event"] == event]


def explorer(save: str = "Minutes", skip: dict[str, str] | None = None, kind: str = "") -> Any:
    """Opens all pages, saves the files with a word in their name, skips some, passes the rest."""
    def turn(seen: dict[str, Any]) -> list[Any]:
        calls: list[Any] = []
        for text, link in visible(seen).items():
            if why := (skip or {}).get(text):
                calls.append(("skip_links", {"links": link, "why": why}))
            elif text.startswith("Page"):
                calls.append(("fetch_page", {"link_id": link}))
            elif save in text:
                calls.append(("download_document", {
                    "link_id": link, "classification": kind or "meeting_minutes"}))
        return calls or [FINISH]
    return turn


class RememberTests(MemoryCase):
    def site(self, extra: str = "", dull: str = "") -> None:
        self.upstream.replies |= {
            SEED: html("<a href='/a'>Page A</a><a href='/b'>Page B</a><a href='/x'>Budget</a>"),
            f"{SITE}/a": html(f"<a href='/m/1.pdf'>Minutes 1</a>{extra}"),
            f"{SITE}/b": html(f"<a href='/w'>Weather</a>{dull}"),
            f"{SITE}/w": html("<p>Sun</p>"), f"{SITE}/x": html("<p>Money</p>"),
            **{f"{SITE}/m/{n}.pdf": pdf(f"minutes {n}") for n in range(1, 6)},
        }

    async def test_the_next_run_shows_only_what_is_new(self) -> None:
        self.site()
        first = await self.play(explorer())
        self.assertEqual((first["stop_reason"], first["counts"]["collected"]), ("finished", 1))
        self.site(extra="<a href='/m/2.pdf'>Minutes 2</a>")
        second = await self.play(explorer())
        self.assertEqual(second["counts"]["collected"], 1)
        self.assertEqual(self.seen(), {"Minutes 2"})
        # The page with records was opened by itself, the dull one was not.
        self.assertEqual(self.upstream.urls(), [SEED, f"{SITE}/a", f"{SITE}/m/2.pdf"])

    async def test_dull_pages_are_opened_again_after_growing_waits(self) -> None:
        self.site()
        await self.play(explorer())
        waits = []
        for _ in range(500):
            self.today += timedelta(days=5)
            if len(waits) < 5:
                before = self.memory()["pages"][f"{SITE}/b"]["opened_on"]
                if (self.today - date.fromisoformat(before)).days in (30, 60, 120, 240, 365):
                    await self.play(explorer())
                    if f"{SITE}/b" in self.upstream.urls():
                        waits.append((self.today - date.fromisoformat(before)).days)
        self.assertEqual(waits, [30, 60, 120, 240, 365])
        self.site(dull="<a href='/m/5.pdf'>Minutes 5</a>")
        self.today += timedelta(days=365)
        result = await self.play(explorer())
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertEqual(len(self.logged("second_look_was_right")), 1)
        page = self.memory()["pages"][f"{SITE}/b"]
        self.assertEqual((page["wait_days"], page["records"]), (30, True))

    async def test_a_skipped_link_comes_back_once_or_never_depending_on_the_reason(self) -> None:
        links = {"Notes one": "not_a_record", "Notes two": "same_record_as_another_link",
                 "Notes three": "excluded_kind_of_record"}
        self.upstream.replies |= {SEED: html("".join(
            f"<a href='/n/{n}.pdf'>{text}</a>" for n, text in enumerate(links)))}
        await self.play(explorer(skip=links))
        self.assertEqual(self.seen(), set(links))
        for days, expected in ((179, set()), (1, {"Notes one"}), (400, set())):
            self.today += timedelta(days=days)
            await self.play(explorer(skip=links))
            self.assertEqual(self.seen(), expected)

    async def test_a_page_that_an_older_version_could_not_open_is_tried_once_more(self) -> None:
        self.site()
        self.upstream.replies[f"{SITE}/b"] = Reply(status=404)
        await self.play(explorer())
        self.assertEqual(self.memory()["links"][f"{SITE}/b"]["why"], "page_not_available")
        await self.play(explorer())
        self.assertNotIn("Page B", self.seen())

        path = next(self.archive.glob("US/**/memory.json"))
        older = self.memory()
        del older["links"][f"{SITE}/b"]["fetching"]  # As the version before wrote it.
        path.write_text(json.dumps(older))
        for expected in (True, False):
            await self.play(explorer())
            self.assertEqual("Page B" in self.seen(), expected)
        self.assertEqual(self.memory()["links"][f"{SITE}/b"].get("times", 1), 1)
        self.today += timedelta(days=180)  # The second look that every such link gets is left.
        await self.play(explorer())
        self.assertIn("Page B", self.seen())

    async def test_more_categories_open_old_decisions_again_and_fewer_do_not(self) -> None:
        links = {"Notes one": "category_not_wanted", "Notes two": "of_another_place"}
        self.upstream.replies |= {SEED: html("".join(
            f"<a href='/n/{n}.pdf'>{text}</a>" for n, text in enumerate(links)))}
        few = [Category.CALLS, Category.MEETINGS]
        await self.play(explorer(skip=links), categories=few)
        await self.play(explorer(skip=links), categories=few[:1])
        self.assertEqual(self.seen(), set())
        await self.play(explorer(skip=links))
        self.assertEqual(self.seen(), {"Notes one"})

    async def test_a_run_that_was_cut_short_leaves_its_open_links_to_the_next(self) -> None:
        self.site(extra="<a href='/m/2.pdf'>Minutes 2</a><a href='/m/3.pdf'>Report 3</a>")
        self.upstream.replies[SEED] = html("<a href='/a'>Page A</a>")
        clock = [0.0]

        def slow(seen: dict[str, Any]) -> list[Any]:
            clock[0] += 40
            return explorer("none")(seen)  # Opens the pages, and has no time to decide.

        with mock.patch.object(agent_state.AgentState, "spent", lambda _: clock[0]):
            result = await self.play(slow, exploring_minutes=1)
        self.assertEqual((result["stop_reason"], result["status"]),
                         ("time_limit", "completed_with_gaps"))
        await self.play(explorer())
        self.assertLessEqual({"Minutes 1", "Minutes 2", "Report 3"}, self.seen())

    async def test_an_unreadable_memory_only_means_exploring_again(self) -> None:
        self.site()
        await self.play(explorer())
        next(self.archive.glob("US/**/memory.json")).write_text("{broken")
        result = await self.play(explorer())
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (0, "finished"))
        self.assertEqual(len(self.logged("memory_unreadable")), 1)
        self.assertIn(f"{SITE}/b", self.upstream.urls())

    async def test_files_that_were_bundled_and_removed_are_not_collected_again(self) -> None:
        self.site()
        await self.play(explorer())
        for folder in ("originals", "extracted"):
            for path in self.archive.glob(f"US/**/{folder}"):
                shutil.rmtree(path)
        self.site(extra="<a href='/m/2.pdf'>Minutes 2</a>")
        result = await self.play(explorer())
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertNotIn(f"{SITE}/m/1.pdf", self.upstream.urls())
        self.assertIsNone(result["handoff_error"])
        handoff = json.loads((self.archive / result["handoff"]).read_text())
        names = [item["path"] for item in handoff["files"] if "/originals/" in item["path"]]
        self.assertEqual(len(names), 1)
        # A recheck keeps the changed file as a new version, also without the old original.
        self.upstream.replies[f"{SITE}/m/1.pdf"] = pdf("minutes 1, corrected")
        result = await self.play(explorer(), Mode.INCREMENTAL)
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertIsNone(result["handoff_error"])

    async def test_an_address_with_the_time_of_the_visit_is_not_new(self) -> None:
        for stamp in (1798536164, 1798588201):
            self.upstream.replies |= {
                SEED: html(f"<a href='/m/1.pdf?tmstv={stamp}'>Minutes 1</a>"),
                f"{SITE}/m/1.pdf?tmstv={stamp}": pdf("minutes 1"),
            }
            result = await self.play(explorer())
        self.assertEqual((result["counts"]["collected"], result["counts"]["unchanged"]), (0, 1))
        self.assertEqual(self.upstream.urls(), [SEED])
        self.assertEqual(stable_url("https://a.b/c?id=1&tmstv=2#d"), "https://a.b/c?id=1")


class MeetingTests(MemoryCase):
    rules = {"agendas_without_minutes_after_days": 90,
             "leave_out": [Classification.MEETING_PACKET]}

    def rows(self, *rows: tuple[str, str, str]) -> None:
        self.upstream.replies |= {SEED: html("<h2>City Council</h2>" + "".join(
            f"<table><tr><td>{day}</td><td><a href='{url}'>{text}</a></td></tr></table>"
            for day, url, text in rows))}
        self.upstream.replies |= {
            f"{SITE}{url}": Reply(pdf(url).body, headers={"content-type": "application/pdf"})
            for _, url, _ in rows}

    async def saved(self) -> set[str]:
        def turn(seen: dict[str, Any]) -> list[Any]:
            return [("download_document", {"link_id": link, "classification":
                     "meeting_minutes" if "Minutes" in text else "meeting_agenda"})
                    for text, link in visible(seen).items()] or [FINISH]
        await self.play(turn)
        return {url.removeprefix(SITE) for url in self.upstream.urls()} - {"/pd/dispatch"}

    async def test_minutes_always_and_agendas_only_without_them(self) -> None:
        view = "/AgendaCenter/ViewFile"
        self.rows(
            ("May 8, 2014", f"{view}/Agenda/_05082014-379", "Planning, May 8, 2014"),
            ("May 8, 2014", f"{view}/Minutes/_05082014-379",
             "Planning Agenda, May 8, 2014. Minutes"),
            ("May 8, 2014", f"{view}/Agenda/_05082014-379?packet=true", "Packet"),
            ("June 3, 2014", f"{view}/Agenda/_06032014-380", "Planning, June 3, 2014"),
            ("July 1, 2015", "/f/a1.pdf", "Agenda 7/1/2015"),
            ("July 1, 2015", "/f/m1.pdf", "Minutes 7/1/2015"),
            ("July 8, 2015 Posted July 1, 2015", "/f/a2.pdf", "Agenda"),
        )
        self.assertEqual(await self.saved(), {
            f"{view}/Minutes/_05082014-379", f"{view}/Agenda/_06032014-380",
            "/f/m1.pdf", "/f/a2.pdf"})

    async def test_a_recent_agenda_waits_for_its_minutes(self) -> None:
        real = date.today()
        day = real - timedelta(days=20)
        self.rows((day.isoformat(), "/f/a.pdf", f"Agenda {day.isoformat()}"))
        self.assertEqual(await self.saved(), set())
        self.assertEqual(self.seen(), set())  # Without a turn of the model.
        self.rules = self.rules | {"agendas_without_minutes_after_days": 10}
        self.assertEqual(await self.saved(), {"/f/a.pdf"})

    async def test_packets_are_offered_once_they_are_wanted(self) -> None:
        self.rows(("May 8, 2014", "/f/p.pdf", "Agenda Packet May 8, 2014"))
        self.assertEqual(await self.saved(), set())
        self.assertEqual(self.seen(), set())  # Without a turn of the model.
        self.rules = self.rules | {"leave_out": []}
        self.assertEqual(await self.saved(), {"/f/p.pdf"})

    async def test_a_packet_that_only_the_model_recognized_is_remembered(self) -> None:
        self.upstream.replies |= {
            SEED: html("<a href='/f/d.pdf'>Documents</a>"), f"{SITE}/f/d.pdf": pdf("packet")}
        await self.play(explorer("Documents", kind="meeting_packet"))
        self.assertEqual(self.seen(), {"Documents"})
        await self.play(explorer("Documents", kind="meeting_packet"))
        self.assertEqual(self.seen(), set())
        self.rules = self.rules | {"leave_out": []}
        result = await self.play(explorer("Documents", kind="meeting_packet"))
        self.assertEqual(result["counts"]["collected"], 1)

    async def test_minutes_on_a_page_that_is_opened_later_count_too(self) -> None:
        self.upstream.replies |= {
            SEED: html("<h2>City Council</h2><a href='/f/a.pdf'>Agenda May 8, 2014</a>"
                       "<a href='/a'>Page A</a>"),
            f"{SITE}/a": html("<h2>City Council</h2><a href='/f/m.pdf'>Minutes May 8, 2014</a>"),
            f"{SITE}/f/m.pdf": pdf("minutes"), f"{SITE}/f/a.pdf": pdf("agenda"),
        }
        await self.play(explorer("M"))
        self.assertIn("Agenda May 8, 2014", visible(self.model.observations[0]))
        self.assertNotIn("Agenda May 8, 2014", visible(self.model.observations[1]))

    def test_which_part_of_a_meeting_a_link_is(self) -> None:
        folder = "/up/minutes-agendas-newsletters"
        for text, path, expected in (
            ("January 2, 2018", f"{folder}/VB-Minutes_2018-01-02.pdf", "minutes"),
            ("February 6, 2018", f"{folder}/VB-Agendas_2018-02-06.pdf", "agenda"),
            ("Agendas and Minutes", "/council", None),
            ("Council Agenda Packet", "/f/1.pdf", "packet"),
            ("Committee Agenda. Minutes Opens in new window",
             "/AgendaCenter/ViewFile/Minutes/_05262026-799", "minutes"),
        ):
            self.assertEqual(meeting_part(text, SITE + path), expected, text)
