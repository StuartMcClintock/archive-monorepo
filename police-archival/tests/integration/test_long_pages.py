"""Websites with more links than one observation holds. The first live run got stuck on them."""

from __future__ import annotations

import json
from typing import Any

from police_archive.config import Mode
from police_archive.models import Category
from police_archive.orchestration.runner import run_collection
from tests.support.fakes import GAMMATON, OfflineCase, Reply, ScriptedModel, html, pdf

SITE = "https://gammaton.example"
SEED = f"{SITE}/pd/dispatch"
MENU = "<html>" + "".join(f"<a href='/menu/{n}'>Department {n}</a>" for n in range(150))


class LongPageTests(OfflineCase):
    departments = [GAMMATON]

    async def play(self, turn: Any, turns: int = 200, **limits: Any) -> dict[str, Any]:
        self.configuration = self.make_configuration(**limits)
        self.model = ScriptedModel([turn] * turns)
        summary = await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL,
            self.dependencies(), no_limits=not limits,
        )
        return summary["departments"]["gammaton-pd"]

    def texts(self) -> list[list[str]]:
        return [
            [link["text"] for link in (seen["current_page"] or {"links": []})["links"]]
            for seen in self.model.observations
        ]

    def minutes(self, count: int) -> None:
        links = "".join(f"<a href='/m/{n}.pdf'>Minutes {n}</a>" for n in range(count))
        self.upstream.replies[SEED] = html(f"{MENU}<h2>Meetings</h2>{links}")
        for n in range(count):
            self.upstream.replies[f"{SITE}/m/{n}.pdf"] = pdf(f"minutes {n}")

    async def test_all_links_of_a_long_page_are_offered_and_saved(self) -> None:
        self.minutes(400)

        def save(seen: dict[str, Any]) -> list[Any]:
            links = (seen["current_page"] or {"links": []})["links"]
            ids = ", ".join(link["id"] for link in links if "Minutes" in link["text"])
            if not ids:
                return [("finish_collection", {"summary": "done"})]
            return [("download_series", {"links": ids, "classification": "meeting_minutes"})]

        result = await self.play(save)
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (400, "finished"))
        self.assertLessEqual(len(self.model.observations), 9)  # 60 at a time, without detours.
        self.assertEqual(self.model.observations[0]["current_page"]["links_left_after_these"], 490)

    async def test_a_model_that_only_flips_between_pages_still_sees_everything(self) -> None:
        """This is what ended all departments of the first live run as stalled."""
        self.minutes(200)
        other = "".join(f"<a href='/n/{n}'>Item {n}</a>" for n in range(130))
        self.upstream.replies[f"{SITE}/menu/7"] = html(f"{MENU}<h2>Other</h2>{other}")
        opened: list[bool] = []

        def flip(seen: dict[str, Any]) -> list[Any]:
            if not opened:
                opened.append(True)
                links = {link["text"]: link["id"] for link in seen["current_page"]["links"]}
                if "Department 7" not in links:
                    opened.clear()
                    return [("list_links", {"page_id": "P1"})]
                return [("fetch_page", {"link_id": links["Department 7"]})]
            page = "P1" if seen["current_page"]["id"] == "P2" else "P2"
            return [("list_links", {"page_id": page}), ("list_links", {"page_id": "P1"})]

        result = await self.play(flip)
        self.assertEqual(result["stop_reason"], "stalled")
        seen = [text for window in self.texts() for text in window]
        for name, count in (("Minutes", 200), ("Item", 130), ("Department", 149)):
            self.assertGreaterEqual(len({t for t in seen if t.startswith(name)}), count, name)
        self.assertLessEqual(len(self.model.observations), 25)

    async def test_a_list_of_years_is_not_forgotten_after_a_part_of_it(self) -> None:
        years = [f"FY {number}" for number in range(1, 31)]
        self.upstream.replies[SEED] = html(MENU + "<h2>Call logs by year</h2>" + "".join(
            f"<a href='/y/{number}'>{year}</a>" for number, year in enumerate(years)))
        for number, _ in enumerate(years):
            self.upstream.replies[f"{SITE}/y/{number}"] = html(
                f"{MENU}<h2>Files</h2><a href='/f/{number}.pdf'>Call log {number}</a>")
            self.upstream.replies[f"{SITE}/f/{number}.pdf"] = pdf(f"calls {number}")

        def few(seen: dict[str, Any]) -> list[Any]:
            links = (seen["current_page"] or {"links": []})["links"]
            files = [("download_document", {"link_id": link["id"],
                                            "classification": "calls_for_service_log"})
                     for link in links if link["text"].startswith("Call log")]
            pages = [("fetch_page", {"link_id": link["id"]})
                     for link in links if link["text"].startswith("FY")][:3]
            return files + pages  # Only three years per turn, and never list_links.

        result = await self.play(few)
        self.assertEqual(result["counts"]["collected"], 30)
        names = {text for window in self.texts() for text in window}
        self.assertLessEqual(set(years), names)

    async def test_records_below_a_dull_name_are_found_beside_a_flood_of_agendas(self) -> None:
        """Dallas County, Iowa: the daily call lists are at Sheriff > Resources > Daily News
        Report. The collector lost sight of "Resources" while it saved the agendas."""
        agendas = "".join(f"<a href='/a/{n}.pdf'>Board agenda {n}</a>" for n in range(300))
        pages = {
            SEED: f"{MENU}<a href='/agendas'>Agendas</a><a href='/so'>Sheriff</a>",
            f"{SITE}/agendas": f"{MENU}<h2>Agendas</h2>{agendas}",
            f"{SITE}/so": f"<title>Sheriff's Office</title>{MENU}<a href='/x'>Resources</a>",
            f"{SITE}/x": f"<title>Resources</title>{MENU}<a href='/news'>Daily News Report</a>",
            f"{SITE}/news": f"{MENU}<a href='/calls.pdf'>Daily Calls For Service</a>",
        }
        self.upstream.replies |= {url: html(text) for url, text in pages.items()}
        self.upstream.replies[f"{SITE}/calls.pdf"] = pdf("calls")
        for n in range(300):
            self.upstream.replies[f"{SITE}/a/{n}.pdf"] = pdf(f"agenda {n}")
        way = {"Agendas", "Sheriff", "Resources", "Daily News Report"}

        def act(seen: dict[str, Any]) -> list[Any]:
            here = (seen["current_page"] or {"links": []})["links"]
            calls: list[Any] = []
            for link in {item["id"]: item for item in [
                *here, *seen["promising_links_on_other_pages"]]}.values():
                if link["text"] in way:
                    calls.append(("fetch_page", {"link_id": link["id"]}))
                elif "Calls" in link["text"]:
                    calls.append(("download_document", {
                        "link_id": link["id"], "classification": "calls_for_service_log"}))
            ids = ", ".join(link["id"] for link in here if "agenda" in link["text"])
            if ids:
                calls.append(("download_series",
                              {"links": ids, "classification": "meeting_agenda"}))
            return calls or [("finish_collection", {"summary": "done"})]

        result = await self.play(act)
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]),
                         (301, "finished"))
        self.assertLessEqual(len(self.model.observations), 12)

    async def test_likely_records_that_were_passed_over_are_decided_before_the_end(self) -> None:
        self.minutes(130)
        turns = 0

        def hasty(seen: dict[str, Any]) -> list[Any]:
            nonlocal turns
            turns += 1
            finish = ("finish_collection", {"summary": "done"})
            left = seen.get("decide_before_you_finish")
            if not left:
                return [finish]
            ids = [link["id"] for link in left["links_passed_over"]]
            if turns == 2:
                return [("download_series", {"links": ", ".join(ids),
                                             "classification": "meeting_minutes"}), finish]
            if turns == 3:
                return [("skip_links", {"links": f"{ids[0]}-{ids[-1]}",
                                        "why": "of_another_place"}), finish]
            return [finish]  # It does not have to give a reason.

        result = await self.play(hasty)
        self.assertEqual((result["counts"]["collected"], result["stop_reason"]), (60, "finished"))
        asked = [seen.get("decide_before_you_finish") for seen in self.model.observations]
        self.assertEqual([item and len(item["links_passed_over"]) for item in asked],
                         [None, 60, 60, 10])
        self.assertEqual(self.model.observations[1]["results_of_last_turn"][0]["result"],
                         "not_yet:decide_on_the_links_that_were_passed_over")
        self.assertEqual(self.model.observations[3]["results_of_last_turn"][0]["result"],
                         "60 skipped:of_another_place")
        log = next(self.archive.glob("runs/*/logs/gammaton-pd.jsonl")).read_text().splitlines()
        skipped = [event for line in log if (event := json.loads(line))["event"] == "skipped"]
        self.assertEqual({event["reason"] for event in skipped}, {"of_another_place"})
        self.assertEqual({event["url"] for event in skipped},
                         {f"{SITE}/m/{n}.pdf" for n in range(60, 120)})
        # What was skipped on purpose is no gap. What was only ignored is.
        self.assertEqual(result["counts"]["relevant_discovered"], 70)

    async def test_links_stay_in_view_until_the_model_asks_for_more(self) -> None:
        links = "".join(f"<a href='/s/{n}'>Topic {n}</a>" for n in range(100))
        self.upstream.replies[SEED] = html(links)
        self.upstream.replies[f"{SITE}/s/0"] = html("<a href='/s/0/a'>Below</a>")

        def go(name: str, **arguments: Any) -> Any:
            return [(name, arguments)]

        self.configuration = self.make_configuration()
        self.model = ScriptedModel([
            lambda seen: go("register_source", link_id=seen["current_page"]["own_link"]),
            lambda seen: go("fetch_page", link_id=seen["current_page"]["links"][0]["id"]),
            go("list_links", page_id="P1"),  # Back, still busy there.
            go("list_links", page_id="P1"),  # The rest.
        ])
        await run_collection(self.configuration, self.configuration.departments, Mode.BACKFILL,
                             self.dependencies())
        views = self.texts()
        self.assertEqual(views[0], views[1])
        self.assertEqual(views[2], ["Below"])
        self.assertEqual(views[3], [*views[0][1:], "Topic 60"])
        self.assertEqual(views[4], [f"Topic {n}" for n in range(61, 100)])

    async def test_large_files_come_last_and_only_if_storage_is_left(self) -> None:
        big, small = pdf("big" + "x" * 3_000), pdf("small")
        self.upstream.replies |= {
            SEED: html("<html><a href='/big.pdf'>Call log 1</a><a href='/huge.pdf'>Call log 2</a>"
                       "<a href='/small.pdf'>Call log 3</a>"),
            f"{SITE}/big.pdf": big, f"{SITE}/small.pdf": small,
            f"{SITE}/huge.pdf": pdf("huge" + "x" * 9_000),
        }

        def save(seen: dict[str, Any]) -> list[Any]:
            links = (seen["current_page"] or {"links": []})["links"]
            if not links or len(self.model.observations) > 1:
                return [("finish_collection", {"summary": "done"})]
            ids = ", ".join(link["id"] for link in links)
            return [("download_series", {"links": ids, "classification": "dispatch_log"})]

        sizes = {"max_download_bytes": 2_000, "max_large_file_bytes": 6_000}
        result = await self.play(save, **sizes)
        self.assertEqual(
            self.model.observations[1]["results_of_last_turn"][0]["result"],
            "2 too_large_for_now:tried_again_at_the_end, 1 collected:new_document",
        )
        entries = [json.loads(line) for path in self.archive.glob("US/*/*/*/manifest.jsonl")
                   for line in path.read_text().splitlines()]
        self.assertEqual([entry["source_url"].rsplit("/", 1)[-1] for entry in entries],
                         ["small.pdf", "big.pdf"])
        self.assertEqual((result["counts"]["collected"], result["counts"]["failed"]), (2, 1))
        self.assertEqual(result["stop_reason"], "finished")

        self.upstream.replies[f"{SITE}/small.pdf"] = Reply(
            pdf("another").body, headers={"content-type": "application/pdf"})
        for path in self.archive.glob("US"):
            path.rename(self.tmp / "aside")
        result = await self.play(save, **sizes, max_department_bytes=3_000)
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertEqual(result["stop_reason"], "department_storage_limit")

    async def test_wanted_categories_decide_what_comes_first(self) -> None:
        self.upstream.replies[SEED] = html(
            f"{MENU}<h2>x</h2><a href='/a'>Minutes</a><a href='/b'>Dispatch log</a>")
        self.configuration = self.make_configuration()
        self.model = ScriptedModel([])
        await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL,
            self.dependencies(), categories=[Category.CALLS],
        )
        self.assertEqual(self.texts()[0][0], "Dispatch log")
