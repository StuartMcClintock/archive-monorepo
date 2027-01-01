"""Hosts that nobody named one by one: what the rules open, and what stays closed."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.config import Configuration
from tests.integration import test_queue
from tests.integration.test_memory import FINISH, SEED, SITE, MemoryCase, visible
from tests.integration.test_queue import choose
from tests.support.fakes import Reply, html, pdf

TOWN, OTHER = "https://gammaton.meetings.example", "https://betatown.meetings.example"
DOCS, FILES = "https://docs.gammaton.example", "https://files.vendor.example"


def links(*items: tuple[str, str]) -> Reply:
    return html("".join(f"<a href='{url}'>{text}</a>" for url, text in items))


class SiteRuleCase(MemoryCase):
    rules = test_queue.AddressTests.rules
    noted = test_queue.AddressTests.noted
    hosts: dict[str, Any] = {"own_subdomains": True, "meeting_services": ["meetings.example"]}

    def make_configuration(self, **limits: Any) -> Configuration:
        found = super().make_configuration(**limits)
        found.settings = found.settings.model_copy(update=self.hosts)
        return found

    def waiting(self) -> dict[str, Any]:
        found = json.loads(next(self.archive.glob("US/**/sources.json")).read_text())
        return found["pending_domains"]

    def hosts_asked(self) -> set[str]:
        return {url.split("/")[2] for _, url, _ in self.upstream.requests}

    def listed(self) -> str:
        """What list-pending-sources prints."""
        output = io.StringIO()
        with (mock.patch.object(cli, "load_configuration", lambda *_: self.make_configuration()),
              contextlib.redirect_stdout(output)):
            cli._pending(mock.Mock(settings=Path(), config=Path()))
        return output.getvalue()


class OpenTests(SiteRuleCase):
    async def test_a_towns_own_place_at_a_service_and_its_own_subdomains(self) -> None:
        self.upstream.replies |= {
            SEED: links((f"{TOWN}/all", "Page meetings"), (f"{DOCS}/all", "Page documents")),
            f"{TOWN}/all": links((f"{TOWN}/m/1.pdf", "Minutes 5 1 2024")),
            f"{DOCS}/all": links((f"{DOCS}/c/1.pdf", "Call log 5 1 2024")),
            f"{DOCS}/c/1.pdf": pdf("calls"),
        }
        result = await self.play(choose)
        self.assertEqual(set(self.noted()), {"1"})
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertNotIn(f"{TOWN}/m/1.pdf", self.upstream.urls())
        self.assertEqual(result["pending_domains"], [])  # Nothing for a person to decide,
        self.assertTrue(self.listed().startswith("0 domain(s)"), self.listed())
        self.assertEqual(self.waiting()["gammaton.meetings.example"]["found_on"], SEED)

        # The next run opens the page again, although it found no link to it.
        self.upstream.replies[SEED] = html("<p>New design</p>")
        self.upstream.replies[f"{TOWN}/all"] = links((f"{TOWN}/m/2.pdf", "Minutes 6 1 2024"))
        self.today = self.today.replace(month=2)
        await self.play(choose)
        self.assertEqual(set(self.noted()), {"1", "2"})

    async def test_without_the_rules_all_of_it_waits(self) -> None:
        self.hosts = {"own_subdomains": False, "meeting_services": []}
        self.upstream.replies[SEED] = links((f"{TOWN}/all", "Meetings"), (f"{DOCS}/all", "More"))
        seen: list[Any] = []

        def ask(now: dict[str, Any]) -> list[Any]:
            outside = (now["current_page"] or {}).get("unapproved_external_links", [])
            seen.append([item["status"] for item in outside])
            return [("fetch_page", {"link_id": item["id"]}) for item in outside] + [
                ("request_domain_approval", {"link_id": item["id"], "reason": "minutes"})
                for item in outside if item["status"] == "unapproved_host"] or [FINISH]
        result = await self.play(ask)
        self.assertEqual(seen[0], ["unapproved_host"] * 2)
        self.assertEqual(self.hosts_asked(), {"gammaton.example"})
        self.assertEqual(len(result["pending_domains"]), 2)
        self.assertTrue(self.listed().endswith("the departments file.\n"))
        self.assertIn("2 domain(s)", self.listed())

        # Once the rules are there, what waited is opened, also if its page has no news.
        self.hosts = SiteRuleCase.hosts
        self.upstream.replies |= {SEED: html("<p>Nothing</p>"),
                                  f"{TOWN}/all": links((f"{TOWN}/m/1.pdf", "Minutes 5 1 2024"))}
        result = await self.play(choose)
        self.assertEqual(self.hosts_asked(), {
            "gammaton.example", "gammaton.meetings.example", "docs.gammaton.example"})
        self.assertEqual((set(self.noted()), result["pending_domains"]), ({"1"}, []))

        # And closed again without them.
        self.hosts = {"own_subdomains": False, "meeting_services": []}
        result = await self.play(choose)
        self.assertEqual(self.hosts_asked(), {"gammaton.example"})
        self.assertEqual(len(result["pending_domains"]), 2)

    async def test_only_the_departments_own_website_can_open_a_service(self) -> None:
        self.upstream.replies |= {
            SEED: links((f"{TOWN}/all", "Page meetings"),
                        ("https://www.meetings.example/", "Page a"),
                        ("https://gammaton.evilmeetings.example/", "Page b")),
            f"{TOWN}/all": links((f"{OTHER}/all", "Page of another town"),
                                 (f"{TOWN}/moved", "Page moved"), (f"{SITE}/home", "Page home")),
            f"{TOWN}/moved": Reply(status=302, headers={"location": f"{OTHER}/all"}),
            f"{OTHER}/all": links((f"{OTHER}/m/1.pdf", "Minutes 5 1 2024")),
        }
        result = await self.play(choose)
        self.assertEqual(self.hosts_asked(), {"gammaton.example", "gammaton.meetings.example"})
        # The redirect waits for a person. Its own page did not link to it, so no rule opens it.
        self.assertEqual([item["host"] for item in result["pending_domains"]],
                         ["betatown.meetings.example"])
        await self.play(choose)
        self.assertNotIn("betatown.meetings.example", self.hosts_asked())

    async def test_a_link_seen_first_where_it_could_not_be_opened(self) -> None:
        self.upstream.replies |= {
            SEED: links((f"{TOWN}/all", "Page meetings"), ("/late", "Page z")),
            f"{TOWN}/all": links((f"{OTHER}/all", "Page of a joint board")),
            f"{SITE}/late": links((f"{OTHER}/all", "Page of a joint board")),
            f"{OTHER}/all": links((f"{OTHER}/m/1.pdf", "Minutes 5 1 2024")),
        }
        await self.play(choose)
        self.assertEqual(self.upstream.urls(),
                         [SEED, f"{TOWN}/all", f"{SITE}/late", f"{OTHER}/all"])
        self.assertEqual(set(self.noted()), {"1"})

    async def test_a_page_that_moved_to_a_service(self) -> None:
        self.upstream.replies |= {
            SEED: links(("/meetings", "Page meetings")),
            f"{SITE}/meetings": Reply(status=302, headers={"location": f"{TOWN}/all"}),
            f"{TOWN}/all": links((f"{TOWN}/m/1.pdf", "Minutes 5 1 2024")),
        }
        result = await self.play(choose)
        self.assertEqual((set(self.noted()), result["pending_domains"]), ({"1"}, []))
        await self.play(choose)
        self.assertEqual(self.upstream.urls(), [SEED, f"{TOWN}/all"])  # Straight to the new one.


    async def test_a_town_may_have_several_hosts_at_a_service(self) -> None:
        portal = "https://gammaton.portal.meetings.example"
        self.upstream.replies |= {
            SEED: links((f"{TOWN}/home", "Page meetings")),
            f"{TOWN}/home": Reply(status=302, headers={"location": f"{portal}/"}),
            f"{portal}/": links((f"{portal}/event/1", "Page event"),
                                ("https://gammaton.api.meetings.example/n/1", "News 1")),
            f"{portal}/event/1": links((f"{portal}/m/1.pdf", "Minutes 5 1 2024")),
            "https://gammaton.api.meetings.example/n/1": Reply(
                b"%PDF" + b"x" * 5000, headers={"content-type": "application/pdf"}),
        }
        result = await self.play(choose)
        self.assertEqual((set(self.noted()), result["pending_domains"]), ({"1"}, []))
        self.assertEqual(len(self.urls_noted()), 2)

    def urls_noted(self) -> set[str]:
        path = next(self.archive.glob("US/**/left-out.json"))
        return {item["url"] for item in json.loads(path.read_text())["files"].values()}


class OutsideFileTests(SiteRuleCase):
    async def test_only_the_address_of_a_file_elsewhere_is_noted(self) -> None:
        self.upstream.replies[SEED] = links(
            (f"{FILES}/a.pdf", "Minutes 5 1 2024"), (f"{FILES}/b.pdf", "News of May"),
            (f"{FILES}/c.pdf", "Call log 5 1 2024"), (f"{FILES}/page", "Page elsewhere"),
            ("https://web.archive.org/web/2020/https://a.example/d.pdf", "Minutes 5 1 2020"),
            (f"{FILES}/e.pdf?se=2027-01-02&sig=abc", "Minutes 6 1 2024"))  # It expires.
        result = await self.play(choose)
        self.assertEqual(self.hosts_asked(), {"gammaton.example"})  # Nothing was asked of them.
        self.assertEqual({key: item["found_on"] for key, item in self.noted().items()},
                         {"a": SEED, "b": SEED})
        # What would be saved here waits for a person.
        self.assertEqual([item["example_url"] for item in result["pending_domains"]],
                         [f"{FILES}/c.pdf"])
        self.assertEqual(result["counts"].get("collected", 0), 0)
        shown = {link["text"]: link for turn in self.model.observations
                 for link in (turn["current_page"] or {"links": []})["links"]}
        self.assertEqual(shown["News of May"]["outside_host"], "files.vendor.example")

        await self.play(choose)
        self.assertEqual(self.seen() & {"Minutes 5 1 2024", "News of May"}, set())

    async def test_the_model_can_do_nothing_else_with_it(self) -> None:
        self.upstream.replies[SEED] = links((f"{FILES}/b.pdf", "News of May"))
        calls = [("fetch_page", {}), ("check_archive", {}), ("register_source", {})]

        def turn(seen: dict[str, Any]) -> list[Any]:
            link = visible(seen).get("News of May")
            return [(name, {"link_id": link}) for name, _ in calls] if link and (
                len(self.model.observations) == 1) else [FINISH]
        await self.play(turn)
        self.assertEqual([item["code"] for item in self.logged("tool")][:3],
                         ["host_not_approved"] * 3)
        self.assertEqual(self.hosts_asked(), {"gammaton.example"})

    async def test_many_of_them_are_all_offered(self) -> None:
        self.upstream.replies[SEED] = links(
            *((f"{FILES}/{n}.pdf", f"News {n}") for n in range(50)))

        def turn(seen: dict[str, Any]) -> list[Any]:
            found = ", ".join(visible(seen).values())
            return [("download_series", {
                "links": found, "classification": "news_release"})] if found else [FINISH]
        await self.play(turn)
        self.assertEqual(len(self.noted()), 50)

    async def test_an_own_address_that_leads_to_a_file_elsewhere(self) -> None:
        self.upstream.replies |= {
            SEED: links(("/view/1", "News 1"), ("/view/2", "News 2")),
            f"{SITE}/view/1": Reply(status=302, headers={"location": f"{FILES}/b.pdf"}),
            f"{SITE}/view/2": Reply(status=302, headers={"location": f"{FILES}/login"}),
        }
        result = await self.play(choose)
        self.assertEqual(set(self.noted()), {"1"})
        self.assertEqual([item["host"] for item in result["pending_domains"]],
                         ["files.vendor.example"])
        self.assertEqual(self.hosts_asked(), {"gammaton.example"})

    async def test_without_kinds_that_are_only_noted_nothing_changes(self) -> None:
        self.rules = {}
        self.upstream.replies[SEED] = links((f"{FILES}/a.pdf", "Minutes 5 1 2024"))
        await self.play(choose)
        self.assertEqual(self.seen(), set())
        outside = self.model.observations[0]["current_page"]["unapproved_external_links"]
        self.assertEqual([item["status"] for item in outside], ["unapproved_host"])
