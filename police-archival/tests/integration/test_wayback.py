"""Submitting to the Wayback Machine, against a stand-in that applies its documented limits."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from police_archive.config import ConfigError, WaybackSettings
from police_archive.models import Category
from police_archive.network.connector import UpstreamError, UpstreamResponse
from police_archive.wayback import submit
from police_archive.wayback.submit import SAVE, STATUS, Log, Service, Stop, Submitter, candidates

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
        self.refuse_status = 0  # How often.
        self.takes = 0.0  # Seconds until there is a result.
        self.most_active = 0

    @asynccontextmanager
    async def open(self, method: str, url: str, headers: dict[str, str], timeout: float,
                   body: bytes | None = None) -> AsyncIterator[UpstreamResponse]:
        self.case.assertEqual((method, headers["Authorization"]), ("POST", f"LOW {KEY}"))
        self.case.assertNotIn("@", headers["User-Agent"])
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
        return sum(self.case.log.last.get(url) is not None for url in self.jobs.values())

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

    async def submit(self, *categories: Category) -> Submitter:
        async def sleep(seconds: float) -> None:
            self.time += seconds
        self.log = Log(self.log.path)
        items = candidates(self.archive, categories or MEETINGS, self.log)
        service = Service(self.fake, KEY, "police-archive/0.1", self.rules.keep_days)
        submitter = Submitter(service, self.log, self.rules, sleep=sleep, now=self.now,
                              clock=lambda: self.time)
        await submitter.run(items)
        return submitter

    def sent(self) -> list[str]:
        return [form["url"].rsplit("/", 1)[1] for form in self.fake.forms]

    def statuses(self) -> dict[str, str]:
        return {url.rsplit("/", 1)[1]: line["status"] for url, line in self.log.last.items()}

    async def test_what_nobody_kept_comes_first_and_departments_take_turns(self) -> None:
        for name in ("a-pd", "b-pd"):
            self.saved(name, *((f"https://{name}.example/{name[0]}{n}", "meeting_minutes")
                               for n in range(2)), ("https://x.example/log", "incident_log"))
        path = self.archive / "US/TX/b-pd/left-out.json"
        path.write_text(json.dumps({"files": {
            "1": {"url": "https://b.example/packet", "why": "kind_left_out_for_now"},
            "2": {"url": "https://b.example/agenda", "why": "its_meeting_has_minutes"},
            "3": {"url": "http://10.0.0.1/", "why": "its_meeting_has_minutes"}, "4": 5}}))
        done = await self.submit()
        self.assertEqual(self.sent(), ["packet", "agenda", "a0", "b0", "a1", "b1"])
        self.assertEqual(done.counts, {"saved": 6})
        self.assertEqual(self.fake.forms[0]["if_not_archived_within"], "3650d")
        self.assertEqual(self.log.last["https://b.example/packet"]["classification"],
                         "meeting_packet")
        self.fake.forms.clear()
        await self.submit()
        self.assertEqual(self.sent(), [])  # Nothing is ever submitted twice.
        await self.submit(Category.CALLS)
        self.assertEqual(self.sent(), ["log"])

    async def test_the_limits_of_the_service_are_kept(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(30)))
        await self.submit()
        gaps = [after - before for before, after in zip(self.fake.at, self.fake.at[1:],
                                                        strict=False)]
        self.assertGreaterEqual(min(gaps), 10)
        self.assertIn("25 new in the Wayback Machine", self.said.getvalue())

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

    async def test_each_answer_is_noted(self) -> None:
        names = ("new", "had", "same", "not-found", "read-timeout", "strange-code", "pending")
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in names))
        self.fake.answers = {f"https://a.example/{n}": n for n in names if n != "new"}
        self.fake.answers["https://a.example/not-found"] = "submit:not-found"
        done = await self.submit()
        self.assertEqual(self.statuses(), {
            "new": "saved", "had": "already_there", "same": "already_there",
            "not-found": "failed", "read-timeout": "try_again", "strange-code": "try_again",
            "pending": "try_again"})
        self.assertIn("1 not-found", done.summary())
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
        self.assertEqual(done.counts["saved"], 9)

    async def test_the_service_is_not_pressed(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(2)))
        self.fake.refuse = [(429, {"retry-after": "300"}, b"slow down"), (0, {}, b""),
                            (200, {}, b"<html>"), (200, {}, json.dumps(
                                {"status": "error", "status_ext": "error:user-session-limit"}
                            ).encode())]
        await self.submit()
        self.assertEqual(self.sent(), ["0"] * 5 + ["1"])
        gaps = [after - before for before, after in zip(self.fake.at, self.fake.at[1:],
                                                        strict=False)]
        self.assertEqual([round(gap) for gap in gaps[:4]], [300, 120, 240, 480])
        self.assertEqual(self.statuses(), {"0": "saved", "1": "saved"})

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
        self.fake.refuse, self.fake.refuse_status = [], 99
        with self.assertRaisesRegex(Stop, "in a row"):
            await self.submit()
        self.assertEqual(self.statuses(), {})  # No try is lost, so the next run asks again.

    async def test_what_was_accepted_is_noted_when_the_day_is_used_up(self) -> None:
        self.saved("a-pd", *((f"https://a.example/{n}", "meeting_minutes") for n in range(9)))
        self.fake.answers = {"https://a.example/2": "max-daily-bandwidth"}
        with self.assertRaisesRegex(Stop, "no more from this account today"):
            await self.submit()
        self.assertEqual(set(self.statuses().values()), {"saved"})
        self.assertEqual(len(self.fake.forms) - 1, len(self.statuses()))

    def test_only_a_complete_key_is_accepted(self) -> None:
        path = self.root / "key"
        for text in ("", "onlyonekey123456", f"{KEY}\nInjected: 1", "a:b"):
            path.write_text(text)
            with self.subTest(text), self.assertRaises(ConfigError):
                submit.load_key(path)
        path.write_text(KEY + "\n")
        self.assertEqual(submit.load_key(path), KEY)

    def test_without_live_nothing_is_sent(self) -> None:
        self.saved("a-pd", ("https://a.example/f", "meeting_minutes"))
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
            with self.assertRaisesRegex(SystemExit, "live operation is disabled"):
                submit.main(["--live"])


if __name__ == "__main__":
    unittest.main()
