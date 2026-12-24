"""The finder and the lookup service against an in-memory internet."""

from __future__ import annotations

import gzip
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from police_archive.config import ConfigError
from police_archive.finder.client import LookupClient
from police_archive.finder.models import Agency, FinderResults
from police_archive.finder.places import names_place, names_state
from police_archive.finder.runner import load_agencies, run_finder, tried_before
from police_archive.llm.session import RunModel
from police_archive.fetch.client import FetchError
from police_archive.lookup.providers import PROVIDERS
from police_archive.lookup.service import LookupCore, create_app
from police_archive.network.throttle import HostThrottle
from tests.support.fakes import FakeUpstream, OfflineCase, Reply, ScriptedModel, html, no_sleep

KEY = "synthetic-search-key"
KEYS = {"brave": KEY, "tavily": "synthetic-tavily-key"}
SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
TAVILY_URL = "https://api.tavily.com/search"
SITE = "https://www.deltaville.example"
AGENCY = Agency(ori="TX0000001", name="Deltaville Police Department", type="City",
                place="DELTAVILLE", counties="LAMAR", state="TX")
SECOND = AGENCY.model_copy(update={"ori": "TX0000002", "name": "Epsilon Police Department"})
SEARCH = ("search_web", {"query": "Deltaville police Texas"})
PROPOSE = ("propose_website", {"result_id": "R1", "basis": "City website"})


class Internet(FakeUpstream):
    """Answers searches with a fixed list."""

    def __init__(self, *addresses: str) -> None:
        super().__init__()
        self.answer = Reply(json.dumps({"web": {"results": [
            {"url": url, "title": f"Result {url}", "description": "x"} for url in addresses
        ]}}).encode())

    def open(self, method: str, url: str, *arguments: Any, **options: Any) -> Any:
        if url.startswith(SEARCH_URL):
            self.replies[url] = self.answer
        elif url == TAVILY_URL and self.answer.status == 200:
            items = json.loads(self.answer.body)["web"]["results"]
            self.replies[url] = Reply(json.dumps({"results": [
                {"url": i["url"], "title": i["title"], "content": "y", "score": 1} for i in items
            ]}).encode())
        elif url == TAVILY_URL:
            self.replies[url] = self.answer
        return super().open(method, url, *arguments, **options)

    def searches(self) -> list[str]:
        return [parse_qs(urlsplit(url).query)["q"][0] for url in self.urls()
                if url.startswith(SEARCH_URL)]


class FinderTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        self.internet = Internet(f"{SITE}/police?id=1", "https://other.example/",
                                 "http://10.0.0.1/", "ftp://files.example/")
        self.internet.replies[f"{SITE}/police?id=1"] = html(
            "<title>City of Deltaville</title><p>12 Main, Deltaville, TX 75460</p>")
        self.settings = self.configuration.settings
        self.keys = {"brave": KEY}
        self.search = "auto"

    def lookup(self) -> LookupClient:
        core = LookupCore(self.settings, self.keys, self.internet, HostThrottle(sleep=no_sleep))
        transport = httpx.ASGITransport(create_app(core))
        return LookupClient(httpx.AsyncClient(transport=transport, base_url="http://lookup:8084"))

    async def find(self, *turns: Any, agencies: tuple[Agency, ...] = (AGENCY,)) -> FinderResults:
        self.model = ScriptedModel(turns)
        self.lookup_client = self.lookup()
        provider = await self.lookup_client.check(self.search)
        self.path, results = await run_finder(
            self.settings, list(agencies), self.lookup_client,
            RunModel(self.model, self.llm, sleep=no_sleep), self.tmp / "results", sleep=no_sleep,
            search=provider)
        return results

    def results(self, turn: int = -1) -> list[str]:
        return [r["result"] for r in self.model.observations[turn]["results_of_last_turn"]]

    async def test_a_proposal_with_evidence(self) -> None:
        results = await self.find([SEARCH], [("open_result", {"result_id": "R1"})], [PROPOSE])
        (proposal,) = results.proposals
        self.assertEqual((proposal.url, proposal.evidence_url),
                         (f"{SITE}/", f"{SITE}/police?id=1"))
        self.assertTrue(proposal.names_place and proposal.names_state)
        self.assertEqual(json.loads(self.path.read_text()), results.model_dump(mode="json"))
        self.assertEqual(tried_before(self.path.parent), {"TX0000001"})
        # The two addresses that no website may have were never offered.
        self.assertEqual(len(self.model.observations[1]["results"]), 2)
        self.assertEqual(self.internet.searches(), ["Deltaville police Texas"])
        for _, url, headers in self.internet.requests:
            self.assertEqual("X-Subscription-Token" in headers, url.startswith(SEARCH_URL), url)
        self.assertNotIn(KEY, json.dumps(self.model.observations) + self.path.read_text())

    async def test_the_same_result_from_either_search(self) -> None:
        self.keys, found = KEYS, []
        for self.search in PROVIDERS:
            self.internet.requests.clear()
            self.internet.bodies.clear()
            results = await self.find([SEARCH], [("open_result", {"result_id": "R1"})], [PROPOSE])
            self.assertEqual(results.search, self.search)
            found.append(results.proposals)
            sent = json.dumps(self.internet.requests)
            for name, key in KEYS.items():  # Each key goes only to its own provider.
                self.assertEqual(sent.count(key), int(name == self.search))
        self.assertEqual(found[0], found[1])
        method, url, headers = self.internet.requests[0]
        self.assertEqual((method, url), ("POST", TAVILY_URL))
        self.assertEqual(headers["Authorization"], f"Bearer {KEYS['tavily']}")
        body = json.loads(self.internet.bodies[0] or b"")
        self.assertEqual(body["query"], "Deltaville police Texas")
        # Anything but this costs two credits for each search.
        self.assertEqual((body["search_depth"], body["auto_parameters"]), ("basic", False))

    async def test_which_search_is_used(self) -> None:
        brave, tavily = {"brave": KEY}, {"tavily": KEYS["tavily"]}
        for keys, wanted, expected in (
            (brave, "auto", "brave"), (tavily, "auto", "tavily"), (KEYS, "auto", "brave"),
            (KEYS, "tavily", "tavily"), (brave, "tavily", None), (tavily, "brave", None),
        ):
            self.keys = keys
            with self.subTest(keys=list(keys), wanted=wanted):
                if expected:
                    self.assertEqual(await self.lookup().check(wanted), expected)
                    continue
                with self.assertRaises(FetchError) as caught:
                    await self.lookup().check(wanted)
                self.assertEqual(caught.exception.code, "no_search_key")

    async def test_a_used_up_plan_stops_and_the_other_search_goes_on(self) -> None:
        self.keys, good = KEYS, self.internet.answer
        end = [("give_up", {"reason": "none"})]
        for self.search, status in (("brave", 402), ("tavily", 432), ("tavily", 433)):
            self.internet.answer = Reply(b"{}", status=status)
            results = await self.find([SEARCH], agencies=(AGENCY, SECOND))
            self.assertEqual((results.stopped_by, results.not_found), ("search_quota", []))
            used = {url.split("?")[0] for url in self.internet.urls()}
            self.assertEqual(used, {SEARCH_URL} | ({TAVILY_URL} if status > 402 else set()))
        self.internet.answer, self.search = good, "brave"
        await self.find([SEARCH], end, [SEARCH], end, agencies=(AGENCY, SECOND))
        self.assertEqual(tried_before(self.path.parent), {AGENCY.ori, SECOND.ori})

    async def test_what_the_model_cannot_do(self) -> None:
        results = await self.find(
            [SEARCH],
            [
                PROPOSE,  # Without having opened it.
                ("open_result", {"result_id": "R99"}),
                ("open_result", {"url": "https://attacker.example/"}),
                ("approve_website", {"result_id": "R1"}),
                SEARCH,
            ],
            [("give_up", {"reason": "none"})],
        )
        self.assertEqual(self.results()[:2], ["open_the_result_first", "unknown_result_id"])
        self.assertTrue(self.results()[2].startswith("invalid arguments"))
        self.assertEqual(self.results()[3:], ["unknown tool", "already_searched"])
        self.assertEqual((results.proposals, results.not_found[0].reason), ([], "none"))
        self.assertFalse(any("attacker" in url for url in self.internet.urls()))

    async def test_a_rejected_website_is_not_offered_again(self) -> None:
        agency = AGENCY.model_copy(update={"rejected_hosts": ["deltaville.example"]})
        await self.find([SEARCH], agencies=(agency,))
        urls = [item["url"] for item in self.model.observations[1]["results"]]
        self.assertEqual(urls, ["https://other.example/"])

    async def test_a_refused_search_stops_the_batch_and_settles_nothing(self) -> None:
        self.internet.answer = Reply(b"{}", status=401)
        results = await self.find([SEARCH], agencies=(AGENCY, SECOND))
        self.assertEqual(results.stopped_by, "search_key_refused")
        self.assertEqual((results.not_found, len(self.model.observations)), ([], 1))
        self.assertEqual(tried_before(self.path.parent), set())

    async def test_a_failing_search_does_not_count_as_not_found(self) -> None:
        self.internet.answer = Reply(status=500)
        results = await self.find([SEARCH], [("give_up", {"reason": "nothing"})])
        self.assertEqual((results.not_found, results.stopped_by), ([], None))

    async def test_the_search_ceiling_holds_across_agencies(self) -> None:
        finder = self.settings.finder.model_copy(update={"search_ceiling": 1})
        self.settings = self.settings.model_copy(update={"finder": finder})
        end = [("give_up", {"reason": "none"})]
        results = await self.find([SEARCH], end, [SEARCH], agencies=(AGENCY, SECOND))
        self.assertEqual((len(results.not_found), results.stopped_by), (1, "search_ceiling"))
        self.assertEqual(len(self.internet.searches()), 1)

    async def test_the_service_opens_only_its_own_results(self) -> None:
        client = self.lookup()
        for body in ({"result": "R1"}, {"result": f"{SITE}/"}, {"url": f"{SITE}/"}):
            answer = await client._client.post("/v1/open", json=body)
            self.assertIn(answer.json()["code"], ("unknown_result", "bad_request"))
        self.assertEqual(self.internet.requests, [])

    async def test_robots_redirects_and_compression(self) -> None:
        self.internet.replies |= {
            f"{SITE}/police?id=1": Reply(status=301, headers={"location": "http://new.example/a"}),
            "https://new.example/a": Reply(gzip.compress(b"<title>Deltaville</title>"), headers={
                "content-type": "text/html", "content-encoding": "gzip"}),
            "https://other.example/robots.txt": Reply(b"User-agent: *\nDisallow: /"),
        }
        await self.find([SEARCH], [("open_result", {"result_id": "R1"}),
                                   ("open_result", {"result_id": "R2"})])
        self.assertEqual(self.results(2), ["opened", "robots_disallowed"])
        self.assertEqual(self.model.observations[2]["results"][0]["page"]["title"], "Deltaville")
        self.assertNotIn("https://other.example/", self.internet.urls())

    async def test_a_compressed_page_cannot_exceed_the_limit(self) -> None:
        self.internet.replies[f"{SITE}/police?id=1"] = Reply(
            gzip.compress(b"a" * 20_000_000),
            headers={"content-type": "text/html", "content-encoding": "gzip"})
        await self.find([SEARCH], [("open_result", {"result_id": "R1"})])
        self.assertEqual(self.results(2), ["response_too_large"])

    def test_agency_lists_are_validated(self) -> None:
        path = self.tmp / "agencies.json"
        for text in ("", "{}", '{"schema_version": 1, "agencies": []}',
                     '{"schema_version": 1, "agencies": [{"ori": "../x"}]}'):
            path.write_text(text)
            with self.assertRaises(ConfigError):
                load_agencies(path)

    def test_places_and_states(self) -> None:
        self.assertTrue(names_place("Village of De Kalb", "DEKALB"))
        self.assertTrue(names_place("Saint Charles", "ST CHARLES"))
        self.assertFalse(names_place("Anything", "ST"))
        for text, state, expected in (
            ("Reno, TX", "TX", True), ("Reno, Nevada", "TX", False), ("OR 97201", "OR", True),
            ("this or that", "OR", False), ("West Virginia", "VA", False),
            ("West Virginia", "WV", True), ("Richmond, Virginia", "VA", True),
        ):
            self.assertIs(names_state(text, state), expected, text)
