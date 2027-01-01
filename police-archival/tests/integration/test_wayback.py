"""Submitting to the Wayback Machine, against a stand-in that applies its documented limits."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import io
import json
import subprocess
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from police_archive.config import ConfigError, WaybackSettings
from police_archive.models import Category, Classification
from police_archive.network.connector import UpstreamError, UpstreamResponse
from police_archive.orchestration.runner import shown_as_collecting
from police_archive.privacy.verdicts import RULES
from police_archive.wayback import submit
from police_archive.wayback.submit import (
    INDEX, SAVE, STATUS, Log, Privacy, Progress, Service, Source, Stop, Submitter, candidates,
    is_collecting,
)

KEY = "Synthetic1234567:Secret1234567890"
MEETINGS = [Category.MEETINGS]


class FakeArchive:
    """Answers by address: "" is a new copy, "had" an old one, another word is an error."""

    def __init__(self, case: WaybackTests) -> None:
        self.case = case
        self.answers: dict[str, str] = {}
        self.forms: list[dict[str, str]] = []
        self.at: list[float] = []
        self.jobs: dict[str, str] = {}
        self.since: dict[str, float] = {}
        self.refuse: list[tuple[int, dict[str, str], bytes]] = []
        self.known: dict[str, str] = {}  # The first copy of an address.
        self.looked: list[str] = []
        self.refuse_index: list[tuple[int, bytes]] = []
        self.refuse_status = 0  # How often.
        self.takes = 0.0  # Seconds until there is a result.
        self.most_active = 0

    @asynccontextmanager
    async def open(self, method: str, url: str, headers: dict[str, str], timeout: float,
                   body: bytes | None = None) -> AsyncIterator[UpstreamResponse]:
        self.case.assertNotIn("@", headers["User-Agent"])
        if method == "GET":
            self.case.assertTrue(url.startswith(INDEX + "?"))
            self.case.assertNotIn("Authorization", headers)  # The key goes only where it has to.
            status, data = self.refuse_index.pop(0) if self.refuse_index else (200, b"")
            if not data and status == 200:
                query = parse_qs(urlsplit(url).query)
                self.case.assertEqual((query["filter"], query["limit"]),
                                      (["statuscode:200"], ["1"]))
                asked = query["url"][0]
                self.looked.append(asked)
                first = self.known.get(asked)
                data = json.dumps([["timestamp"], [first]] if first else []).encode()
            async def found() -> AsyncIterator[bytes]:
                yield data
            yield UpstreamResponse(status, {}, found())
            return
        self.case.assertEqual((method, headers["Authorization"]), ("POST", f"LOW {KEY}"))
        form = {name: value[0] for name, value in parse_qs((body or b"").decode()).items()}
        status, extra, data = 200, {}, b""
        if url == SAVE:
            self.forms.append(form)
            self.at.append(self.case.time)
            if self.refuse:
                status, extra, data = self.refuse.pop(0)
                if status == 0:
                    raise UpstreamError("transport_error", "refused")
            else:
                data = json.dumps(self.submit(form["url"])).encode()
        else:
            self.case.assertEqual(url, STATUS)
            if self.refuse_status:
                self.refuse_status -= 1
                status = 502
            data = json.dumps([self.result(job) for job in form["job_ids"].split(",")]).encode()

        async def stream() -> AsyncIterator[bytes]:
            yield data
        yield UpstreamResponse(status, extra, stream())

    def submit(self, url: str) -> dict[str, Any]:
        answer = self.answers.get(url, "")
        if answer == "same":
            return {"url": url, "job_id": None,
                    "message": "The same snapshot had been made 3 hours, 5 minutes ago."}
        if answer.startswith("submit:"):
            return {"status": "error", "status_ext": f"error:{answer[7:]}", "message": "no"}
        job = f"spn2-{len(self.jobs):08}"
        self.jobs[job] = url
        self.since[job] = self.case.time
        self.most_active = max(self.most_active, len(self.jobs) - self.done())
        return {"url": url, "job_id": job}

    def done(self) -> int:
        return sum(self.case.log.last.get(url, {}).get("status", "sent") != "sent"
                   for url in self.jobs.values())

    def result(self, job: str) -> dict[str, Any]:
        answer = self.answers.get(self.jobs[job], "")
        if self.case.time - self.since[job] < self.takes:
            return {"status": "pending", "job_id": job}
        if answer in ("", "had"):
            when = self.case.now() - (timedelta(days=900) if answer else timedelta())
            return {"status": "success", "job_id": job, "timestamp": f"{when:%Y%m%d%H%M%S}",
                    "resources": ["x"] * 50}
        if answer == "pending":
            return {"status": "pending", "job_id": job}
        return {"status": "error", "job_id": job, "status_ext": f"error:{answer}"}


class WaybackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.archive = self.root / "archive"
        self.time = 0.0
        self.log = Log(self.root / "submissions.jsonl")
        self.fake = FakeArchive(self)
        self.rules = WaybackSettings(captures_per_minute=6, max_active=4)
        out = contextlib.redirect_stdout(io.StringIO())
        self.said = out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def now(self) -> datetime:
        return datetime(2026, 12, 30, 12, tzinfo=UTC) + timedelta(seconds=self.time)

    def saved(self, department: str, *files: tuple[str, str], **more: Any) -> None:
        folder = self.archive / "US/TX" / department / "2026"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "manifest.jsonl").open("a") as handle:
            for url, kind in files:
                handle.write(json.dumps({"source_url": url, "classification": kind, "size": 1000,
                                         "sha256": "a" * 64, "version": 1} | more) + "\n")

    async def submit(self, *categories: Category, since: float = 0, until: float | None = None,
                     events: dict[float, Callable[[], None]] | None = None,
                     patient: bool = False) -> Submitter:
        """With `until`, a collection runs beside it from `since` up to then."""
        coming = dict(events or {})

        async def sleep(seconds: float) -> None:
            self.time += seconds
            for when in [when for when in coming if when <= self.time]:
                coming.pop(when)()
        self.log = Log(self.log.path, now=self.now)
        kinds = {kind for kind in Classification if kind.category in (categories or MEETINGS)}
        reviewed = Privacy(reviews=self.root / "reviews")

        def listed() -> list[Any]:
            return candidates(self.archive, kinds, self.log, self.rules, reviewed)
        items = listed()
        service = Service(self.fake, KEY, "police-archive/0.1", self.rules.keep_days)
        self.told: list[dict[str, Any]] = []
        progress = Progress(self.root / "progress.json", listed, self.log)
        write = progress.write

        def written(*args: Any, **more: Any) -> None:
            write(*args, **more)
            told = json.loads((self.root / "progress.json").read_text())
            self.told.append(told | {"time": self.time})
        progress.write = written  # type: ignore[method-assign]
        submitter = Submitter(service, self.log, self.rules, sleep=sleep, now=self.now,
                              clock=lambda: self.time, progress=progress)
        source = None if until is None else Source(
            listed, lambda: since <= self.time < until, patient=patient)
        await submitter.run(items, source)
        return submitter

    def sent(self) -> list[str]:
        return [form["url"].rsplit("/", 1)[1] for form in self.fake.forms]

    def statuses(self) -> dict[str, str]:
        return {url.rsplit("/", 1)[1]: line["status"] for url, line in self.log.last.items()}

    async def test_departments_take_turns_and_nothing_is_sent_twice(self) -> None:
        for name in ("a-pd", "b-pd"):
            self.saved(name, *((f"https://{name}.example/{name[0]}{n}", "meeting_minutes")
                               for n in range(2)), ("https://x.example/log", "incident_log"))
        path = self.archive / "US/TX/b-pd/left-out.json"
        path.write_text(json.dumps({"files": {
            "1": {"url": "https://b.example/packet", "why": "kind_left_out_for_now"},
            "2": {"url": "https://b.example/agenda", "why": "its_meeting_has_minutes"},
            "3": {"url": "http://10.0.0.1/", "why": "its_meeting_has_minutes"}, "4": 5,
            "5": {"url": "https://b.example/survey", "why": "address_only",
                  "classification": "resident_survey"}}}))
        done = await self.submit()
        self.assertEqual(self.sent(), ["a0", "b0", "a1", "b1", "agenda", "packet"])
        self.assertEqual(done.counts, {"first": 6})
        self.assertEqual(self.fake.forms[0]["if_not_archived_within"], "3650d")
        self.assertEqual(self.log.last["https://b.example/packet"]["classification"],
                         "meeting_packet")
        self.fake.forms.clear()
        await self.submit()
        self.assertEqual(self.sent(), [])  # Nothing is ever submitted twice.
        self.reviewed(**{"a" * 64: "safe"})
        await self.submit(Category.CALLS, Category.RESIDENTS)
        self.assertEqual(self.sent(), ["survey", "log"])

    async def test_the_most_valuable_first_and_a_share_for_everyone(self) -> None:
        self.rules = WaybackSettings(department_round=3)
        for name, minutes in (("big-pd", 7), ("small-pd", 1)):
            self.saved(name, (f"https://{name}.example/{name[0]}-agenda", "meeting_agenda"),
                       *((f"https://{name}.example/{name[0]}{n}", "meeting_minutes")
                         for n in range(minutes)),
                       (f"https://{name}.example/{name[0]}-force", "use_of_force_record"))
        path = self.archive / "US/TX/big-pd/left-out.json"
        path.write_text(json.dumps({"files": {"1": {
            "url": "https://big-pd.example/b-only", "why": "address_only",
            "classification": "meeting_minutes"}, "2": {
            "url": "https://big-pd.example/b-force", "classification": "use_of_force_record"}}}))
        kinds = {kind for kind in Classification if kind.category in self.rules.categories}

        def order() -> list[str]:
            self.log = Log(self.log.path)
            return [item.url.rsplit("/", 1)[1]
                    for item in candidates(self.archive, kinds, self.log, self.rules)]
        whole = ["b-force", "s-force", "b-only", "s0", "b0", "s-agenda",  # Three of each.
                 "b1", "b2", "b3", "b4", "b5", "b6", "b-agenda"]
        self.assertEqual(order(), whole)
        force = candidates(self.archive, kinds, self.log, self.rules)[0]
        self.assertEqual(force.size, 1000)  # Noted and saved: the saved one says more.
        for item in candidates(self.archive, kinds, self.log, self.rules)[:3]:
            self.log.write(item, "already_there")
        self.assertEqual(order(), whole[3:])  # The big one does not get a new share.
        self.rules = WaybackSettings(order=[Classification.MEETING_AGENDA], department_round=100)
        self.assertEqual(order()[:2], ["b-agenda", "s-agenda"])

    async def test_the_limits_of_the_service_are_kept(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(30)))
        await self.submit()
        gaps = [after - before for before, after in zip(self.fake.at, self.fake.at[1:],
                                                        strict=False)]
        self.assertGreaterEqual(min(gaps), 10)
        self.assertIn("25 are there for the first time", self.said.getvalue())

    async def test_only_a_few_are_open_at_the_same_time(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(12)))
        self.fake.takes = 200
        await self.submit()
        self.assertEqual((self.fake.most_active, len(self.statuses())), (4, 12))

    async def test_time_without_answers_is_not_held_against_a_file(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse_status, self.fake.takes = 4, 1000
        await self.submit()
        self.assertEqual(self.statuses(), {"f": "saved"})

    async def test_a_daily_share_ends_the_run_and_the_next_day_goes_on(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(5)),
                   size=1_500_000_000)
        with self.assertRaisesRegex(Stop, "midnight"):
            await self.submit()
        self.assertEqual(self.statuses(), {"0": "saved", "1": "saved", "2": "saved"})
        self.time += 86_400
        await self.submit()
        self.assertEqual(len(self.statuses()), 5)

    async def test_the_progress_is_of_the_whole_list(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(6)))
        self.fake.answers = {"https://a.example/1": "not-found", "https://a.example/2": "timeout"}
        self.fake.known = {"https://a.example/3": "20250101000000"}
        await self.submit(until=5_000, events={3_000: lambda: self.saved(
            "a-pd", ("https://a.example/new", "meeting_minutes"))})
        known = [(told["total"], told["left"]) for told in self.told]
        self.assertEqual((known[0], known[-1]), ((6, 6), (7, 1)))  # One is to be tried again.
        self.assertIn((6, 1), known)
        self.assertEqual(min(left for _, left in known), 1)  # Never shown as done.
        states = [told["state"] for told in self.told]
        self.assertEqual((states[0], states[-1]), ("submitting", "watching"))
        self.assertEqual({told["collecting"] for told in self.told if told["time"] < 5_000}, {True})
        times = [told["time"] for told in self.told]
        self.assertLess(max(b - a for a, b in zip(times, times[1:], strict=False)), 100)
        await self.submit(until=0)  # The next run goes on from there.
        self.assertEqual((self.told[0]["total"], self.told[0]["left"]), (7, 1))
        await self.submit(until=0)
        self.assertEqual((self.told[-1]["total"], self.told[-1]["left"]), (7, 0))  # Given up.

    async def test_a_changed_file_is_left_until_it_is_there(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        await self.submit(until=0)
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"), sha256="b" * 64, version=2)
        await self.submit(until=0)
        known = [(told["total"], told["left"]) for told in self.told]
        self.assertEqual((known[0], known[-1]), ((1, 1), (1, 0)))

    async def test_a_wait_shows_its_end_and_reason(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(4)),
                   size=1_500_000_000)
        await self.submit(until=0)
        waits = [told for told in self.told if told["state"] == "waiting"]
        self.assertEqual({told["until"] for told in waits}, {"2026-12-31T00:05:00Z"})
        self.assertIn("share is used up", waits[0]["message"])
        times = [told["time"] for told in waits]
        self.assertLess(max(b - a for a, b in zip(times, times[1:], strict=False)), 100)
        self.assertEqual((self.told[-1]["state"], self.told[-1]["until"]), ("watching", None))

    async def test_a_look_without_a_submission_takes_less_time(self) -> None:
        names = [f"https://a.example/{n}" for n in range(30)]
        self.saved("a-pd", *((name, "meeting_minutes") for name in names))
        self.fake.known = dict.fromkeys(names, "20250101000000")
        await self.submit()
        self.assertEqual(self.fake.forms, [])
        self.assertTrue(29 * 4 <= self.time < 29 * 4 + 5, self.time)

    async def test_one_lost_connection_costs_little_and_more_of_them_more(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse = [(0, {}, b"")] * 3
        await self.submit()
        self.assertEqual([round(at) for at in self.fake.at], [0, 10, 130, 370])

    async def test_a_status_without_an_answer_does_not_hold_up_the_others(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(4)))
        self.fake.refuse_status = 2  # So there is no result for more than a minute.
        await self.submit()
        self.assertEqual([round(at) for at in self.fake.at], [0, 10, 20, 30])
        self.assertEqual(set(self.statuses().values()), {"saved"})

    async def test_what_a_collection_finds_meanwhile_is_submitted_too(self) -> None:
        self.saved("a-pd", ("https://a.example/first", "meeting_minutes"))

        def find(name: str) -> Callable[[], None]:
            return lambda: self.saved("a-pd", (f"https://a.example/{name}", "meeting_minutes"))
        # The last one is saved right before the collection ends.
        await self.submit(until=20_000, events={5_000: find("second"), 19_990: find("last")})
        self.assertEqual(self.sent(), ["first", "second", "last"])  # Each of them once.
        self.assertEqual(self.fake.looked, [form["url"] for form in self.fake.forms])
        self.assertLess(self.fake.at[1], 5_000 + 700)
        self.assertLess(self.time, 20_000 + 2_000)  # It does not keep the server on for long.

    async def test_a_collection_that_starts_a_little_later_counts_from_its_end(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        await self.submit(since=500, until=5_000, events={4_990: lambda: self.saved(
            "a-pd", ("https://a.example/last", "meeting_minutes"))})
        self.assertEqual(self.sent(), ["f", "last"])

    async def test_what_held_it_up_is_noted_for_the_dashboard(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(3)))
        self.fake.refuse_index = [(429, b""), (429, b"")]
        self.fake.refuse = [(503, {}, b"")]
        submitter = await self.submit()
        held = submitter._held_up(self.time)
        self.assertEqual((held["times"], held["why"]), (3, "its index answered with 429"))
        self.assertEqual(held["seconds"], 60 + 120 + 60)
        note = json.loads((self.root / "progress.json").read_text())
        self.assertEqual(note["held"]["why"], held["why"])
        self.assertEqual(submitter._held_up(self.time + 9000), {
            "seconds": 0, "times": 0, "why": None})

        class Down:
            @asynccontextmanager
            async def open(self, *_: Any) -> AsyncIterator[UpstreamResponse]:
                raise UpstreamError("transport_error", "ConnectError")
                yield
        service = submit.Service(Down(), KEY, "police-archive/0.1", 1)
        status, headers, _ = await service.first_copy("https://a.example/")
        self.assertEqual((status, headers), (0, {
            "no-answer": "refused or lost the connection"}))
        wait = submitter._refused(INDEX, headers, "index_http_0", True)
        self.assertEqual(wait, 10)
        self.assertEqual(submitter._held[-1][2], "its index refused or lost the connection")

    async def test_a_website_that_refuses_does_not_keep_the_run_alive(self) -> None:
        self.rules = WaybackSettings(captures_per_minute=1, max_active=1)
        names = [f"https://a.example/{n}" for n in range(8)]
        self.saved("a-pd", *((name, "meeting_minutes") for name in names))
        self.fake.answers = dict.fromkeys(names, "no-access")
        submitter = await self.submit(until=0)
        self.assertEqual((len(self.sent()), submitter.counts["skipped"]), (5, 3))
        self.assertLess(self.time, 2_400)

    async def test_it_does_not_wait_for_a_collection_that_is_not_there(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        await self.submit(until=0)
        self.assertEqual(self.statuses(), {"f": "saved"})
        self.assertLess(self.time, 1_200)

    async def test_what_has_an_answer_is_not_tried_again_in_the_same_run(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.answers = {"https://a.example/f": "read-timeout"}
        await self.submit(until=10_000)
        self.assertEqual((self.sent(), self.statuses()), (["f"], {"f": "try_again"}))

    async def test_a_run_waits_for_the_next_day(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(5)),
                   size=1_500_000_000)
        await self.submit(until=0)
        self.assertEqual(self.sent(), list("01234"))
        self.assertLess(self.fake.at[2], 3_600)
        self.assertTrue(43_200 < self.fake.at[3] < 43_200 + 600)  # The test starts at noon.
        self.assertIn("waiting for 12.1 hours: today's share is used up", self.said.getvalue())

    async def test_an_account_that_is_used_up_waits_too(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.answers = {"https://a.example/f": "max-daily-bandwidth"}
        await self.submit(until=0, events={40_000: self.fake.answers.clear})
        self.assertEqual((self.sent(), self.statuses()), (["f", "f"], {"f": "saved"}))
        self.assertGreater(self.fake.at[1], 43_200)

    async def test_a_service_that_is_down_is_worth_a_wait_only_beside_a_collection(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse = [(503, {}, b"")] * 6
        await self.submit(until=50_000)
        self.assertEqual(self.statuses(), {"f": "saved"})
        self.saved("a-pd", ("https://a.example/g", "meeting_minutes"))
        self.fake.refuse = [(503, {}, b"")] * 6
        with self.assertRaisesRegex(Stop, "in a row"):
            await self.submit(until=0)
        self.fake.refuse = [(401, {}, b"{}")]
        with self.assertRaisesRegex(Stop, "refuses the key"):  # Waiting would not help.
            await self.submit(until=self.time + 50_000)

    async def test_your_own_computer_waits_for_the_connection_to_return(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse = [(0, {}, b"")] * 9
        await self.submit(until=0, patient=True)
        self.assertEqual(self.statuses(), {"f": "saved"})
        self.assertIn("waiting for 15 minutes", self.said.getvalue())

    def test_a_mac_uses_a_list_and_its_keychain(self) -> None:
        folder = self.root / "police-archival/data/wayback"
        folder.mkdir(parents=True)
        config = self.root / "police-archival/config/collection.yaml"
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"),
                   ("https://a.example/l", "incident_log"))
        (self.archive / "US/TX/a-pd/left-out.json").write_text(json.dumps({"files": {"1": {
            "url": "https://a.example/noted", "classification": "news_release"}}}))
        (name, noted, files), = submit._departments(self.archive)
        listed = folder / "addresses.json"
        listed.write_text(json.dumps({"departments": {name: {"noted": noted, "saved": files}}}))
        kinds = set(Classification)
        expected = candidates(self.archive, kinds, self.log, self.rules)
        with mock.patch.object(submit, "MAX_FILE", 10):  # The list may be larger than a manifest.
            self.assertEqual(candidates(listed, kinds, self.log, self.rules), expected)

        runs, keys = [], []

        class Runs:
            def __init__(self, *_: Any, **__: Any) -> None:
                pass

            async def run(self, items: list[Any], source: Source) -> None:
                runs.append((len(items), source.patient, source.collecting()))
                with outer.assertRaisesRegex(SystemExit, "already running"):
                    submit.main(["--on-mac", str(folder), "--live"])

            def summary(self) -> str:
                return "summary"
        outer = self
        answer = subprocess.CompletedProcess([], 0, KEY + "\n", "")

        def settings(path: Path) -> Any:
            self.assertEqual(path, config)
            return mock.Mock(wayback=self.rules)
        with mock.patch.multiple(submit, load_settings=settings, Submitter=Runs, Service=(
                lambda upstream, key, *_: keys.append(key))), mock.patch.object(
                submit.subprocess, "run", lambda *_, **__: answer):
            submit.main(["--on-mac", str(folder)])
            self.assertIn("2 addresses", self.said.getvalue())
            self.assertIn("./infra wayback run", self.said.getvalue())
            self.assertEqual(runs, [])
            submit.main(["--on-mac", str(folder), "--live"])
            self.assertEqual((runs, keys), ([(2, True, False)], [KEY]))
            self.assertTrue((folder / "progress.json").exists())
            answer.returncode = 44
            with self.assertRaisesRegex(SystemExit, "infra wayback key"):
                submit.main(["--on-mac", str(folder), "--live"])
            listed.write_text("{")
            with self.assertRaisesRegex(SystemExit, "infra wayback list"):
                submit.main(["--on-mac", str(folder)])

    def reviewed(self, **verdicts: str) -> None:
        (self.root / "reviews").mkdir(exist_ok=True)
        with (self.root / "reviews/verdicts.jsonl").open("a") as handle:
            for sha, verdict in verdicts.items():
                handle.write(json.dumps(
                    {"sha256": sha, "verdict": verdict, "rules": RULES}) + "\n")

    def chosen(self, level: int | None, archive: Path | None = None,
               *kinds: Classification) -> tuple[set[str], dict[str, int]]:
        """The last parts of the addresses, and what was held back."""
        reviews = None if archive else self.root / "reviews"
        privacy = Privacy(reviews=reviews) if level is None else Privacy(level, reviews)
        items = candidates(archive or self.archive, kinds or set(Classification), self.log,
                           self.rules, privacy)
        return {item.url.rpartition("/")[2] for item in items}, dict(privacy.held_back)

    def test_the_privacy_levels(self) -> None:
        for name in ("safe", "unclear", "private", "none", "old"):
            self.saved("a-pd", (f"https://a.example/{name}", "incident_log"), sha256=name)
        self.saved("a-pd", ("https://a.example/minutes", "meeting_minutes"))
        self.reviewed(safe="safe", unclear="unclear", private="private", old="safe")
        with (self.root / "reviews/verdicts.jsonl").open("a") as handle:
            handle.write(json.dumps({"sha256": "old", "verdict": "safe", "rules": RULES - 1}))
        other = {"private": 1, "not reviewed": 2}
        for level, names, held in (
            (None, {"safe", "minutes"}, {"unclear": 1} | other),
            (3, {"safe", "minutes"}, {"unclear": 1} | other),
            (2, {"safe", "unclear", "minutes"}, other),
            (1, {"safe", "unclear", "private", "none", "old", "minutes"}, {}),
        ):
            self.assertEqual(self.chosen(level), (names, held), level)
        self.assertEqual(
            {item.url for item in candidates(self.archive, {Classification.INCIDENT_LOG},
                                             self.log, self.rules)}, set())  # Without any review.

    def test_the_strictest_version_of_an_address_counts(self) -> None:
        for department, url, sha, version in (
            ("a-pd", "log", "bad", 1), ("a-pd", "log", "good", 2),  # It had names once.
            ("a-pd", "both", "good", 1), ("b-pd", "both", "bad", 1),
            ("a-pd", "fine", "good", 1), ("b-pd", "fine", "good", 2),
        ):
            self.saved(department, (f"https://a.example/{url}", "incident_log"),
                       sha256=sha, version=version)
        # Somebody else called the same file a notice.
        self.saved("c-pd", ("https://a.example/log", "property_sale_notice"), sha256="good")
        (self.archive / "US/TX/b-pd/left-out.json").write_text(json.dumps({"files": {"1": {
            "url": "https://a.example/unseen", "classification": "incident_log"}}}))
        self.reviewed(good="safe", bad="private")
        self.assertEqual(self.chosen(3), ({"fine"}, {"private": 2, "not reviewed": 1}))
        self.assertEqual(self.chosen(3, None, Classification.PROPERTY_SALE_NOTICE),
                         (set(), {"private": 1}))

    def test_a_list_for_a_mac_has_the_verdicts(self) -> None:
        listed = self.root / "addresses.json"
        entry = {"classification": "incident_log", "sha256": "a", "version": 1}
        listed.write_text(json.dumps({"departments": {"a-pd": {"noted": [], "saved": [
            entry | {"source_url": "https://a.example/safe",
                     "review": {"verdict": "safe", "rules": RULES}},
            entry | {"source_url": "https://a.example/private",
                     "review": {"verdict": "private", "rules": RULES}},
            entry | {"source_url": "https://a.example/none"}]}}}))
        self.assertEqual(self.chosen(3, listed), ({"safe"}, {"private": 1, "not reviewed": 1}))
        self.assertEqual(self.chosen(1, listed)[0], {"safe", "private", "none"})

    def test_the_privacy_level_on_the_command_line(self) -> None:
        for name in ("safe", "unclear", "private"):
            self.saved("a-pd", (f"https://a.example/{name}", "incident_log"), sha256=name)
        self.reviewed(safe="safe", unclear="unclear", private="private")

        def count(*arguments: str) -> str:
            self.said.truncate(0)
            settings = mock.Mock(wayback=self.rules)
            with mock.patch.multiple(
                    submit, load_settings=lambda _: settings,
                    Path=lambda text: self.root / str(text).removeprefix("/data/")):
                submit.main([*arguments])
            return self.said.getvalue()
        text = count("--category", "calls")
        self.assertIn("1 addresses are not submitted yet: 1 incident_log", text)
        self.assertRegex(text, r"2 call logs are held back \(--privacy-level 3\): 1 \w+, 1 \w+")
        text = count("--category", "calls", "--privacy-level", "2")
        self.assertIn("2 addresses", text)
        self.assertIn("1 call logs are held back (--privacy-level 2): 1 private", text)
        text = count("--category", "calls", "--privacy-level", "1")
        self.assertIn("3 addresses", text)
        self.assertNotIn("held back", text)
        self.assertIn("3 are not chosen", count())  # As before, they are not in an ordinary run.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            count("--privacy-level", "4")

    async def test_a_run_never_sends_what_is_held_back(self) -> None:
        self.saved("a-pd", ("https://a.example/safe", "incident_log"), sha256="safe")
        self.saved("a-pd", ("https://a.example/private", "incident_log"), sha256="private")
        self.reviewed(safe="safe", private="private")
        settings = mock.Mock(wayback=self.rules)
        settings.run.user_agent = "police-archive/0.1"
        runs: list[list[list[str]]] = []

        class Runs:
            def __init__(self, *_: Any, **__: Any) -> None:
                self.progress = __["progress"]

            async def run(self, items: list[Any], source: Source) -> None:
                runs.append([[i.url for i in some] for some in (
                    items, source.items(), self.progress._items())])

            def summary(self) -> str:
                return "summary"
        (self.root / "wayback").mkdir()
        args = mock.Mock(live=True, on_mac=None, kind=None, category=["calls"], limit=None,
                         privacy_level=3)
        with mock.patch.multiple(
                submit, load_settings=lambda _: settings, Submitter=Runs, load_key=lambda: KEY,
                require_live_opt_in=lambda _: None, Service=mock.Mock(), container_problems=list,
                forbidden_credentials=lambda _: [], attestation_problems=lambda _: []):
            await asyncio.to_thread(submit._run, args, Path("x"), self.root / "wayback",
                                    self.archive, self.root / "reviews")
        self.assertEqual(runs, [[["https://a.example/safe"]] * 3])

    async def test_results_that_do_not_come_are_asked_for_later(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse_status = 8
        early: list[dict[str, str]] = []
        await self.submit(until=50_000, events={3 * 900: lambda: early.append(self.statuses())})
        self.assertEqual(early, [{"f": "sent"}])  # A pause after the 6th, the 7th and the 8th.
        self.assertEqual((self.sent(), self.statuses()), (["f"], {"f": "saved"}))

    def test_a_running_collection_is_seen_without_disturbing_it(self) -> None:
        self.assertFalse(is_collecting(self.archive))
        with shown_as_collecting(self.archive):
            self.assertTrue(is_collecting(self.archive))
        self.assertFalse(is_collecting(self.archive))  # Though the file is still there.
        with (self.archive / ".collecting").open() as look:
            fcntl.flock(look, fcntl.LOCK_SH)
            with shown_as_collecting(self.archive):
                self.assertTrue(is_collecting(self.archive))

    async def test_each_answer_is_noted(self) -> None:
        names = ("new", "had", "same", "not-found", "read-timeout", "strange-code", "pending")
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in names))
        self.fake.answers = {f"https://a.example/{n}": n for n in names if n != "new"}
        self.fake.answers["https://a.example/not-found"] = "submit:not-found"
        done = await self.submit()
        self.assertEqual(self.statuses(), {
            "new": "saved", "had": "already_there", "same": "saved",
            "not-found": "failed", "read-timeout": "try_again", "strange-code": "try_again",
            "pending": "try_again"})
        self.assertIn("1 not-found", done.summary())
        self.fake.known["https://a.example/same"] = "20200101000000"
        for expected in (3, 3, 0):  # Three runs for what may pass, then no more.
            self.fake.forms.clear()
            await self.submit()
            self.assertEqual(len(self.sent()), expected)

    async def test_a_changed_file_is_submitted_again(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        await self.submit()
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"), sha256="b" * 64, version=2)
        await self.submit()
        self.assertEqual([form["if_not_archived_within"] for form in self.fake.forms],
                         ["3650d", "1d"])
        await self.submit()
        self.assertEqual(len(self.fake.forms), 2)

    async def test_a_website_that_refuses_is_left_alone(self) -> None:
        self.rules = WaybackSettings(captures_per_minute=1, max_active=1)
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(9)))
        self.saved("b-pd", *((f"https://b.example/b{n}", "meeting_minutes") for n in range(9)))
        self.fake.answers = {f"https://a.example/{n}": "no-access" for n in range(9)}
        done = await self.submit()
        self.assertEqual((done.counts["try_again"], done.counts["skipped"]), (5, 4))
        self.assertEqual(done.counts["first"], 9)

    async def test_the_service_is_not_pressed(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(2)))
        self.fake.refuse = [(429, {"retry-after": "300"}, b"slow down"), (0, {}, b""),
                            (200, {}, b"<html>"), (200, {}, json.dumps(
                                {"status": "error", "status_ext": "error:user-session-limit"}
                            ).encode())]
        await self.submit(until=0, patient=True)
        self.assertEqual(self.sent(), ["0"] * 5 + ["1"])
        gaps = [after - before for before, after in zip(self.fake.at, self.fake.at[1:],
                                                        strict=False)]
        self.assertEqual([round(gap) for gap in gaps], [300, 120, 240, 900, 60])
        self.assertEqual(self.statuses(), {"0": "saved", "1": "saved"})

    async def test_session_backoff_survives_a_success_and_a_restart(self) -> None:
        limited = (429, {}, b'{"status_ext":"error:user-session-limit"}')
        self.saved("a-pd", ("https://a.example/0", "meeting_minutes"))
        self.fake.refuse = [limited]
        with self.assertRaisesRegex(Stop, "user-session-limit"):
            await self.submit()
        self.assertEqual(self.statuses(), {})
        self.time = 300
        await self.submit(until=0, patient=True)
        self.assertEqual(self.fake.at, [0, 900])
        self.assertIn("recovering", {note["state"] for note in self.told})
        self.assertEqual(self.told[0]["until"], "2026-12-30T12:15:00Z")
        self.saved("a-pd", ("https://a.example/1", "meeting_minutes"))
        self.fake.refuse = [limited] * 3
        await self.submit(until=0, patient=True)
        rows = self.log.history.db.execute("SELECT raw FROM events ORDER BY id")
        self.assertEqual([json.loads(row[0])["wait_seconds"] for row in rows],
                         [900, 1800, 3600, 3600])
        self.assertEqual(self.statuses(), {"0": "saved", "1": "saved"})
        self.time += 3601
        self.saved("a-pd", ("https://a.example/2", "meeting_minutes"))
        self.fake.refuse = [limited]
        with self.assertRaisesRegex(Stop, "user-session-limit"):
            await self.submit()
        self.assertEqual(self.log.history.last_session_limit()["wait_seconds"], 900)

    async def test_restart_during_recovery_cannot_send_twice_in_a_minute(self) -> None:
        self.saved("a-pd", ("https://a.example/0", "meeting_minutes"))
        self.fake.refuse = [(200, {}, b'{"status_ext":"error:user-session-limit"}')]
        with self.assertRaisesRegex(Stop, "user-session-limit"):
            await self.submit()
        self.time = 900
        await self.submit()
        self.saved("a-pd", ("https://a.example/1", "meeting_minutes"))
        await self.submit()
        self.assertEqual(self.fake.at, [0, 900, 960])

    async def test_longer_session_retry_after_and_single_job_recovery(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(3)))
        self.fake.takes = 95
        self.fake.refuse = [(200, {"retry-after": "Wed, 30 Dec 2026 12:25:00 GMT"},
                             b'{"status_ext":"error:user-session-limit"}')]
        await self.submit(until=0, patient=True)
        self.assertEqual(self.fake.at[:2], [0, 1500])
        self.assertEqual(self.fake.most_active, 1)
        self.assertEqual(submit.retry_after({"retry-after": "86400"}, self.now()), 86400)
        self.assertEqual(submit.retry_after({"retry-after": "nonsense"}, self.now()), 0)

    async def test_session_limit_from_polling_also_pauses_new_submissions(self) -> None:
        self.saved("a-pd", ("https://a.example/0", "meeting_minutes"),
                   ("https://a.example/1", "meeting_minutes"))
        real = Service.results
        polls = []

        async def results(service, jobs):
            polls.append(self.time)
            if len(polls) == 1:
                return 429, {}, {"status_ext": "error:user-session-limit"}
            return await real(service, jobs)

        with mock.patch.object(Service, "results", results):
            await self.submit(until=0, patient=True)
        self.assertEqual(polls[:2], [0, 900])
        self.assertGreaterEqual(self.fake.at[1], 900)
        self.assertEqual(self.statuses(), {"0": "saved", "1": "saved"})

    async def test_restart_resumes_cooldown_without_another_hit(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse = [(429, {"retry-after": "300"}, b'{"status":"error"}')]

        def interrupt():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            await self.submit(events={30: interrupt})
        self.time = 120  # Includes 60 seconds offline.
        with self.assertRaisesRegex(Stop, "resuming http_429"):
            await self.submit()
        await self.submit(until=0, patient=True)
        self.assertEqual(self.fake.at, [0, 300])
        db = self.log.history.db
        self.assertEqual(db.execute("SELECT code FROM events").fetchall(), [("http_429",)])
        history = [json.loads(r[0]) for r in db.execute("SELECT raw FROM runs ORDER BY id")]
        self.assertEqual([row["waiting_seconds"] for row in history if "waiting_seconds" in row],
                         [60, 0, 180])
        self.assertNotIn(KEY, str(history))

    async def test_url_cooldown_does_not_consume_retries_or_block_the_queue(self) -> None:
        self.saved("a-pd", ("https://a.example/0", "meeting_minutes"),
                   ("https://a.example/1", "meeting_minutes"),
                   ("https://a.example/2", "meeting_minutes"))
        self.fake.answers = {"https://a.example/0": "submit:too-many-daily-captures",
                             "https://a.example/1": "too-many-daily-captures"}
        await self.submit()
        await self.submit()
        self.assertEqual(self.sent(), ["0", "1", "2"])
        self.assertEqual(self.statuses()["2"], "saved")
        for name in ("0", "1"):
            row = self.log.last[f"https://a.example/{name}"]
            self.assertEqual(row.get("tries", 0), 0)
            self.assertEqual(row["retry_at"], "2026-12-31T00:05:00Z")
        self.fake.answers.clear()
        self.time = 44_000
        await self.submit()
        self.assertEqual(self.sent(), ["0", "1", "2", "0", "1"])
        self.assertEqual(set(self.statuses().values()), {"saved"})

    async def test_what_ends_a_run(self) -> None:
        for refuse, words in (
            ([(503, {}, b"")] * 9, "in a row"), ([(401, {}, b"{}")], "refuses the key"),
            ([(200, {}, b'{"status": "error", "status_ext": "error:max-daily-bandwidth"}')],
             "no more from this account today"),
        ):
            self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
            self.fake.refuse, self.fake.forms = list(refuse), []
            with self.subTest(words), self.assertRaisesRegex(Stop, words):
                await self.submit()
            self.assertLessEqual(len(self.fake.forms), 6)
            self.assertEqual(self.statuses(), {})
            self.time += 86400  # Each independent case starts after any stored cooldown.
        self.fake.refuse, self.fake.refuse_status = [], 99
        with self.assertRaisesRegex(Stop, "in a row"):
            await self.submit()
        self.assertEqual(self.statuses(), {"f": "sent"})  # No try is lost.

    async def test_what_was_accepted_is_noted_when_the_day_is_used_up(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(9)))
        self.fake.answers = {"https://a.example/2": "max-daily-bandwidth"}
        with self.assertRaisesRegex(Stop, "no more from this account today"):
            await self.submit()
        self.assertEqual(self.statuses().pop("2"), "sent")  # The next run asks again.
        self.assertEqual({v for k, v in self.statuses().items() if k != "2"}, {"saved"})
        self.assertEqual(len(self.fake.forms), len(self.statuses()))

    async def test_the_record_shows_what_was_not_there_before(self) -> None:
        names = ("none", "recent", "ancient")
        self.saved("a-pd", *((f"https://a.example/{n}?a=1&b=2", "meeting_minutes")
                             for n in names))
        self.fake.known = {"https://a.example/recent?a=1&b=2": "20240506070809",
                           "https://a.example/ancient?a=1&b=2": "20010203040506"}
        done = await self.submit()
        self.assertEqual(len(self.fake.looked), 3)
        self.assertEqual(self.sent(), ["none?a=1&b=2", "ancient?a=1&b=2"])
        self.assertEqual(done.counts, {"first": 1, "saved": 1, "already_there": 1})
        lines = {n: self.log.last[f"https://a.example/{n}?a=1&b=2"] for n in names}
        self.assertEqual([lines[n]["first_copy_before"] for n in names],
                         ["none", "20240506070809", "20010203040506"])
        self.assertEqual(lines["none"]["category"], "meetings")
        self.assertIn("  1 had an older copy, and now a new one: 1 meeting_minutes",
                      self.log.totals())
        self.assertEqual(lines["none"]["looked_up_at"], "2026-12-30T12:00:00Z")
        self.assertRegex(lines["none"]["timestamp"], "^20261230")
        text = self.log.path.read_text()
        history = [json.loads(line)["status"] for line in text.splitlines()]
        self.assertEqual(sorted(history), ["already_there", "saved", "saved", "sent", "sent"])
        self.assertIn("  1 were not in the Wayback Machine before, and now are: 1 meeting_minutes",
                      Log(self.log.path).totals())

    async def test_nothing_is_sent_without_knowing_what_was_there(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse_index = [(429, b""), (200, b"<html>"), (200, b'[["timestamp"], ["x"]]')]
        await self.submit()
        self.assertEqual((self.fake.at, self.statuses()), ([60 + 120 + 240], {"f": "saved"}))
        self.saved("a-pd", ("https://a.example/g", "meeting_minutes"))
        self.fake.refuse_index = [(503, b"")] * 9
        with self.assertRaisesRegex(Stop, "index_http_503"):
            await self.submit()
        self.assertEqual(self.sent(), ["f"])

    async def test_a_copy_from_before_a_crash_counts_as_ours(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        self.fake.refuse_status = 99
        with self.assertRaises(Stop):
            await self.submit()
        self.assertEqual(self.statuses(), {"f": "sent"})
        with self.log.path.open("a") as handle:
            handle.write('{"url": "https://a.exam')  # The crash.
        self.fake.refuse_status, self.time = 0, self.time + 3600
        self.fake.known["https://a.example/f"] = "20261230120100"
        with mock.patch.object(self.fake, "result", lambda job: {
                "status": "success", "job_id": job, "timestamp": "20261230120100",
                "first_archive": True}):
            await self.submit()
        self.assertEqual(self.statuses(), {"f": "saved"})
        line = self.log.last["https://a.example/f"]
        self.assertEqual((line["first_copy_before"], line["first_archive"]), ("none", True))
        self.assertEqual(Log(self.log.path).last, self.log.last)
        self.assertEqual([item["status"] for item in submit._lines(self.log.path)],
                         ["sent", "sent", "saved"])  # The cut line spoils no other.

    async def test_a_changed_file_is_not_forgotten_when_it_fails(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
        await self.submit()
        self.fake.known["https://a.example/f"] = "20261230120000"
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"), sha256="b" * 64, version=2)
        self.fake.answers["https://a.example/f"] = "read-timeout"
        await self.submit()
        self.fake.answers.clear()
        await self.submit()
        self.assertEqual([form["if_not_archived_within"] for form in self.fake.forms],
                         ["3650d", "1d", "1d"])
        self.assertEqual(self.statuses(), {"f": "saved"})
        # It was new once, and that stays true.
        for log in (self.log, Log(self.log.path)):
            self.assertEqual(log.totals(), ["  1 were not in the Wayback Machine before, and now "
                                            "are: 1 meeting_minutes"])

    def test_only_a_complete_key_is_accepted(self) -> None:
        path = self.root / "key"
        for text in ("", "onlyonekey123456", f"{KEY}\nInjected: 1", "a:b"):
            path.write_text(text)
            with self.subTest(text), self.assertRaises(ConfigError):
                submit.load_key(path)
        path.write_text(KEY + "\n")
        self.assertEqual(submit.load_key(path), KEY)

    def test_without_live_nothing_is_sent(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"),
                   ("https://a.example/l", "incident_log"),
                   ("https://a.example/u", "unsolved_case"))
        settings = mock.Mock(wayback=self.rules)
        real = Path

        def inside(path: str) -> Path:
            return self.root / path.removeprefix("/data/") if path.startswith("/data") else (
                real(path))
        with mock.patch.object(submit, "load_settings", lambda _: settings), \
                mock.patch.object(submit, "Path", inside), \
                mock.patch.object(submit, "Submitter", side_effect=AssertionError):
            submit.main([])
            self.assertIn("1 addresses", self.said.getvalue())
            self.assertIn("nothing was sent", self.said.getvalue())
            self.assertIn("2 are not chosen (--category, --kind): 1 incident_log, 1 unsolved_case",
                          self.said.getvalue())
            submit.main(["--category", "calls", "--kind", "unsolved_case", "--privacy-level", "1"])
            self.assertIn("2 addresses are not submitted yet: 1 incident_log, 1 unsolved_case",
                          self.said.getvalue())
            with self.assertRaisesRegex(SystemExit, "live operation is disabled"):
                submit.main(["--live"])

        followed: list[Any] = []
        ends = [Stop("no key"), KeyboardInterrupt(), RuntimeError("a bug")]
        (self.root / "wayback").mkdir()

        def noted() -> tuple[str, str | None]:
            note = json.loads((self.root / "wayback/progress.json").read_text())
            return note["state"], note["message"]

        class Runs:
            def __init__(self, *_: Any, **__: Any) -> None:
                pass

            async def run(self, items: list[Any], source: Source | None) -> None:
                followed.append((len(items), source and len(source.items())))
                if len(followed) > 1:
                    raise ends[len(followed) - 2]

            def summary(self) -> str:
                return "summary"
        with mock.patch.object(submit, "load_settings", lambda _: settings), \
                mock.patch.multiple(submit, Path=inside, Submitter=Runs, load_key=lambda: KEY,
                                    require_live_opt_in=lambda _: None, Service=mock.Mock(),
                                    container_problems=list, forbidden_credentials=lambda _: [],
                                    attestation_problems=lambda _: []):
            settings.run.user_agent = "police-archive/0.1"
            submit.main(["--live"])
            self.assertEqual(noted(), ("complete", None))
            submit.main(["--live", "--limit", "1"])
            self.assertEqual(noted(), ("ended", "no key"))
            submit.main(["--live"])
            self.assertEqual(noted(), ("interrupted", None))
            with self.assertRaises(RuntimeError):
                submit.main(["--live"])
            self.assertEqual(noted()[0], "ended")
        self.assertEqual(followed[:2], [(1, 1), (1, None)])  # A trial stays a trial.


if __name__ == "__main__":
    unittest.main()
