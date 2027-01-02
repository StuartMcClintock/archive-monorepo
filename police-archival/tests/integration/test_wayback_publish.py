"""Fingerprints of the submission record, published through real Git repositories in a folder."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from police_archive.wayback import publish
from police_archive.wayback.publish import BRANCH, FILE, Repository, have_it_saved, next_line

NOW = datetime(2027, 1, 2, 12, tzinfo=UTC)


def entry(number: int, before: str = "none", status: str = "saved") -> str:
    return json.dumps({"url": f"https://x.example/{number}", "status": status,
                       "first_copy_before": before}) + "\n"


@unittest.skipUnless(shutil.which("git"), "the test container has no Git, and only a Mac publishes")
class PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        names = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
                 for what, value in (("NAME", "T"), ("EMAIL", "t@x.example"))}
        environment = mock.patch.dict(os.environ, names | {
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"})
        environment.start()
        self.addCleanup(environment.stop)
        self.github, self.mac, self.other = root / "github.git", root / "mac", root / "other"
        self.run_git(root, "init", "-q", "--bare", "-b", "main", str(self.github))
        self.run_git(root, "clone", "-q", str(self.github), str(self.other))
        self.merge("README", "first\n")
        self.run_git(root, "clone", "-q", str(self.github), str(self.mac))
        self.folder = self.mac / "police-archival/data/wayback"
        self.folder.mkdir(parents=True)
        self.record = self.folder / "submissions.jsonl"
        self.record.write_text(entry(1) + entry(2, "20200101000000"))
        self.repository = Repository(self.mac)

    def run_git(self, where: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(where), *arguments], check=True, text=True,
                              capture_output=True).stdout

    def merge(self, name: str, text: str) -> None:
        """Something else that gets to main meanwhile."""
        path = self.other / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.run_git(self.other, "add", "-A")
        self.run_git(self.other, "commit", "-qm", name)
        self.run_git(self.other, "push", "-q", "origin", "HEAD:main")

    def grow(self, *numbers: int) -> None:
        with self.record.open("a") as handle:
            handle.write("".join(map(entry, numbers)))

    def publish(self) -> Any:
        return self.repository.publish(self.record, NOW)

    def lines(self, branch: str = BRANCH) -> list[dict[str, Any]]:
        text = self.run_git(self.github, "show", f"{branch}:{FILE}")
        return [json.loads(line) for line in text.splitlines()]

    def changed(self) -> str:
        return self.run_git(self.github, "diff", "--name-only", "main", BRANCH)

    def pull_request(self, *options: str) -> None:
        self.run_git(self.other, "fetch", "-q", "origin")
        self.run_git(self.other, "merge", "-q", *(options or ("--no-ff", "-m", "merged")),
                     f"origin/{BRANCH}")
        if options:
            self.run_git(self.other, "commit", "-qm", "squashed")
        self.run_git(self.other, "push", "-q", "origin", "HEAD:main")

    def test_a_branch_collects_them_until_it_is_merged(self) -> None:
        commit, line, new = self.publish()
        self.assertTrue(new)
        self.assertEqual((line["addresses"], line["new_to_wayback"]), (2, 1))
        self.assertEqual(commit, self.run_git(self.github, "rev-parse", BRANCH).strip())
        self.assertEqual(self.publish(), (commit, line, False))  # Nothing new.
        self.grow(3)
        self.publish()
        self.assertEqual([line["addresses"] for line in self.lines()], [2, 3])
        for line in self.lines():  # As the documentation says how to check it.
            self.assertEqual(hashlib.sha256(
                self.record.read_bytes()[:line["bytes"]]).hexdigest(), line["sha256"])
        self.assertEqual(self.changed(), FILE + "\n")
        history = self.run_git(self.github, "log", "-p", "--format=%B", BRANCH)
        self.assertNotIn("x.example/", history)

        self.pull_request()
        self.assertFalse(self.publish()[2])
        self.merge("README", "second\n")
        self.grow(4)
        self.publish()
        self.assertEqual(self.changed(), FILE + "\n")
        self.assertEqual(len(self.lines()), 3)
        self.run_git(self.github, "update-ref", "-d", f"refs/heads/{BRANCH}", BRANCH)
        self.assertEqual(len(self.lines("main")), 2)
        self.publish()  # The one that was deleted without a merge is covered by a new one.
        self.assertEqual(len(self.lines()), 3)

    def test_the_pull_request_never_conflicts(self) -> None:
        self.publish()
        self.pull_request("--squash")
        self.grow(3)
        self.publish()
        self.pull_request()
        self.assertEqual(len(self.lines("main")), 2)
        self.grow(4)
        self.publish()
        data = self.record.read_bytes() + entry(5).encode()
        by_hand = {"at": "x", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        known = self.run_git(self.github, "show", f"main:{FILE}")
        self.merge(FILE, known + json.dumps(by_hand) + "\n")
        self.grow(5)
        found = self.publish()
        self.assertEqual((found[1]["at"], found[2]), ("x", False))
        self.assertEqual(found[0], self.run_git(self.github, "rev-parse", "main").strip())
        self.grow(6)
        self.publish()
        self.pull_request()
        sizes = [line["bytes"] for line in self.lines("main")]
        self.assertEqual((len(sizes), sizes), (5, sorted(sizes)))

    def test_nothing_that_is_open_on_this_mac_changes(self) -> None:
        self.run_git(self.mac, "switch", "-qc", "my-work")
        (self.mac / "README").write_text("edited\n")
        (self.mac / "new").write_text("staged\n")
        self.run_git(self.mac, "add", "new")
        (self.mac / FILE).write_text("mine\n")

        def state() -> list[str]:
            return [self.run_git(self.mac, *command.split()) for command in (
                "status --porcelain=v2 --branch", "diff", "diff --cached", "branch -v")]
        before = state()
        self.assertTrue(self.publish()[2])
        self.assertEqual(state(), before)
        self.assertEqual((self.mac / FILE).read_text(), "mine\n")
        self.assertEqual(self.run_git(self.github, "log", "--format=%s", "main"), "README\n")

    def test_what_it_refuses(self) -> None:
        self.publish()
        before = self.lines()
        text = self.record.read_text()
        for wrong in (text.replace("example", "exempla") + entry(3), entry(1)):
            self.record.write_text(wrong)
            with self.assertRaisesRegex(ValueError, "does not continue"):
                self.publish()
        self.record.write_text(text + entry(3))
        self.run_git(self.other, "fetch", "-q")
        self.run_git(self.other, "switch", "-qc", BRANCH, f"origin/{BRANCH}")
        (self.other / "extra").write_text("x")
        self.run_git(self.other, "add", "-A")
        self.run_git(self.other, "commit", "-qm", "extra")
        self.run_git(self.other, "push", "-q", "origin", BRANCH)
        with self.assertRaisesRegex(ValueError, "changes to other files"):
            self.publish()
        self.assertEqual(self.lines(), before)
        problem = subprocess.CalledProcessError(128, "git", stderr="x\nno https://me:secret@g/x\n")
        with (mock.patch.object(subprocess, "run", side_effect=problem),
              self.assertRaises(ValueError) as caught):
            self.publish()
        self.assertEqual(str(caught.exception), "git ls-remote failed: no https://g/x")

    def test_lines_that_are_not_complete(self) -> None:
        with self.record.open("a") as handle:
            handle.write('{"url": "https://x.ex')
        line = next_line(self.record, [], NOW)
        assert line
        self.assertEqual(line["bytes"], len(entry(1) + entry(2, "20200101000000")))
        data = self.record.read_bytes()  # An earlier one can have ended within a line.
        known = [{"at": "x", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}]
        self.assertIsNone(next_line(self.record, known, NOW))
        with self.record.open("a") as handle:
            handle.write("\n" + entry(3))
        line = next_line(self.record, known, NOW)
        assert line
        self.assertEqual((line["addresses"], line["bytes"]), (3, self.record.stat().st_size))

    def test_the_address_of_the_file(self) -> None:
        for remote in ("https://github.com/Me/repo.git", "https://me:secret@github.com/Me/repo",
                       "git@github.com:Me/repo.git"):
            self.run_git(self.mac, "remote", "set-url", "origin", remote)
            self.assertEqual(self.repository.address("abc"),
                             f"https://raw.githubusercontent.com/Me/repo/abc/{FILE}")
        self.run_git(self.mac, "remote", "set-url", "origin", "https://other.example/Me/repo")
        self.assertIsNone(self.repository.address("abc"))

    def test_the_latest_one_is_saved_once(self) -> None:
        asked = []

        async def ask(_folder: Path, state: dict[str, Any]) -> None:
            asked.append(state["url"])
            state["tries"] = state.get("tries", 0) + 1
            if len(asked) > 1:
                state["saved"] = "20270102120000"
        output = io.StringIO()
        with (mock.patch.object(publish, "_ask", ask), contextlib.redirect_stdout(output),
              mock.patch.object(Repository, "address", lambda _, commit: f"https://g/{commit}")):
            (self.folder / "progress.json").write_text('{"until": "2999-01-01T00:00:00Z"}')
            self.assertIsNone(publish.attempt(self.folder))
            self.assertEqual(asked, [])  # The service asked for a pause.
            (self.folder / "progress.json").write_text('{"until": null}')
            for _ in range(3):
                self.assertIsNone(publish.attempt(self.folder))
            self.assertEqual(len(asked), 2)
            self.grow(3)
            publish.attempt(self.folder)
        self.assertEqual(len(set(asked)), 2)
        self.assertEqual(output.getvalue().count("published a fingerprint"), 2)
        self.assertIn(f"web/20270102120000/https://g/{publish.read_state(self.folder)['commit']}",
                      output.getvalue())


class DailyTests(unittest.TestCase):
    def test_once_a_day_and_every_hour_after_a_problem(self) -> None:
        clock = [NOW.timestamp()]
        start, pushed = clock[0], []
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)

            def attempt(_folder: Path, *, push: bool = True) -> str | None:
                pushed.append(round((clock[0] - start) / 3600, 1))
                if len(pushed) in (2, 3):
                    return "offline"
                at = datetime.fromtimestamp(clock[0], UTC).isoformat()
                (folder / publish.STATE).write_text(json.dumps({"at": at}))
                return None

            def sleep(seconds: float) -> None:
                clock[0] += seconds
            output = io.StringIO()
            hours = [1] * (72 * 6) + [2]
            with (mock.patch.object(publish, "attempt", attempt),
                  mock.patch.object(os, "getppid", side_effect=hours),
                  contextlib.redirect_stdout(output)):
                publish.daily(folder, sleep=sleep, clock=lambda: clock[0])
        self.assertEqual(pushed, [0.0, 24.0, 25.0, 26.0, 50.0])
        self.assertEqual(output.getvalue().count("offline"), 1)


class SavingTests(unittest.TestCase):
    def ask(self, state: dict[str, Any], submitted: Any, *results: Any) -> mock.Mock:
        service = mock.Mock()
        service.submit = mock.AsyncMock(return_value=submitted)
        service.results = mock.AsyncMock(side_effect=[(200, {}, r) for r in results])
        asyncio.run(have_it_saved(service, state, mock.AsyncMock()))
        return service

    def test_answers(self) -> None:
        sent = 200, {}, {"job_id": "spn2-12345678"}
        pending = {"job_id": "spn2-12345678", "status": "pending"}
        good = pending | {"status": "success", "timestamp": "20270102120000"}
        state: dict[str, Any] = {"url": "https://g/a"}
        service = self.ask(state, sent, [pending], None, [good])
        self.assertEqual(state["saved"], "20270102120000")
        self.assertEqual(service.submit.await_args.args[0].url, "https://g/a")
        state = {"url": "https://g/a"}
        self.ask(state, sent, *[[pending]] * publish.POLLS)
        self.assertEqual((state["job"], state["code"]), ("spn2-12345678", "no-result"))
        service = self.ask(state, sent, [good])  # Asks for the same answer, not for another copy.
        service.submit.assert_not_awaited()
        self.assertTrue(state["saved"])
        state = {"url": "https://g/a"}
        self.ask(state, sent, [pending | {"status": "error", "status_ext": "error:no-access"}])
        self.assertEqual((state["job"], state["code"]), (None, "no-access"))
        for answer, code in (((429, {}, None), "http_429"), ((0, {}, None), "http_0"),
                             ((200, {}, {"status": "error", "status_ext": "error:blocked-url"}),
                              "blocked-url")):
            state = {"url": "https://g/a"}
            self.ask(state, answer)
            self.assertEqual((state["code"], state["tries"]), (code, 1))
        self.assertTrue(publish.wants_saving(state))
        self.assertFalse(publish.wants_saving(state | {"tries": publish.MAX_TRIES}))
        self.assertFalse(publish.wants_saving({"url": None}))

if __name__ == "__main__":
    unittest.main()
