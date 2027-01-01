"""Other models and efforts for a random share of the departments."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import random
from collections import Counter
from pathlib import Path
from typing import Any
from unittest import mock

from pydantic import ValidationError

from police_archive import cli
from police_archive.config import ConfigError, Mode, ModelExperiment
from police_archive.llm.base import Decision, ErrorCategory, LlmError
from police_archive.llm.contract import LlmConfig
from police_archive.llm.session import RunModel
from police_archive.orchestration.experiment import Experiment, assign, begun, parse_setting
from police_archive.orchestration.experiment_report import (
    Worked,
    csv_text,
    against,
    gather,
    sample,
    write_report,
)
from police_archive.orchestration.runner import run_collection
from police_archive.security.preflight import SecurityConfigurationError
from police_archive.storage.queue import ADDRESS_ONLY
from tests.support.fakes import ALPHAVILLE, OfflineCase, RuleModel, html

C = ErrorCategory
BASE = LlmConfig(provider="anthropic", backend="cli", model="claude-sonnet-5-6", effort="medium",
                 max_concurrency=8)
MEDIUM, HIGH = "claude-sonnet-5-6:medium", "claude-sonnet-5-6:high"
OPUS, OPUS_HIGH = "claude-opus-5-6:medium", "claude-opus-5-6:high"
FIRST, SECOND, THIRD = (f"2026123{n}T000000Z-0000000{n}" for n in range(3))


def experiment(**shares: float) -> Experiment:
    names = {"high": HIGH, "opus": OPUS, "opus_high": OPUS_HIGH}
    return Experiment(BASE, tuple(
        (parse_setting(names[name], BASE), share) for name, share in shares.items()))


def log_of(runs: Path, run: str, department: str, *events: dict[str, Any]) -> None:
    path = runs / run / "logs" / f"{department}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events))


def start(setting: str | None = None, drawn: bool | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {"event": "job_started", "status": "backfill"}
    if setting:
        event["model"], event["effort"] = setting.split(":")
    return event | ({"drawn": drawn} if drawn else {})


ANSWER = {"event": "decision", "count": 1}


class AssignmentTests(OfflineCase):
    def test_the_shares_are_kept_and_an_id_always_gets_the_same(self) -> None:
        trial = experiment(high=0.06, opus=0.06, opus_high=0.06)
        ids = [f"town-{n}-pd" for n in range(20_000)]
        got = Counter(trial.draw(item).setting for item in ids)
        for name, share in ((HIGH, 0.06), (OPUS, 0.06), (OPUS_HIGH, 0.06), (MEDIUM, 0.82)):
            self.assertAlmostEqual(got[name] / len(ids), share, delta=0.01)
        again = experiment(high=0.06, opus=0.06, opus_high=0.06)
        self.assertEqual([trial.draw(i) for i in ids[:500]], [again.draw(i) for i in ids[:500]])

    def test_only_new_departments_take_part_and_the_others_keep_theirs(self) -> None:
        runs = self.archive / "runs"
        log_of(runs, FIRST, "old", start(), ANSWER)
        log_of(runs, FIRST, "opus", start(OPUS, True), {"event": "page"}, ANSWER)
        log_of(runs, FIRST, "control", start(MEDIUM, True), ANSWER)
        log_of(runs, FIRST, "removed", start(OPUS_HIGH, True), ANSWER)
        log_of(runs, FIRST, "later-without", start(OPUS, True), ANSWER)
        log_of(runs, SECOND, "later-without", start(MEDIUM), ANSWER)
        # Not one answer, such as after a limit or when no page opened: the model did nothing yet.
        log_of(runs, SECOND, "unanswered", start(MEDIUM, True), {"event": "llm_error"})
        log_of(runs, SECOND, "opus", start(OPUS, True))
        (runs / SECOND / "logs/torn.jsonl").write_text('{"event": "job_sta')
        (runs / SECOND / "logs/empty.jsonl").write_text("")
        (runs / "strange/logs").mkdir(parents=True)
        (runs / "strange/logs/new.jsonl").write_text(f"{json.dumps(start())}\n{json.dumps(ANSWER)}")

        names = ["old", "opus", "control", "removed", "later-without", "unanswered", "torn",
                 "empty", "new"]
        trial = experiment(high=0.9)  # Nearly everything that is drawn now.
        trial = Experiment(BASE, (*trial.others, (parse_setting(OPUS, BASE), 0.0)))
        with mock.patch.object(Experiment, "draw", lambda self, _: self.others[0][0]):
            got = assign(trial, BASE, names, runs)
        self.assertEqual({name: (item.llm.setting, item.drawn) for name, item in got.items()}, {
            "old": (MEDIUM, False), "opus": (OPUS, True), "control": (MEDIUM, True),
            "removed": (MEDIUM, False), "later-without": (MEDIUM, False),
            "unanswered": (HIGH, True), "torn": (HIGH, True), "empty": (HIGH, True),
            "new": (HIGH, True)})
        self.assertEqual(assign(None, BASE, ["opus"], runs)["opus"].llm, BASE)

    def test_configuration(self) -> None:
        for wrong in ({"baseline": "claude-sonnet-5-6", "shares": {}},
                      {"baseline": MEDIUM, "shares": {"claude-opus-5-6:great": 0.1}},
                      {"baseline": MEDIUM, "shares": {MEDIUM: 0.1}},
                      {"baseline": MEDIUM, "shares": {HIGH: 0.5, OPUS: 0.5}},
                      {"baseline": MEDIUM, "shares": {HIGH: -0.1}}):
            with self.subTest(wrong), self.assertRaises(ValidationError):
                ModelExperiment.model_validate(wrong)


class ManyModels(RuleModel):
    """Knows who asks. `broken` are settings that fail, with what."""

    def __init__(self, broken: dict[str, LlmError] | None = None) -> None:
        super().__init__()
        self.broken = broken or {}
        self.asked: list[str] = []

    async def decide(self, observation: str, other: LlmConfig | None = None) -> Decision:
        name = (other or BASE).setting
        self.asked.append(name)
        if error := self.broken.get(name):
            raise error
        decision = await super().decide(observation)
        return decision.model_copy(update={
            "model": name.split(":")[0], "api_equivalent_cost_usd": 0.5})


class RunTests(OfflineCase):
    llm = BASE
    departments = [
        ALPHAVILLE | {"id": f"dept-{n}", "seed_urls": [f"https://pd{n}.example.org/logs"],
                      "approved_hosts": [f"pd{n}.example.org"], "third_party_hosts": []}
        for n in range(12)
    ]

    def setUp(self) -> None:
        super().setUp()
        for n in range(12):
            self.upstream.replies[f"https://pd{n}.example.org/logs"] = html("<p>nothing</p>")
        self.model = ManyModels()
        self.trial = experiment(high=0.3, opus=0.3)
        self.expected = {item["id"]: self.trial.draw(item["id"]).setting
                         for item in self.departments}
        assert len(set(self.expected.values())) == 3

    async def collect(self, trial: Experiment | None, run: str = FIRST) -> dict[str, Any]:
        return await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL,
            self.dependencies(), 4, run, experiment=trial)

    async def test_each_department_uses_its_setting_and_it_is_recorded(self) -> None:
        summary = await self.collect(self.trial)
        self.assertEqual({k: f"{d['llm']['model']}:{d['llm']['effort']}"
                          for k, d in summary["departments"].items()}, self.expected)
        for name, item in summary["departments"].items():
            self.assertEqual(item["llm"]["answers"],
                             {self.expected[name]: item["usage"]["agent_turns"]})
            self.assertEqual(set(item["llm"]["actual_models"]),
                             {self.expected[name].split(":")[0]})
            self.assertEqual(item["llm"]["api_equivalent_estimate_usd"],
                             item["usage"]["agent_turns"] / 2)
            self.assertTrue(item["llm"]["drawn"])
        run = self.archive / "runs" / summary["run_id"]
        for name, setting in self.expected.items():
            first = json.loads((run / f"logs/{name}.jsonl").read_text().splitlines()[0])
            self.assertEqual((f"{first['model']}:{first['effort']}", first["drawn"]),
                             (setting, True))
            saved = json.loads((run / f"department-results/{name}.json").read_text())
            self.assertEqual(saved["llm"], summary["departments"][name]["llm"])
        self.assertEqual(
            {k: v["answers"] for k, v in summary["llm"]["by_setting"].items()},
            Counter(self.model.asked))
        self.assertEqual((summary["requested_model"], summary["effort"], summary["experiment"]),
                         ("claude-sonnet-5-6", "medium",
                          {"baseline": MEDIUM, "shares": {HIGH: 0.3, OPUS: 0.3}}))
        self.assertIn("Answers of claude-opus-5-6:medium", (run / "summary.md").read_text())

        # Going on, also with other shares, leaves each with what it had.
        later = await self.collect(experiment(high=0.0, opus=0.9), SECOND)
        self.assertEqual({k: f"{d['llm']['model']}:{d['llm']['effort']}"
                          for k, d in later["departments"].items()}, self.expected)
        good, left_out = gather(self.archive)
        self.assertEqual(({item.department: item.setting for item in good}, left_out),
                         (self.expected, 0))
        # A run without it makes them useless for the comparison.
        await self.collect(None, THIRD)
        self.assertEqual(gather(self.archive), ([], 12))

    async def test_without_an_experiment_the_model_is_recorded_too(self) -> None:
        summary = await self.collect(None)
        self.assertEqual(set(self.model.asked), {MEDIUM})
        self.assertIsNone(summary["experiment"])
        for item in summary["departments"].values():
            self.assertEqual((item["llm"]["model"], item["llm"]["effort"], item["llm"]["drawn"]),
                             ("claude-sonnet-5-6", "medium", False))

    async def test_a_limit_of_one_model_does_not_stop_the_run(self) -> None:
        self.model = ManyModels({OPUS: LlmError(C.SUBSCRIPTION_EXHAUSTED, retry_after=9000)})
        summary = await self.collect(self.trial)
        self.assertEqual({d["stop_reason"] for d in summary["departments"].values()}, {"finished"})
        self.assertEqual(summary["llm"]["dropped_settings"], {OPUS: "subscription_exhausted"})
        self.assertEqual((summary["llm"]["halted_by"], summary["llm"]["pauses"]), (None, 0))
        good, _ = gather(self.archive)
        self.assertEqual({item.setting for item in good}, {MEDIUM, HIGH})
        opus = [name for name, setting in self.expected.items() if setting == OPUS]
        for name in opus:
            self.assertEqual(set(summary["departments"][name]["llm"]["answers"]), {MEDIUM})

    async def test_later_departments_of_a_dropped_setting_no_longer_take_part(self) -> None:
        self.model = ManyModels({OPUS: LlmError(C.UNSUPPORTED_MODEL_OR_EFFORT)})
        summary = await run_collection(
            self.configuration, self.configuration.departments, Mode.BACKFILL,
            self.dependencies(), 1, FIRST, experiment=self.trial)
        opus = [summary["departments"][name]["llm"]
                for name, setting in self.expected.items() if setting == OPUS]
        self.assertEqual([(item["model"], item["drawn"]) for item in opus],
                         [("claude-opus-5-6", True),
                          *[("claude-sonnet-5-6", False)] * (len(opus) - 1)])
        self.assertGreater(len(opus), 1)
        self.assertEqual(self.model.asked.count(OPUS), 1)


class FallbackTests(OfflineCase):
    """What a failure of another setting means, on a clock that only waiting moves."""

    def plan(self, fails: Any, longest: float = 21_600) -> RunModel:
        self.now, self.asked, self.said = 0.0, [], []
        case = self

        class Client:
            async def decide(self, _: str, other: LlmConfig | None = None) -> Decision:
                name = (other or BASE).setting
                case.asked.append(name)
                if error := fails(name, case.now):
                    raise error
                return Decision(calls=[])

        async def sleep(seconds: float) -> None:
            self.now += seconds

        return RunModel(Client(), BASE, max_pause=longest, sleep=sleep, say=self.said.append,
                        clock=lambda: self.now, jitter=lambda: 0.0)

    async def ask(self, model: RunModel) -> Counter[str]:
        own = model.for_department(parse_setting(OPUS, BASE))
        await own.decide("{}")
        return own.answers

    async def test_a_limit_for_everyone_is_waited_for_and_the_setting_stays(self) -> None:
        model = self.plan(lambda _, now: LlmError(C.SUBSCRIPTION_EXHAUSTED, retry_after=3600)
                           if now < 3600 else None)
        self.assertEqual(await self.ask(model), {OPUS: 1})
        self.assertEqual(self.asked, [OPUS, MEDIUM, OPUS])
        self.assertEqual((model.dropped, model.report()["pauses"]), ({}, 1))

    async def test_a_limit_found_by_another_department_meanwhile(self) -> None:
        """Opus fails while the run already waits. That says nothing about Opus."""
        def fails(name: str, now: float) -> LlmError | None:
            if now:
                return None
            model._pause(LlmError(C.SUBSCRIPTION_EXHAUSTED, retry_after=600))
            return LlmError(C.SUBSCRIPTION_EXHAUSTED, retry_after=600)

        model = self.plan(fails)
        self.assertEqual(await self.ask(model), {OPUS: 1})
        self.assertEqual((self.asked, model.dropped), ([OPUS, OPUS], {}))

    async def test_a_setting_that_is_refused_is_dropped_and_not_asked_again(self) -> None:
        for category in (C.UNSUPPORTED_MODEL_OR_EFFORT, C.INVALID_CONFIGURATION,
                         C.SUBSCRIPTION_EXHAUSTED):
            with self.subTest(category):
                model = self.plan(
                    lambda name, _, why=category: LlmError(why) if name == OPUS else None)
                self.assertEqual(await self.ask(model), {MEDIUM: 1})
                self.assertEqual(await self.ask(model), {MEDIUM: 1})
                self.assertEqual(self.asked, [OPUS, MEDIUM, MEDIUM])
                self.assertEqual((len(self.said), model.halted), (1, None))

    async def test_what_concerns_everyone_still_ends_the_run(self) -> None:
        for category, asked in ((C.AUTHENTICATION_FAILURE, [OPUS]),
                                (C.UNSUPPORTED_MODEL_OR_EFFORT, [OPUS, MEDIUM])):
            with self.subTest(category):
                model = self.plan(lambda *_, why=category: LlmError(why))
                with self.assertRaises(LlmError):
                    await self.ask(model)
                self.assertEqual(self.asked, asked)
                self.assertIsNotNone(model.halted)

    async def test_a_moment_of_trouble_changes_nothing(self) -> None:
        model = self.plan(lambda _, now: None if now else LlmError(C.TRANSIENT_FAILURE))
        self.assertEqual(await self.ask(model), {OPUS: 1})


class ReportTests(OfflineCase):
    def result(self, run: str, department: str, setting: str, urls: list[str],
               reason: str = "finished", answers: dict[str, int] | None = None) -> None:
        folder = self.archive / "runs" / run
        (folder / "department-results").mkdir(parents=True, exist_ok=True)
        (folder / "summary.json").write_text(json.dumps({"experiment": {"baseline": MEDIUM}}))
        model, effort = setting.split(":")
        (folder / f"department-results/{department}.json").write_text(json.dumps({
            "department_id": department, "stop_reason": reason,
            "usage": {"agent_turns": 4, "pages": 2, "input_tokens": 1000, "output_tokens": None},
            "llm": {"model": model, "effort": effort, "drawn": True, "actual_models": {},
                    "answers": {setting: 4} if answers is None else answers,
                    "api_equivalent_estimate_usd": 0.1},
            "resources": [{"source_url": url, "classification": "newsletter", "label": "=1+1"}
                          for url in urls]}))
        log_of(self.archive / "runs", run, department, start(setting, True), ANSWER)

    def test_what_counts(self) -> None:
        site = "https://a.example/"
        self.result(FIRST, "a", MEDIUM, [site + "1"], "time_limit")
        self.result(SECOND, "a", MEDIUM, [site + "1", site + "2"])
        self.result(FIRST, "b", OPUS, [], "stalled")
        self.result(FIRST, "mixed", OPUS, [site], answers={OPUS: 1, MEDIUM: 1})
        self.result(FIRST, "nobody", OPUS, [], "no_accessible_source", answers={})
        folder = self.archive / "US/CA/a"
        folder.mkdir(parents=True)
        (folder / "left-out.json").write_text(json.dumps({"files": {
            str(n): {"url": site + str(n), "why": why, "classification": "meeting_minutes",
                     "label": "M"} for n, why in ((7, ADDRESS_ONLY), (8, "left_out"))}}))
        (folder / "queue.json").write_text(json.dumps({"files": [
            {"url": site + "9", "classification": "incident_log", "label": None}]}))
        good, left_out = gather(self.archive)
        path, text = write_report(self.archive, MEDIUM, 50, random.Random(1))
        self.assertEqual(left_out, 1)
        by = {item.department: item for item in good}
        self.assertEqual(set(by), {"a", "b"})
        self.assertEqual(sorted(item["url"] for item in by["a"].records.values()),
                         [site + n for n in "1279"])
        self.assertEqual((by["a"].reason, by["a"].usage["agent_turns"], by["a"].cost),
                         ("finished", 8, 0.2))
        for line in (f"|  | {MEDIUM} | {OPUS} |", "| Departments | 1 | 1 |",
                     "| Records, average | 4.0 | 0.0 |", "| Stalled | 0% | 100% |",
                     "| Cost at API prices per 100 records | $5.000 | - |",
                     "| meetings | 100% | 0% |", "Too few departments"):
            self.assertIn(line, text)
        self.assertEqual({item.name for item in path.iterdir()},
                         {"report.md", "sample.csv", "sample-key.csv", "departments.json"})

    def test_the_sample_is_mixed_and_does_not_tell(self) -> None:
        groups = {
            name: [Worked(f"{mark}{n}", name, name.split(":")[0], records={
                f"{n}-{m}": {"url": f"https://x/{n}/{m}", "kind": "newsletter", "label": "L"}
                for m in range(n % 3)}) for n in range(60)]
            for name, mark in ((MEDIUM, "s"), (OPUS, "o"))}
        rows, key = sample(groups, 20, random.Random(3))
        self.assertEqual((len(rows), len(key)), (41, 41))
        self.assertEqual(len({row[1] for row in rows[1:]}), 40)  # Each of another department.
        owners = [name for _, name in key[1:]]
        self.assertEqual(Counter(owners), {MEDIUM: 20, OPUS: 20})
        self.assertGreater(sum(a != b for a, b in zip(owners, owners[1:], strict=False)), 5)
        for row, (number, name) in zip(rows[1:], key[1:], strict=True):
            self.assertEqual((row[0], str(row[1])[0]), (number, "s" if name == MEDIUM else "o"))
        self.assertNotIn("claude", csv_text(rows))
        cells = next(csv.reader(io.StringIO(csv_text([["=cmd()", " +1", "a\n=b", None, "ok"]]))))
        self.assertEqual(cells, ["'=cmd()", "'+1", "a =b", "", "ok"])

    def test_the_interval(self) -> None:
        choose = random.Random(5)
        base = [int(choose.lognormvariate(3, 1.5)) for _ in range(800)]
        same = against([int(choose.lognormvariate(3, 1.5)) for _ in range(800)], base)
        twice = against([2 * int(choose.lognormvariate(3, 1.5)) for _ in range(800)], base)
        assert same and twice
        self.assertTrue(same[1] < 1 < same[2])
        self.assertTrue(1.5 < twice[1] < twice[0] < twice[2] < 2.6)
        self.assertIsNone(against([1], base))

    def test_without_any(self) -> None:
        with self.assertRaisesRegex(ConfigError, "no department"):
            write_report(self.archive, MEDIUM, 5)


class CommandTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        run = self.configuration.settings.run.model_copy(update={
            "model_experiment": ModelExperiment(baseline=MEDIUM, shares={HIGH: 0.5, OPUS: 0.4})})
        self.configuration = self.configuration.model_copy(update={
            "settings": self.configuration.settings.model_copy(update={"run": run})})
        self.model = ManyModels()
        self.checked: list[str] = []
        self.refuse = ""

    async def collect(self, *more: str, model: str = "claude-sonnet-5-6") -> str:
        arguments = cli.build_parser().parse_args([
            "collect", "--live", "--mode", "backfill", "--llm-provider", "anthropic",
            "--llm-backend", "cli", "--llm-model", model, "--llm-effort", "medium", *more])

        async def check(other: LlmConfig) -> str:
            self.checked.append(other.setting)
            if other.setting == self.refuse:
                raise LlmError(C.UNSUPPORTED_MODEL_OR_EFFORT)
            return "subscription"

        self.services = mock.Mock(
            gateway=self.gateway_client(), broker=mock.Mock(check=check, decide=self.model.decide),
            scanner=self.scanner, extractor=self.extractor, authentication="subscription",
            aclose=mock.AsyncMock(), problems=mock.AsyncMock(return_value=[]))
        said = io.StringIO()
        with (
            mock.patch.object(cli, "require_live_opt_in"),
            mock.patch.object(cli, "collector_problems", return_value=[]),
            mock.patch.object(cli, "load_configuration", return_value=self.configuration),
            mock.patch.object(cli, "LiveServices", return_value=self.services),
            contextlib.redirect_stdout(said),
        ):
            await cli._collect(arguments)
        return said.getvalue()

    def latest(self) -> dict[str, Any]:
        path = max((self.archive / "runs").glob("*/summary.json"), key=lambda p: p.stat().st_mtime)
        summary: dict[str, Any] = json.loads(path.read_text())
        return summary

    async def test_it_is_on_for_the_baseline_only(self) -> None:
        said = await self.collect()
        self.assertIn(f"50% get {HIGH}, 40% get {OPUS}", said)
        self.assertEqual(self.checked, [HIGH, OPUS])
        self.assertEqual(self.latest()["experiment"]["shares"], {HIGH: 0.5, OPUS: 0.4})
        self.assertGreater(len(set(self.model.asked)), 1)
        for more, model in ((["--no-experiment"], "claude-sonnet-5-6"), ([], "claude-opus-5-6")):
            self.checked.clear()
            said = await self.collect(*more, model=model)
            self.assertEqual((self.checked, self.latest()["experiment"]), ([], None))
            self.assertEqual("model experiment: off" in said, not more)

    async def test_a_setting_that_cannot_be_used_is_found_before_the_start(self) -> None:
        self.refuse = OPUS
        with self.assertRaises(SecurityConfigurationError) as caught:
            await self.collect()
        self.assertIn("--no-experiment", caught.exception.problems[0])
        self.services.aclose.assert_awaited_once()
        self.assertFalse(list((self.archive / "runs").glob("*")))

    def test_the_report_command(self) -> None:
        arguments = cli.build_parser().parse_args(["model-report", "--sample", "3"])
        said = io.StringIO()
        with (
            mock.patch.object(cli, "load_settings", return_value=self.configuration.settings),
            mock.patch.object(cli, "write_report", return_value=(Path("x"), "text")) as write,
            contextlib.redirect_stdout(said),
        ):
            self.assertEqual(cli._model_report(arguments), 0)
        write.assert_called_once_with(self.archive, MEDIUM, 3)
        self.assertIn("Judge sample.csv before", said.getvalue())

    def test_logs_of_an_unfinished_run_are_enough(self) -> None:
        log_of(self.archive / "runs", THIRD, "x", start(OPUS, True), ANSWER)
        self.assertEqual(begun(self.archive / "runs")["x"]["model"], "claude-opus-5-6")
