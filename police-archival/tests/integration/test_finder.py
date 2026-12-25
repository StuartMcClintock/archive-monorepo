"""The finder and the lookup service against an in-memory internet."""

from __future__ import annotations

import asyncio
import gzip
import json
from collections import Counter
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from police_archive.config import ConfigError
from police_archive.finder.client import LookupClient
from police_archive.finder.models import Agency, FinderResults
from police_archive.finder.places import names_place, names_state
from police_archive.finder.runner import load_agencies, run_finder, tried_before
from police_archive.llm.base import Decision, ToolCall
from police_archive.llm.session import RunModel
from police_archive.fetch.client import FetchError
from police_archive.lookup.providers import PROVIDERS
from police_archive.lookup.service import LookupCore, create_app
from police_archive.network.throttle import HostThrottle
from tests.support.fakes import FakeUpstream, OfflineCase, Reply, ScriptedModel, html, no_sleep

KEY = "synthetic-search-key"
KEYS = {"brave": KEY} | {
    name: f"synthetic-{name}-key" for name in ("tavily", "exa", "youcom", "serper")}
SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
ADDRESSES = {
    "brave": SEARCH_URL,
    "tavily": "https://api.tavily.com/search",
    "exa": "https://api.exa.ai/search",
    "youcom": "https://ydc-index.io/v1/search",
    "serper": "https://google.serper.dev/search",
}
KEY_HEADERS = {"brave": "X-Subscription-Token", "tavily": "Authorization", "exa": "x-api-key",
               "youcom": "X-API-Key", "serper": "X-API-KEY"}
SITE = "https://www.deltaville.example"
AGENCY = Agency(ori="TX0000001", name="Deltaville Police Department", type="City",
                place="DELTAVILLE", counties="LAMAR", state="TX")
SECOND = AGENCY.model_copy(update={"ori": "TX0000002", "name": "Epsilon Police Department"})
SEARCH = ("search_web", {"query": "Deltaville police Texas"})
PROPOSE = ("propose_website", {"result_id": "R1", "basis": "City website"})

USED_UP = (
    ("brave", Reply(b"{}", status=402)),
    ("tavily", Reply(b"{}", status=433)),
    ("tavily", Reply(b"{}", status=432)),
    ("exa", Reply(b'{"tag":"NO_MORE_CREDITS"}', status=402)),
    ("youcom", Reply(b'{"detail":"Insufficient credits"}', status=402)),
    ("youcom", Reply(b'{"tag":"spend_cap_exceeded"}', status=429)),
    ("serper", Reply(b'{"message":"Not enough credits","statusCode":400}', status=400)),
)


