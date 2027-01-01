"""Releases, builds and starts by the "archival" command, in temporary folders. Docker and every other program is replaced by a record."""
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import os
import tarfile
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from .support import INFRASTRUCTURE

from host_core import Refused

FIRST, SECOND = "1" * 40, "2" * 40
CLI = "ARCHIVE_LLM_PROVIDER=openai\nARCHIVE_LLM_BACKEND=cli\n"
MODELS = "default = claude\nclaude = anthropic cli claude-sonnet-5-6\ncodex = openai cli gpt-6.2-sol medium\n"
LIVE = "POLICE_ARCHIVE_LIVE=I-AM-AUTHORIZED-TO-COLLECT\n"


class HostCommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        loader = importlib.machinery.SourceFileLoader("archival_command", str(INFRASTRUCTURE / "host/archival"))
        with mock.patch("sys.dont_write_bytecode", True), mock.patch("sys.path", list(__import__("sys").path)):
            self.host = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(self.host)
        self.real_containers = self.host.containers
        self.host.THEN_STOP = self.root / "run/then-stop"
        for name in ("CONFIG", "DATA", "RELEASES", "CURRENT", "STATE", "INCOMING", "LOGS"):
            path = self.root / name.lower()
            path.mkdir()
            setattr(self.host, name, path)
        for path in (self.host.CONFIG / "police", self.host.DATA / "police/config"):
            path.mkdir(parents=True)
        self.settings(CLI + LIVE)
        self.composed, self.extra = [], []
        services = self.services = {name: {"image": "x"} for name in ("browser", "gateway", "collector", "processor", "test", "clamd")}
        services["llm-openai-cli"] = {"build": {"args": {"CLI_NAME": "codex", "CLI_SHA256": "b" * 64}}}
        for name, value in {
            "need_volume": lambda: None, "enough_space": lambda: None, "fetch_images": lambda images: None, "containers": lambda *a, **k: [],
            "check_policy": lambda project, release: {"services": services}, "run": lambda *a, **k: mock.Mock(stdout="PINS=1\n", returncode=0),
            "compose": lambda project, *arguments, **options: self.composed.append(arguments) or self.extra.append(options.get("extra")),
        }.items():
            setattr(self.host, name, value)

    def settings(self, text):
        (self.host.CONFIG / "police/compose.env").write_text(text)

    def call(self, function, **arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            function(Namespace(**arguments))
        return output.getvalue()

    def install(self, commit):
        source = self.root / "source"
        for name in ("police-archival/config/departments.example.yaml", "police-archival/config/deployment-attestation.example.yaml", "images/pins.py"):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(commit)
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as tar:
            for name in ("police-archival", "images"):
                tar.add(source / name, name)
        checksum = hashlib.sha256(packed.getvalue()).hexdigest()
        incoming = self.host.INCOMING / checksum
        incoming.mkdir()
        (incoming / "1.part").write_bytes(__import__("base64").b64encode(packed.getvalue()))
        unpack = tarfile.TarFile.extractall   # macOS brings a Python that does not know "filter" yet. The instance has 3.12.
        with mock.patch.object(tarfile.TarFile, "extractall", lambda tar, path, members, filter: unpack(tar, path, members)):
            self.call(self.host.install_release, project="police", commit=commit, sha256=checksum, parts=1)
        return self.host.CURRENT / "police/police-archival/vendor/codex"

    def build(self, *services):
        return self.call(self.host.build, project="police", service=list(services))

    def up(self, *profiles):
        self.composed.clear()
        self.call(self.host.up, project="police", profile=list(profiles) or None, alongside=False)
        return [argument for argument in self.composed[-1] if argument.startswith("--profile")]

    def test_periods_need_a_built_release_and_no_running_job(self):
        self.install(FIRST)
        with self.assertRaisesRegex(Refused, "not built"):
            self.call(self.host.redo_periods, project="police", dry_run=True)
        self.build()
        self.host.compose = lambda project, *arguments, **options: self.composed.append(arguments) or mock.Mock(stdout="1 likely\x1b[31m\n")
        self.assertNotIn("\x1b", self.call(self.host.redo_periods, project="police", dry_run=True))
        self.assertEqual(self.composed[-1][-3:], ("collector", "periods", "--dry-run"))
        self.assertIn("--no-deps", self.composed[-1])
        self.host.containers = lambda *a, **k: [{"Names": "job"}]
        with self.assertRaisesRegex(Refused, "a collection is running"):
            self.call(self.host.redo_periods, project="police", dry_run=False)

    def test_the_model_report_also_works_during_a_collection(self):
        self.install(FIRST)
        with self.assertRaisesRegex(Refused, "not built"):
            self.call(self.host.model_report, project="police", sample=50)
        self.build()
        self.host.containers = lambda *a, **k: [{"Names": "job"}]
        answer = mock.Mock(returncode=0, stdout="| 1 |\x1b[31m\nwritten to /data/archive/model-reports/x\n", stderr="")
        self.host.compose = lambda project, *arguments, **options: self.composed.append(arguments) or answer
        said = self.call(self.host.model_report, project="police", sample=7)
        self.assertNotIn("\x1b", said)
        self.assertIn(f"written to {self.host.DATA}/police/archive/model-reports/x", said)
        self.assertEqual(self.composed[-1][-4:], ("collector", "model-report", "--sample", "7"))
        self.assertIn("--no-deps", self.composed[-1])
        answer.returncode, answer.stderr = 2, "noise\nerror: no department has ended yet\n"
        with self.assertRaisesRegex(Refused, "no department has ended yet"):
            self.call(self.host.model_report, project="police", sample=7)
        with self.assertRaisesRegex(Refused, "only police"):
            self.call(self.host.model_report, project="curriculum", sample=7)

    def test_the_codex_program_moves_on_to_the_next_release(self):
        codex = self.install(FIRST)
        self.assertIn("vendor/codex is missing", self.build())
        with self.assertRaisesRegex(Refused, "llm-openai-cli is not built"):
            self.up()
        codex.parent.mkdir()
        codex.write_text("program")
        self.assertIn("llm-openai-cli", self.build())
        self.assertEqual(self.up(), ["--profile=openai-cli"])
        for commit in (SECOND, SECOND, FIRST):
            self.assertEqual(self.install(commit).read_text(), "program")
            with self.assertRaisesRegex(Refused, "is not built"):   # each release needs its own build
                self.up()
            self.build()
            self.assertEqual(self.up(), ["--profile=openai-cli"])

    def test_every_cli_that_is_set_up_is_built(self):
        """So that changing from one to the other needs no build."""
        self.install(FIRST)
        vendor = self.host.CURRENT / "police/police-archival/vendor"
        vendor.mkdir()
        for name in ("codex", "claude"):
            (vendor / name).write_text("program")
        claude = self.services["llm-anthropic-cli"] = {"build": {"args": {"CLI_NAME": "claude", "CLI_SHA256": ""}}}
        self.assertNotIn("llm-anthropic-cli", self.build())   # no checksum, so it is not set up
        claude["build"]["args"]["CLI_SHA256"] = "a" * 64
        self.assertIn("llm-openai-cli, llm-anthropic-cli", self.build())
        self.assertEqual(self.up(), ["--profile=openai-cli"])
        self.settings(CLI.replace("openai", "anthropic") + LIVE)
        self.assertEqual(self.up(), ["--profile=anthropic-cli"])
        (vendor / "claude").unlink()
        self.assertIn("vendor/claude is missing", self.build())

    def test_departments_arrive_and_are_checked_before_they_count(self):
        def listing(*names):
            return "schema_version: 1\ndepartments:\n" + "".join(f"  - id: {name}\n    name: {name}\n" for name in names)

        def send(text, parts=1, damaged=False):
            packed = gzip.compress(text.encode(), mtime=0)
            checksum = hashlib.sha256(packed).hexdigest()
            (self.host.INCOMING / checksum).mkdir(exist_ok=True)
            (self.host.INCOMING / checksum / "0001.part").write_bytes(__import__("base64").b64encode(packed + b"x" * damaged))
            return self.call(self.host.add_departments, project="police", sha256=checksum, parts=parts)

        target = self.host.DATA / "police/config/departments.yaml"
        target.write_text(listing("one"))
        self.host.current_release = lambda project: Path(FIRST)
        with self.assertRaisesRegex(Refused, "not built"):
            send(listing("two", "three"))
        self.host.write_state("built-police", commit=FIRST)
        gateway = {"Names": "police-archive-gateway-1", "Status": "Up 15 seconds", "Labels": "com.docker.compose.service=gateway"}
        self.host.containers = lambda project=None, jobs=False: [] if jobs else [gateway]
        self.host.time = mock.Mock()
        answer, seen = mock.Mock(returncode=0, stdout="valid: 3 department(s)\n", stderr=""), []
        self.host.compose = lambda project, *words, **options: seen.append(words) or answer
        for options, message in (({"parts": 2}, "1 of 2 parts"), ({"damaged": True}, "checksum")):
            with self.assertRaisesRegex(Refused, message):
                send(listing("two", "three"), **options)
        with mock.patch.object(self.host, "MAX_LIST_BYTES", 20), self.assertRaisesRegex(Refused, "too large"):
            send(listing("two", "three"))
        with mock.patch.object(self.host, "containers", lambda project=None, jobs=False: [gateway]), self.assertRaisesRegex(Refused, "a job"):
            send(listing("two", "three"))
        self.assertEqual(seen, [])
        for answer.returncode, answer.stdout in ((1, "website is not an address"), (1, "valid: 3 department(s)\n"), (0, "valid: 2 department(s)\n")):
            with self.assertRaisesRegex(Refused, "was not changed"):
                send(listing("two", "three"))
        self.assertEqual([path.name for path in target.parent.iterdir()], ["departments.yaml"])
        self.assertEqual(target.read_text(), listing("one"))
        answer.stdout = "valid: 3 department(s)\n"
        seen.clear()
        self.assertIn("added 2 departments. The list has 3 now", send(listing("two", "three")))
        self.assertEqual(target.read_text(), listing("one", "two", "three"))
        self.assertEqual(target.with_name("departments.previous.yaml").read_text(), listing("one"))
        self.assertEqual([words[-3:] for words in seen], [("validate-config", "--config", "/candidate.yaml"), ("restart", "gateway")])
        self.assertEqual(list(self.host.INCOMING.iterdir()), [])
        seen.clear()
        self.assertIn("added 0", send(listing("one", "two")))
        self.assertEqual(seen, [])
        gateway["Status"] = "Restarting (1) 2 seconds ago"
        answer.stdout = "valid: 4 department(s)\n"
        with self.assertRaisesRegex(Refused, "does not run with it"):
            send(listing("four"))

    def job(self, function, project="police", running=(), services=("gateway",), model=None, arguments=(), then_stop=False, no_wayback=False, live=True):
        """The services count as running, and `running` are the jobs beside them."""
        ready = dict.fromkeys(("built", "tested", "verified", "authorized"), True)
        with mock.patch.multiple(self.host, project_states=lambda project: ready, uptime=lambda: 0, read_deadline=lambda: None,
                                 current_release=lambda project: Path("/release"), containers=lambda *a, jobs=False: list(running) if jobs else [{"Names": name} for name in services],
                                 _watch_start=lambda project, name: None,
                                 settings=lambda: {"MAX_RUNTIME_MINUTES": 120, "MAX_EXTENDED_RUNTIME_MINUTES": 240, "STOP_GRACE_MINUTES": 5}):
            self.composed.clear()
            self.extra.clear()
            self.said = self.call(function, project=project, alongside=False, arguments=[*arguments, *["--live"] * live], model=model, then_stop=then_stop, no_wayback=no_wayback)
        return [argument for argument in self.composed[-1] if not str(argument).startswith("archival-job-")]

    def test_each_job_runs_in_its_own_container(self):
        start = ["--profile", "*", "run", "--detach"]
        self.assertEqual(self.job(self.host.collect), [*start, "--no-deps", "-T", "--name", "collector", "collect", "--live"])
        self.assertEqual(self.job(self.host.scout), [*start, "--no-deps", "-T", "--name", "collector", "scout", "--live"])
        with self.assertRaisesRegex(Refused, "no list of agencies"):
            self.job(self.host.find)
        (self.host.DATA / "police/finder/results").mkdir(parents=True)
        (self.host.DATA / "police/finder/agencies.json").write_text("{}")
        (self.host.CONFIG / "police/secrets").mkdir()
        key = self.host.CONFIG / "police/secrets/brave_api_key"
        key.touch()
        with self.assertRaisesRegex(Refused, "no search key"):
            self.job(self.host.find)
        key.with_name("tavily_api_key").write_text("synthetic")   # one of the two is enough
        self.job(self.host.find)
        key.with_name("tavily_api_key").unlink()   # a host that was set up before there were two
        key.write_text("synthetic")
        self.assertEqual(self.job(self.host.find), [*start, "-T", "--name", "finder", "find-websites", "--live"])
        for function in (self.host.scout, self.host.find):
            with self.assertRaisesRegex(Refused, "only police"):
                self.job(function, project="curriculum")
            with self.assertRaisesRegex(Refused, "already running"):
                self.job(function, running=[{"Labels": "com.docker.compose.project=police-archive"}])

    def check(self, at, jobs=(), others=("gateway",)):
        """What the timer does `at` seconds after the start. Returns the programs that it ran."""
        ran = []
        with mock.patch.multiple(self.host, uptime=lambda: at, run=lambda *command, **k: ran.append(command) or mock.Mock(stdout="", returncode=0),
                                 containers=lambda *a, jobs=False, _jobs=jobs: [{"ID": name, "Names": name} for name in (_jobs if jobs else [*_jobs, *others])]):
            self.call(self.host.then_stop, check=True, cancel=False)
        return ran

    def test_the_instance_stops_when_its_job_is_done(self):
        off = [("docker", "stop", "-t", "20", "gateway"), ("systemctl", "poweroff")]
        self.job(self.host.collect)
        self.assertEqual(self.check(9_000), [])   # Nobody asked for it.
        self.job(self.host.collect, then_stop=True)
        self.assertTrue(self.host.THEN_STOP.exists())
        self.assertEqual(self.check(1_000, jobs=["job"]), [])
        self.assertEqual([self.check(at) for at in (1_060, 1_120, 1_350)], [[], [], []])
        self.assertEqual(self.check(1_360), off)

    def test_another_job_begins_the_wait_again(self):
        self.job(self.host.scout, then_stop=True)
        self.assertEqual([self.check(100), self.check(390, jobs=["another"]), self.check(450), self.check(740)], [[]] * 4)
        self.assertEqual(self.check(750)[-1], ("systemctl", "poweroff"))
        self.host.THEN_STOP.write_text("damaged")
        self.assertEqual(self.check(5_000), [])   # It counts from here.
        self.assertEqual(self.check(5_300)[-1], ("systemctl", "poweroff"))

    def test_malware_definitions_are_kept_fresh_in_a_long_run(self):
        running = [{"Labels": "com.docker.compose.project=police-archive,com.docker.compose.service=clamd"}]
        self.host.containers = lambda project=None, jobs=False: running
        self.call(self.host.refresh_definitions)
        self.assertEqual(self.composed, [("run", "--rm", "-T", "clamav-update")])
        self.host.compose = mock.Mock(side_effect=Refused("no answer"))
        with self.assertRaisesRegex(Refused, "no answer"):   # So that the timer's service is shown as failed.
            self.call(self.host.refresh_definitions)
        self.assertIn("not updated", self.host.read_state("definitions")["problem"])
        self.host.compose = mock.Mock()
        self.call(self.host.refresh_definitions)
        self.assertEqual(self.host.read_state("definitions"), {})
        self.host.compose.reset_mock()
        for running in ([], [{"Labels": "com.docker.compose.service=gateway"}]):   # Without a scanner there is nothing to do.
            self.call(self.host.refresh_definitions)
        self.host.compose.assert_not_called()

    def test_nothing_is_stopped_when_docker_gives_no_answer(self):
        self.job(self.host.collect, then_stop=True)
        self.check(100)
        self.host.containers = mock.Mock(side_effect=Refused("docker ps failed"))
        self.host.run, self.host.uptime = mock.Mock(), lambda: 9_000
        with self.assertRaises(Refused):
            self.call(self.host.then_stop, check=True, cancel=False)
        self.host.run.assert_not_called()

    def test_a_planned_stop_can_be_added_and_cancelled(self):
        asked = {"check": False, "cancel": False}
        with self.assertRaisesRegex(Refused, "no job is running"):
            self.call(self.host.then_stop, **asked)
        self.host.containers = lambda *a, **k: [{"ID": "1", "Names": "job"}]
        self.host.stop_containers = lambda items, grace: None
        self.host.settings = lambda: {"STOP_GRACE_MINUTES": 5}
        for cancel in (lambda: self.call(self.host.then_stop, check=False, cancel=True),
                       lambda: self.call(self.host.stop_jobs, all=False, grace_seconds=1),
                       lambda: self.call(self.host.down, project="police")):
            self.assertIn("stops by itself", self.call(self.host.then_stop, **asked))
            self.assertIn("no longer stops", cancel())
            self.assertFalse(self.host.THEN_STOP.exists())
        self.assertIn("nothing to cancel", self.call(self.host.then_stop, check=False, cancel=True))

    def test_a_job_that_did_not_start_plans_no_stop(self):
        with self.assertRaisesRegex(Refused, "already running"):
            self.job(self.host.collect, running=[{"Labels": "com.docker.compose.project=police-archive"}], then_stop=True)
        self.assertFalse(self.host.THEN_STOP.exists())

    def test_check_findings_is_an_authorized_job_without_a_model(self):
        self.models(MODELS)
        with self.assertRaisesRegex(Refused, "--live"):
            self.call(self.host.check_findings, project="police", arguments=[])
        with self.assertRaisesRegex(Refused, "only police"):
            self.job(self.host.check_findings, project="curriculum")
        with self.assertRaisesRegex(Refused, "no finder results"):
            self.job(self.host.check_findings)
        results = self.host.DATA / "police/finder/results"
        results.mkdir(parents=True)
        (results / "one.json").touch()
        with self.assertRaisesRegex(Refused, "already running"):
            self.job(self.host.check_findings, running=[{"Labels": "com.docker.compose.project=police-archive"}])
        self.assertEqual(self.job(self.host.check_findings), [
            "--profile", "*", "run", "--detach", "--no-deps", "-T", "--name", "verifier", "police_archive.lookup.verify", "--live"])
        self.assertEqual(self.extra, [{}])

    def test_the_wayback_job_runs_beside_a_collection(self):
        self.models(MODELS)
        labels = "com.docker.compose.project=police-archive,com.docker.compose.service="
        collecting, submitting = {"Labels": labels + "collector"}, {"Labels": labels + "wayback"}
        with self.assertRaisesRegex(Refused, "set-secret police internet_archive_key"):
            self.job(self.host.wayback)
        with self.assertRaisesRegex(Refused, "only police"):
            self.job(self.host.wayback, project="curriculum")
        secrets = self.host.CONFIG / "police/secrets"
        secrets.mkdir()
        (secrets / "internet_archive_key").write_text("synthetic")
        done = self.job(self.host.wayback, running=[collecting])
        self.assertEqual(done[:8], ["--profile", "*", "run", "--detach", "--no-deps", "-T", "--name", self.composed[-1][7]])
        self.assertRegex(done[7], "^archival-wayback-police-")
        self.assertEqual(done[8:], ["wayback", "police_archive.wayback.submit", "--live"])
        self.assertEqual(self.extra, [{}])   # no model
        with self.assertRaisesRegex(Refused, "already running"):
            self.job(self.host.wayback, running=[collecting, submitting])
        self.job(self.host.collect, running=[submitting], services=("police-archive-gateway-1", "police-archive-llm-anthropic-cli-1"))
        with self.assertRaisesRegex(Refused, "already running"):
            self.job(self.host.collect, running=[submitting, collecting])

    def test_a_review_runs_beside_a_collection_and_a_submission(self):
        self.models(MODELS)
        running = {name: {"Labels": f"com.docker.compose.project=police-archive,com.docker.compose.service={name}"} for name in ("collector", "wayback", "reviewer")}
        services = ("police-archive-gateway-1", "police-archive-llm-anthropic-cli-1")
        done = self.job(self.host.review_call_logs, running=[running["collector"], running["wayback"]], services=services, arguments=["--workers", "4"])
        self.assertRegex(done[7], "^archival-review-police-")
        self.assertEqual(done[8:], ["reviewer", "review-call-logs", "--workers", "4", "--live"])
        self.assertEqual(self.extra[-1]["ARCHIVE_LLM_BACKEND"], "cli")   # it uses a model
        self.assertIn("sudo archival logs police --review", self.said)
        with self.assertRaisesRegex(Refused, "already running"):
            self.job(self.host.review_call_logs, running=[running["reviewer"]], services=services)
        with self.assertRaisesRegex(Refused, "only police"):
            self.job(self.host.review_call_logs, project="curriculum")
        self.job(self.host.collect, running=[running["reviewer"]], services=services, no_wayback=True)
        (self.host.CONFIG / "police/secrets").mkdir()
        (self.host.CONFIG / "police/secrets/internet_archive_key").write_text("synthetic")
        self.job(self.host.wayback, running=[running["reviewer"]])

    def test_a_collection_starts_the_wayback_job(self):
        self.models(MODELS)
        services = ("police-archive-gateway-1", "police-archive-llm-anthropic-cli-1")

        def started(**more):
            self.job(self.host.collect, services=services, **more)
            return [list(command[8:]) for command in self.composed if "run" in command]
        self.assertEqual([command[0] for command in started()], ["collector"])   # no key: the collection runs all the same
        self.assertIn("nothing is submitted to the Wayback Machine: no key", self.said)
        (self.host.CONFIG / "police/secrets").mkdir()
        (self.host.CONFIG / "police/secrets/internet_archive_key").write_text("synthetic")
        both = started(arguments=["--department", "x-pd"], then_stop=True)
        self.assertEqual(both[1], ["wayback", "police_archive.wayback.submit", "--live"])   # nothing meant for the collector
        self.assertEqual(len(both), 2)
        self.assertEqual(len(started(no_wayback=True)), 1)
        self.assertEqual(len(started(live=False)), 1)
        running = {"Labels": "com.docker.compose.project=police-archive,com.docker.compose.service=wayback"}
        self.assertEqual(len(started(running=[running])), 1)
        self.assertIn("running already", self.said)

    def test_a_short_submission_shows_its_result(self):
        answers = lambda *command, **k: mock.Mock(stdout="3 addresses\nnothing was sent. Add --live" if command[1] == "logs" else "Exited (0) 1 second ago", stderr="")
        with mock.patch.object(self.host, "run", answers), mock.patch.object(self.host.time, "sleep"):
            self.watch()

    def models(self, text):
        (self.host.CONFIG / "police/models.conf").write_text(text)

    def test_models_are_all_kept_ready(self):
        self.install(FIRST)
        vendor = self.host.CURRENT / "police/police-archival/vendor"
        vendor.mkdir()
        (vendor / "claude").write_text("program")
        self.services["llm-anthropic-cli"] = {"build": {"args": {"CLI_NAME": "claude", "CLI_SHA256": "a" * 64}}}
        self.services["llm-anthropic-api"] = {"build": {}}
        self.models(MODELS + "opus = anthropic api claude-opus-5-6\n")
        self.assertIn("vendor/codex is missing", self.build())
        self.assertEqual(self.up(), ["--profile=anthropic-cli"])   # no Codex, and no key for the API
        (vendor / "codex").write_text("program")
        self.build()
        (self.host.CONFIG / "police/secrets").mkdir()
        (self.host.CONFIG / "police/secrets/anthropic_api_key").write_text("synthetic")
        self.assertEqual(self.up(), ["--profile=anthropic-cli", "--profile=openai-cli", "--profile=anthropic-api"])
        self.assertEqual(self.up("openai-cli"), ["--profile=openai-cli"])
        (vendor / "claude").unlink()
        self.build()
        with self.assertRaisesRegex(Refused, "llm-anthropic-cli is not built"):   # the default has to be there
            self.up()

    def test_a_run_uses_the_default_or_the_named_model(self):
        self.models(MODELS)
        both = ("police-archive-gateway-1", "police-archive-llm-openai-cli-1", "police-archive-llm-anthropic-cli-1")
        for name, expected in ((None, ["anthropic", "cli", "claude-sonnet-5-6", ""]), ("codex", ["openai", "cli", "gpt-6.2-sol", "medium"])):
            self.job(self.host.collect, services=both, model=name)
            self.assertEqual(list(self.extra[-1].values()), expected)   # an empty effort hides the one in compose.env
        with self.assertRaisesRegex(Refused, "no model named other. There are: claude, codex"):
            self.job(self.host.collect, services=both, model="other")
        with self.assertRaisesRegex(Refused, "service of the model codex is not running"):
            self.job(self.host.collect, services=both[::2], model="codex")
        self.job(self.host.collect, services=both[:1], arguments=["--llm-provider", "openai"])   # your own choice
        self.models("default =\n" + MODELS.partition("\n")[2])
        self.job(self.host.collect)
        self.assertEqual(self.extra[-1], {})   # compose.env counts, as before there was a list

    def test_the_model_is_named_before_the_dashes(self):
        called = []
        with mock.patch.object(self.host, "find", called.append), mock.patch.object(self.host.os, "geteuid", lambda: 0), \
                mock.patch.object(self.host.os, "umask"), mock.patch("sys.argv", ["archival", "find", "police", "--model", "codex", "--", "--live", "--workers", "4"]):
            self.host.main()
        self.assertEqual((called[0].model, called[0].arguments), ("codex", ["--live", "--workers", "4"]))

    def test_the_list_of_models_and_its_default(self):
        self.models("# note\n" + MODELS)
        self.install(FIRST)
        self.host.write_state("built-police", commit=FIRST, services=["llm-openai-cli"])
        self.host.containers = lambda *a, **k: [{"Names": "police-archive-llm-anthropic-cli-1"}]
        shown = self.call(self.host.show_models, project="police", name=None).splitlines()
        self.assertRegex(shown[0], r"^\* claude +anthropic cli claude-sonnet-5-6 +ready$")
        self.assertRegex(shown[1], r"^  codex +openai cli gpt-6.2-sol medium +not running")
        self.assertIn("* codex", self.call(self.host.show_models, project="police", name="codex"))
        self.assertEqual((self.host.CONFIG / "police/models.conf").read_text(), "# note\n" + MODELS.replace("= claude\n", "= codex\n"))
        for project, name in (("police", "other"), ("curriculum", None)):
            with self.assertRaises(Refused):
                self.call(self.host.show_models, project=project, name=name)

    def watch(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.host._watch_start("police", "job")

    def test_a_job_that_ends_at_once_is_reported(self):
        for status, text, problem in (("Exited (2) 1 second ago", "error: unrecognized\x1b[2J arguments: --wrong", "unrecognized"),
                                      ("Up 1 second", "agencies at the same time: 4", None)):
            answers = lambda *command, **k: mock.Mock(stdout=text if command[1] == "logs" else status, stderr="")
            with mock.patch.object(self.host, "run", answers), mock.patch.object(self.host.time, "sleep"):
                if problem:
                    with self.assertRaisesRegex(Refused, problem) as caught:
                        self.watch()
                    self.assertNotIn("\x1b", str(caught.exception))
                else:
                    self.watch()

    def test_the_finder_counts_as_a_job(self):
        def listed(*command, **options):
            labels = "com.docker.compose.project=police-archive,com.docker.compose.service="
            rows = [f'{{"Names": "{name}", "Labels": "{labels}{name}"}}' for name in ("gateway", "lookup", "finder", "collector", "verifier", "wayback", "reviewer")]
            return mock.Mock(stdout="\n".join(rows))
        with mock.patch.object(self.host, "run", listed):
            self.assertEqual([item["Names"] for item in self.real_containers(jobs=True)], ["finder", "collector", "verifier", "wayback", "reviewer"])

    def test_findings_are_printed_without_control_characters(self):
        self.assertIn("nothing yet", self.call(self.host.findings, project="police", name=None))
        maps = self.host.DATA / "police/archive/maps"
        maps.mkdir(parents=True)
        (maps / "a-pd-tx1.json").write_text('{"title": "\\u001b[2J\u2603"}')
        self.assertEqual(self.call(self.host.findings, project="police", name=None).strip(), "a-pd-tx1")
        shown = self.call(self.host.findings, project="police", name="a-pd-tx1")
        self.assertIn("\\u001b[2J\\u2603", shown)
        self.assertTrue(shown.isascii())
        (self.root / "elsewhere.json").write_text("{}")
        (maps / "linked.json").symlink_to(self.root / "elsewhere.json")
        with self.assertRaisesRegex(Refused, "not a readable"):
            self.call(self.host.findings, project="police", name="linked")
        with self.assertRaisesRegex(Refused, "nothing named"):
            self.call(self.host.findings, project="police", name="../secrets")

    def test_without_a_configured_model(self):
        self.settings(LIVE)
        self.install(FIRST)
        self.assertNotIn("llm-", self.build())
        self.assertEqual(self.up(), [])
        with self.assertRaisesRegex(Refused, "llm-openai-cli is not built"):
            self.up("openai-cli")
        self.build("llm-openai-cli")
        self.assertEqual(self.up("openai-cli"), ["--profile=openai-cli"])

    def test_the_live_phrase_is_still_needed(self):
        self.settings("")
        self.install(FIRST)
        self.build()
        with self.assertRaisesRegex(Refused, "live phrase"):
            self.up()


if __name__ == "__main__":
    unittest.main()
