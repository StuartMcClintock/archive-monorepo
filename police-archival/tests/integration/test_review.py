"""The review of call logs, with a scripted model. All names and addresses are made up."""

from __future__ import annotations

import contextlib
import csv
import io
import json
from hashlib import sha256
from typing import Any
from unittest import mock

from police_archive import cli
from police_archive.llm.base import ErrorCategory, LlmError
from police_archive.llm.broker import MAX_OBSERVATION_CHARS
from police_archive.llm.session import RunModel
from police_archive.privacy import review as module
from police_archive.privacy.review import call_logs, in_turn, judge, observation, read, review
from police_archive.privacy.tools import JudgeLog
from police_archive.privacy.verdicts import (
    NAME, RULES, Verdict, read_records, strictest, verdict_of, writer,
)
from police_archive.security import preflight
from tests.integration.test_agent_commands import Broker
from tests.support.fakes import OfflineCase, no_sleep

NOTHING = dict.fromkeys(JudgeLog.model_fields, "no")
HARMLESS = "14:05 1200 BLOCK OAK ST, ALARM\n"


def answer(**given: str) -> list[tuple[str, dict[str, str]]]:
    return [("judge_log", NOTHING | given)]


class ReviewTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        self.reviews = self.tmp / "reviews"
        self.reviews.mkdir()

    def save(self, department: str, text: str | bytes, *, format: str = "pdf",
             status: str = "extracted", detail: str | None = None,
             kind: str = "calls_for_service_log", page: str = "", extracted: bool = True) -> str:
        data = text.encode() if isinstance(text, str) else text
        name = sha256(data + page.encode()).hexdigest()
        folder = self.archive / "US/TX" / department / "2026"
        original, readable = folder / f"originals/{name}", folder / f"extracted/{name}.text.txt"
        for path in (original, readable):
            path.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(page.encode() or data)
        readable.write_bytes(data)
        entry = {
            "department_id": department, "publishing_agency": f"{department} agency",
            "classification": kind, "format": format, "sha256": name, "version": 1,
            "source_url": f"https://{department}.example/{name[:8]}", "extraction_status": status,
            "extraction_detail": detail, "original_path": str(original.relative_to(self.archive)),
            "extracted": [{"path": str(readable.relative_to(self.archive))}] if extracted else []}
        with (folder / "manifest.jsonl").open("a") as handle:
            handle.write(json.dumps(entry) + "\n")
        return name

    async def judged(self, *turns: Any) -> tuple[Verdict, list[str], str]:
        """The only log, with these answers of the model."""
        (log,) = call_logs(self.archive)
        self.model = Broker(turns)
        return await judge(self.archive, log, RunModel(self.model, self.llm, sleep=no_sleep))

    async def test_safe_needs_the_model_and_the_patterns(self) -> None:
        self.save("a-pd", HARMLESS)
        self.assertEqual(await self.judged(answer()), ("safe", [], "fixture-model:default"))
        self.assertEqual(self.model.observations, [{
            "agency": "a-pd agency", "kind": "calls_for_service_log", "format": "pdf",
            "part": "1 of 1", "text": HARMLESS}])
        self.assertEqual(await self.judged(answer(home_address="yes", private_name="unsure")),
                         ("private", ["home_address"], "fixture-model:default"))
        self.assertEqual((await self.judged(answer(private_name="unsure")))[:2],
                         ("unclear", ["private_name"]))
        self.assertEqual((await self.judged(answer(unreadable="yes")))[:2],
                         ("unclear", ["unreadable"]))

    async def test_a_sign_is_enough_for_doubt(self) -> None:
        self.save("a-pd", "1217 OAK ST\n34 ELM AVE\n8 MAIN ST\n")
        self.assertEqual((await self.judged(answer()))[:2], ("unclear", ["pattern_address"]))
        self.assertEqual((await self.judged(answer(home_address="yes")))[0], "private")

    async def test_certain_patterns_need_no_model(self) -> None:
        self.save("a-pd", HARMLESS + "DOB: 01/02/1980")
        self.assertEqual(await self.judged(), ("private", ["birth_date"], "patterns"))
        self.assertEqual(self.model.observations, [])

    async def test_what_a_web_page_does_not_show(self) -> None:
        self.save("a-pd", HARMLESS, format="html", page="<script>x='DOB: 01/02/1980'</script>")
        self.assertEqual((await self.judged())[:2], ("private", ["birth_date"]))

    async def test_what_was_not_read_is_never_safe(self) -> None:
        for number, (more, reason, turns) in enumerate((
            ({"detail": "pages:9;scanned_pages_not_read:2"}, "not_read_completely", [answer()]),
            ({"detail": "pages:9;pages_with_errors:1"}, "not_read_completely", [answer()]),
            ({"extracted": False}, "no_text", []),
            ({"text": " \n "}, "no_text", []),
        )):
            with self.subTest(more):
                self.archive = self.tmp / f"archive{number}"
                self.save("a-pd", **{"text": HARMLESS} | more)
                self.assertEqual((await self.judged(*turns))[:2], ("unclear", [reason]))
        (log,) = call_logs(self.archive)
        (self.archive / log.extracted[0]).unlink()
        self.assertEqual((await self.judged())[:2], ("unclear", ["cannot_be_read"]))

    async def test_text_files_are_read_themselves(self) -> None:
        for number, (detail, encoding) in enumerate((
                ("rows:2;columns:2;encoding:utf-8", "utf-8"), ("encoding:cp1252", "cp1252"),
                ("rows:2;columns:2;encoding:utf-16", "utf-16"))):
            self.archive = self.tmp / f"archive{number}"
            self.save("a-pd", "call,place\n1,Café\n".encode(encoding), format="csv",
                      status="native_machine_readable", detail=detail, extracted=False)
            self.assertEqual((await self.judged(answer()))[0], "safe")
            self.assertEqual(self.model.observations[0]["text"], "call,place\n1,Café\n")

    async def test_every_part_is_read(self) -> None:
        text = "call,place\n" + "".join(f"{n},OAK ST\n" for n in range(7000))
        self.save("a-pd", text)
        self.assertGreater(len(text), 2 * module.PART_CHARS)
        last = answer(private_name="yes")
        verdict, reasons, _ = await self.judged(answer(), answer(private_phone="unsure"), last)
        self.assertEqual((verdict, reasons), ("private", ["private_name"]))
        seen = self.model.observations
        self.assertEqual("".join(part["text"] for part in seen), text)
        self.assertEqual([part["part"] for part in seen], ["1 of 3", "2 of 3", "3 of 3"])
        self.assertTrue(seen[1]["beginning_of_the_log"].startswith("call,place\n"))
        self.assertNotIn("beginning_of_the_log", seen[0])
        self.assertEqual((await self.judged(
            answer(), answer(private_phone="unsure"), answer()))[:2],
            ("unclear", ["private_phone"]))

    async def test_a_huge_log_is_sampled_and_not_safe(self) -> None:
        self.save("a-pd", "".join(f"{n} call\n" for n in range(60_000)))
        verdict, reasons, _ = await self.judged(*[answer()] * module.MAX_PARTS)
        self.assertEqual((verdict, reasons), ("unclear", ["not_read_completely"]))
        seen = self.model.observations
        self.assertEqual(len(seen), module.MAX_PARTS)
        self.assertTrue(seen[0]["text"].startswith("0 call"))
        self.assertTrue(seen[-1]["text"].endswith("59999 call\n"))

    def test_a_part_always_fits_into_a_request(self) -> None:
        for filler in ("\x01", "\n", '"', "\\", "é", "\u2028", "\U0001f600"):
            self.archive = self.tmp / f"archive{ord(filler)}"
            self.save("a-pd", "x" + filler * 2 * module.PART_CHARS + "x")
            (log,) = call_logs(self.archive)
            text = read(self.archive, log)
            for number in range(len(text.parts)):
                self.assertLess(len(observation(log, text, number)), MAX_OBSERVATION_CHARS)

    async def test_an_answer_that_is_none_is_asked_for_again(self) -> None:
        self.save("a-pd", HARMLESS)
        wrong: list[Any] = [("judge_log", {"private_name": "no"}), ("finish", {})]
        self.assertEqual((await self.judged(wrong, answer()))[0], "safe")
        with self.assertRaises(module.NoAnswer):
            await self.judged(wrong, [])
        # Of two answers, the worse one counts.
        both = answer(private_name="yes") + answer(private_name="no")
        self.assertEqual((await self.judged(both))[0], "private")

    def test_which_logs(self) -> None:
        one = self.save("a-pd", "one")
        two, three = self.save("a-pd", "two"), self.save("b-pd", "three", kind="citation_log")
        self.save("b-pd", "one")  # The same content once more.
        self.save("b-pd", "minutes", kind="meeting_minutes")
        with (self.archive / "US/TX/b-pd/2026/manifest.jsonl").open("a") as handle:
            handle.write('{"classification": "incident_log"}\n{"cut')
        logs = list(call_logs(self.archive))
        self.assertEqual([log.sha256 for log in logs], [one, two, three])
        self.assertEqual([log.sha256 for log in in_turn(logs)], [one, three, two])

    async def test_failures_leave_no_verdict_and_many_end_the_review(self) -> None:
        for number in range(30):
            self.save("a-pd", f"{HARMLESS}{number}")
        logs, kept = list(call_logs(self.archive)), []
        broken = LlmError(ErrorCategory.INVALID_RESPONSE, retryable=False)

        async def run(turns: list[Any]) -> Any:
            kept.clear()
            self.run_model = RunModel(Broker(turns), self.llm, sleep=no_sleep)
            return await review(self.archive, logs, self.run_model, kept.append, workers=1)
        counts = await run([broken, *[answer()] * 29])
        self.assertEqual((counts["failed"], counts["safe"], len(kept)), (1, 29, 29))
        counts = await run([*[broken] * 9, answer(), *[broken] * 30])
        self.assertEqual((counts["failed"], counts["safe"]), (19, 1))
        counts = await run([answer(), LlmError(ErrorCategory.API_QUOTA_EXHAUSTED)])
        self.assertEqual((counts.total(), len(kept)), (2, 1))
        self.assertIsNotNone(self.run_model.halted)

    def test_the_record(self) -> None:
        (self.reviews / NAME).write_bytes(b'[1]\n{"sha256": "a", "verdict": "safe", "ru')
        with writer(self.reviews) as add:
            add({"sha256": "b", "verdict": "safe", "rules": RULES})
            add({"sha256": "a", "verdict": "safe", "rules": RULES})
            add({"sha256": "a", "verdict": "private", "rules": RULES})
            with self.assertRaisesRegex(cli.ConfigError, "another review"), writer(self.reviews):
                pass
        records = read_records(self.reviews)
        self.assertEqual({sha: verdict_of(r) for sha, r in records.items()},
                         {"a": Verdict.PRIVATE, "b": Verdict.SAFE})
        for wrong in (None, {}, "safe", {"verdict": "safe", "rules": RULES - 1},
                      {"verdict": "fine", "rules": RULES}, {"verdict": ["safe"], "rules": RULES}):
            self.assertIsNone(verdict_of(wrong))
        self.assertEqual(read_records(self.tmp / "nothing"), {})
        self.assertEqual(strictest([Verdict.SAFE, None, Verdict.UNCLEAR]), None)
        self.assertEqual(strictest([None, Verdict.PRIVATE]), Verdict.PRIVATE)

    async def command(self, broker: Broker | None, *arguments: str) -> tuple[int, str]:
        settings = self.configuration.settings
        settings.storage.reviews_dir = self.reviews
        args = cli.build_parser().parse_args([
            "review-call-logs", *arguments, "--llm-provider", "anthropic", "--llm-backend", "api",
            "--llm-model", "fixture-model"])
        connect = mock.Mock(return_value=broker)
        out = io.StringIO()
        with (mock.patch.object(cli, "load_settings", return_value=settings),
              mock.patch.object(cli, "collector_problems", return_value=[]),
              mock.patch.object(cli.BrokerClient, "connect", connect),
              contextlib.redirect_stdout(out)):
            code = await cli._review(args)
        self.agent = connect.call_args.args[2] if connect.called else None
        return code, out.getvalue()

    async def test_the_command(self) -> None:
        self.enterContext(mock.patch.dict(
            "os.environ", {preflight.LIVE_VARIABLE: preflight.LIVE_VALUE}))
        secret = "1217 Private Name Lane"
        names = [self.save("a-pd", f"{HARMLESS}{secret} {n}") for n in range(3)]
        names.append(self.save("b-pd", HARMLESS))
        code, text = await self.command(None)
        self.assertEqual((code, self.agent), (0, None))
        self.assertIn("4 call logs of 2 departments are saved. 4 have no verdict yet", text)
        self.assertIn("nothing was reviewed", text)

        turns = [answer(), answer(private_name="yes", home_address="yes")]
        code, text = await self.command(Broker(turns), "--live", "--limit", "2", "--workers", "1")
        self.assertEqual((code, self.agent), (0, "reviewer"), text)
        self.assertIn("at the same time: 1", text)
        self.assertIn(
            "this review: 1 safe, 0 unclear, 1 private. Model tokens: 20 input, 10 output", text)
        self.assertIn("private: 1 of 1 departments (1 home_address, 1 private_name)", text)
        self.assertIn("review complete", text)
        record = (self.reviews / NAME).read_text()
        self.assertNotIn(secret, record + text)  # Verdicts never repeat what is private.
        self.assertEqual(set(read_records(self.reviews)), {names[0], names[3]})

        quota = LlmError(ErrorCategory.API_QUOTA_EXHAUSTED)
        code, text = await self.command(Broker([answer(), quota]), "--live", "--workers", "1")
        self.assertEqual(code, 4)
        self.assertIn("1 of these have no verdict. Run it again", text)
        code, text = await self.command(
            Broker([answer()]), "--live", "--workers", "1", "--department", "a-pd")
        self.assertEqual(code, 0)
        code, text = await self.command(Broker([]), "--live")
        self.assertEqual((code, self.agent), (0, None))
        self.assertIn("nothing is left", text)
        code, text = await self.command(Broker([answer()] * 4), "--live", "--again", "--limit", "1")
        self.assertIn("this review: 1 safe", text)

        code, text = await self.command(None, "--sample", "2")
        (folder,) = (self.reviews / "samples").iterdir()
        rows = list(csv.DictReader(io.StringIO((folder / "sample.csv").read_text())))
        key = list(csv.DictReader(io.StringIO((folder / "sample-key.csv").read_text())))
        self.assertEqual(len(rows), 3 if any(r["verdict"] != "safe" for r in key) else 2)
        self.assertNotIn("private_name", (folder / "sample.csv").read_text())
        self.assertEqual({row["department"] for row in rows}, {"a-pd", "b-pd"})
        for wrong in (["--sample", "1", "--live"], ["--limit", "0"]):
            with self.assertRaises(cli.ConfigError):
                await self.command(None, *wrong)