class Internet(FakeUpstream):
    """Answers searches with a fixed list, in the form of the provider that was asked."""

    def __init__(self, *addresses: str) -> None:
        super().__init__()
        self.answer: Reply | None = None  # Instead of the list, for every provider.
        self.answers: dict[str, Reply] = {}  # The same for one provider.
        found = [(url, f"Result {url}") for url in addresses]
        self.lists: dict[str, Any] = {
            "brave": {"web": {"results": [
                {"url": u, "title": t, "description": "x"} for u, t in found]}},
            "tavily": {"results": [{"url": u, "title": t, "content": "x"} for u, t in found]},
            "exa": {"results": [{"url": u, "title": t, "highlights": ["x"]} for u, t in found]},
            "youcom": {"results": {"web": [
                {"url": u, "title": t, "description": "", "snippets": ["x"]} for u, t in found]}},
            "serper": {"organic": [{"link": u, "title": t, "snippet": "x"} for u, t in found]},
        }

    def open(self, method: str, url: str, *arguments: Any, **options: Any) -> Any:
        for name, address in ADDRESSES.items():
            if url.split("?")[0] == address:
                found = Reply(json.dumps(self.lists[name]).encode())
                self.replies[url] = self.answer or self.answers.get(name) or found
        return super().open(method, url, *arguments, **options)

    def asked(self) -> list[str]:
        """The providers, in the order of the searches."""
        names = {address: name for name, address in ADDRESSES.items()}
        return [names[url.split("?")[0]] for url in self.urls() if url.split("?")[0] in names]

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
        self.switches: list[tuple[str, ...]] = []
        self.lookup_client.on_switch = lambda *switch: self.switches.append(switch)
        await self.lookup_client.check(self.search, self.settings.finder.free_searches)
        self.path, results = await run_finder(
            self.settings, list(agencies), self.lookup_client,
            RunModel(self.model, self.llm, sleep=no_sleep), self.tmp / "results", sleep=no_sleep)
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

    async def test_the_same_result_from_every_search(self) -> None:
        self.keys, found, bodies = KEYS, [], {}
        for self.search in PROVIDERS:
            self.internet.requests.clear()
            self.internet.bodies.clear()
            results = await self.find([SEARCH], [("open_result", {"result_id": "R1"})], [PROPOSE])
            (proposal,) = results.proposals
            self.assertEqual((proposal.search, results.searches), (self.search, {self.search: 1}))
            self.assertGreater(results.tokens, 0)
            found.append((proposal.model_dump(exclude={"search"}),
                          self.model.observations[1]["results"]))
            sent = json.dumps(self.internet.requests)
            for name, key in KEYS.items():  # Each key goes only to its own provider.
                self.assertEqual(sent.count(key), int(name == self.search))
            method, url, headers = self.internet.requests[0]
            self.assertIn(KEYS[self.search], headers[KEY_HEADERS[self.search]])
            if self.search != "brave":
                self.assertEqual((method, url), ("POST", ADDRESSES[self.search]))
                bodies[self.search] = json.loads(self.internet.bodies[0] or b"")
                self.assertIn("Deltaville police Texas", bodies[self.search].values())
        self.assertTrue(all(item == found[0] for item in found), found)
        # Anything but these costs more for each search.
        self.assertEqual(bodies["tavily"]["search_depth"], "basic")
        self.assertIs(bodies["tavily"]["auto_parameters"], False)
        self.assertEqual((bodies["exa"]["type"], bodies["exa"]["numResults"]), ("lite", 10))
        self.assertNotIn("extraction", bodies["youcom"])

    async def test_which_search_is_used(self) -> None:
        free = ("tavily", "exa", "youcom", "serper")
        for having, wanted, expected in (
            (("brave",), "auto", ["brave"]), (("tavily",), "auto", ["tavily"]),
            (tuple(KEYS), "auto", ["brave"]), (tuple(KEYS), "serper", ["serper"]),
            (("brave",), "tavily", []), (tuple(KEYS), "free", list(free)),
            (("serper", "exa", "brave"), "free", ["exa", "serper"]), (("brave",), "free", []),
        ):
            self.keys = {name: KEYS[name] for name in having}
            with self.subTest(having=having, wanted=wanted):
                if expected:
                    self.assertEqual(await self.lookup().check(wanted, free), expected)
                    continue
                with self.assertRaises(FetchError) as caught:
                    await self.lookup().check(wanted, free)
                self.assertEqual(caught.exception.code, "no_search_key")

    async def test_a_used_up_plan_stops_a_run_with_one_search(self) -> None:
        self.keys = KEYS
        for self.search, reply in USED_UP:
            self.internet.requests.clear()
            self.internet.answers = {self.search: reply}
            results = await self.find([SEARCH], agencies=(AGENCY, SECOND))
            self.assertEqual((results.stopped_by, results.not_found), ("search_quota", []))
            self.assertEqual(self.internet.asked(), [self.search])
        self.internet.answers, self.search = {}, "brave"
        end = [("give_up", {"reason": "none"})]
        await self.find([SEARCH], end, [SEARCH], end, agencies=(AGENCY, SECOND))
        self.assertEqual(tried_before(self.path.parent), {AGENCY.ori, SECOND.ori})

    async def test_free_goes_on_with_the_next_search(self) -> None:
        self.keys, self.search = KEYS, "free"
        end = [("give_up", {"reason": "none"})]
        self.internet.answers = {
            "tavily": Reply(b"{}", status=432), "exa": Reply(b"{}", status=401)}
        results = await self.find([SEARCH], end, [SEARCH], end, agencies=(AGENCY, SECOND))
        self.assertEqual((results.stopped_by, len(results.not_found)), (None, 2))
        # The model was not disturbed, and the first two were not asked again.
        self.assertEqual(self.internet.asked(), ["tavily", "exa", "youcom", "youcom"])
        self.assertEqual(results.searches, {"youcom": 2})
        self.assertEqual(self.switches, [("tavily", "search_quota", "exa"),
                                         ("exa", "search_key_refused", "youcom")])

    async def parallel(self, count: int, workers: int, act: Any) -> tuple[FinderResults, int]:
        """`act` gives the calls for an observation. Also returns the most requests at once."""
        agencies = [AGENCY.model_copy(update={"ori": f"TX{n:07}", "name": f"Agency {n}"})
                    for n in range(count)]
        active = peak = 0

        class Model:
            async def decide(self, observation: str) -> Decision:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.005)
                active -= 1
                calls = [ToolCall(name=name, arguments=arguments)
                         for name, arguments in act(json.loads(observation))]
                return Decision(calls=calls, input_tokens=10, output_tokens=5)

        client = self.lookup()
        self.switches = []
        client.on_switch = lambda *switch: self.switches.append(switch)
        await client.check(self.search, self.settings.finder.free_searches)
        llm = self.llm.model_copy(update={"max_concurrency": workers})
        self.path, results = await run_finder(
            self.settings, agencies, client, RunModel(Model(), llm, sleep=no_sleep),
            self.tmp / "results", workers=workers, sleep=no_sleep)
        return results, peak

    @staticmethod
    def steps(seen: dict[str, Any]) -> list[Any]:
        """Search, open the first result, propose it."""
        if not seen["results"]:
            return [("search_web", {"query": f"{seen['agency']['name']} Texas"})]
        first = seen["results"][0]
        if first["status"] == "new":
            return [("open_result", {"result_id": first["id"]})]
        return [("propose_website", {"result_id": first["id"], "basis": seen["agency"]["name"]})]

    async def test_several_agencies_at_once(self) -> None:
        results, peak = await self.parallel(10, 4, self.steps)
        self.assertEqual(peak, 4)
        self.assertEqual({item.ori: item.basis for item in results.proposals},
                         {f"TX{n:07}": f"Agency {n}" for n in range(10)})
        self.assertEqual((len(results.proposals), results.tokens), (10, 10 * 3 * 15))
        self.assertEqual(json.loads(self.path.read_text()), results.model_dump(mode="json"))
        log = self.path.parent / "logs" / f"{results.run_id}.jsonl"
        lines = Counter(json.loads(line)["agency"] for line in log.read_text().splitlines())
        self.assertEqual(set(lines.values()), {8})  # Start, three decisions, three calls, end.
        self.assertEqual(len(lines), 10)

    async def test_several_at_once_move_on_to_the_next_search_together(self) -> None:
        self.keys, self.search = KEYS, "free"
        self.internet.answers = {"tavily": Reply(b"{}", status=432)}
        results, _ = await self.parallel(8, 4, self.steps)
        self.assertEqual(self.switches, [("tavily", "search_quota", "exa")])  # Not past exa.
        self.assertEqual((results.stopped_by, results.searches), (None, {"exa": 8}))
        self.assertEqual({item.search for item in results.proposals}, {"exa"})
        self.keys = {name: KEYS[name] for name in ("tavily", "exa")}  # The next one is the last.
        results, _ = await self.parallel(8, 4, self.steps)
        self.assertEqual((results.stopped_by, results.searches), (None, {"exa": 8}))

    async def test_a_stop_ends_all_workers_and_settles_nothing(self) -> None:
        self.internet.answer = Reply(b"{}", status=401)
        results, _ = await self.parallel(20, 4, self.steps)
        self.assertEqual(results.stopped_by, "search_key_refused")
        self.assertEqual((results.proposals, results.not_found), ([], []))
        self.assertLessEqual(len(self.internet.asked()), 4)

    async def test_free_stops_when_nothing_is_left_and_never_uses_brave(self) -> None:
        self.keys, self.search = KEYS, "free"
        self.internet.answers = {name: reply for name, reply in USED_UP if name != "brave"}
        results = await self.find([SEARCH], agencies=(AGENCY, SECOND))
        self.assertEqual((results.stopped_by, results.not_found), ("search_quota", []))
        self.assertEqual(self.internet.asked(), ["tavily", "exa", "youcom", "serper"])

    async def test_free_leaves_a_search_that_keeps_failing(self) -> None:
        self.keys, self.search = KEYS, "free"
        self.internet.answers = {"tavily": Reply(b"{}", status=400)}  # Nothing says why.
        words = [("search_web", {"query": f"Deltaville police {n}"}) for n in range(3)]
        results = await self.find(words, [("give_up", {"reason": "none"})])
        self.assertEqual(self.internet.asked(), ["tavily"] * 3 + ["exa"])
        self.assertEqual(self.switches, [("tavily", "search_failed", "exa")])
        self.assertEqual(results.searches, {"exa": 1})

    async def test_too_fast_is_not_used_up(self) -> None:
        self.keys, self.search = KEYS, "youcom"
        self.internet.answer = Reply(b'{"errors":[{"title":"Rate limit exceeded"}]}', status=429)
        results = await self.find([SEARCH], [("give_up", {"reason": "none"})])
        self.assertEqual((results.stopped_by, results.not_found), (None, []))
        self.assertGreater(len(self.internet.asked()), 1)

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

    async def test_the_search_ceiling_can_be_off(self) -> None:
        finder = self.settings.finder.model_copy(update={"search_ceiling": None})
        self.settings = self.settings.model_copy(update={"finder": finder})
        end = [("give_up", {"reason": "none"})]
        results = await self.find([SEARCH], end, [SEARCH], end, agencies=(AGENCY, SECOND))
        self.assertEqual((len(results.not_found), results.stopped_by), (2, None))
        self.assertEqual(len(self.internet.searches()), 2)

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
