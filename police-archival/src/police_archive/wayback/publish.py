"""Publish fingerprints of the submission record, once a day while ./infra wayback run goes on.

A fingerprint is the SHA-256 of the record so far. Only from the day that others have it does it
prove anything. So each one is pushed to a branch of its own on GitHub, and the Wayback Machine is
asked for a copy of the file, which has a date that this project cannot set.

It works on Git's objects only: the files, the index and the branch that are open here stay as
they are. It pushes to one branch and never forces, so it can add, but not take away.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from police_archive.config import ConfigError, load_settings
from police_archive.network.connector import KeptUpstream
from police_archive.util import atomic_write_json, iso
from police_archive.wayback.history import RECORD
from police_archive.wayback.submit import PROGRESS_NAME, Item, Service, _code, key_of_this_mac

FILE = "police-archival/wayback-fingerprints.jsonl"
MAIN, BRANCH = "main", "wayback-fingerprints"
STATE = "fingerprint.json"  # What was published last, beside the record.
EVERY = timedelta(hours=24)
LOOK_SECONDS, RETRY_SECONDS = 600.0, 3600.0
GIT_SECONDS = 120
POLLS, POLL_SECONDS = 6, 10.0
MAX_TRIES = 5  # To have one file saved. The next day's file has all its lines too.

Line = dict[str, Any]


def read_lines(text: str) -> list[Line]:
    return [json.loads(line) for line in text.splitlines()]


def next_line(record: Path, known: list[Line], now: datetime) -> Line | None:
    """Of the complete lines in the record, or None if there are no new ones. The record only
    grows, so first all known fingerprints must fit its beginning."""
    digest, position, whole = hashlib.sha256(), 0, 0
    checks = sorted(known, key=lambda line: line["bytes"])
    last = checks[-1]["bytes"] if checks else 0
    seen: set[int] = set()
    new: set[int] = set()
    with record.open("rb") as handle:
        for raw in handle:
            while checks and checks[0]["bytes"] <= position + len(raw):
                part = digest.copy()
                part.update(raw[: checks[0]["bytes"] - position])
                if part.hexdigest() != checks[0]["sha256"]:
                    break
                del checks[0]
            if checks and checks[0]["bytes"] <= position + len(raw):
                break
            position += len(raw)
            if not raw.endswith(b"\n"):
                break  # Being written just now.
            digest.update(raw)
            whole = position
            try:
                entry = json.loads(raw)
                url = hash(entry["url"])  # Millions of addresses would need much more memory.
                saved = entry.get("status") == "saved" and entry.get("first_copy_before") == "none"
            except (ValueError, TypeError, KeyError, AttributeError):
                continue  # A line that a crash cut off.
            seen.add(url)
            if saved:
                new.add(url)
    if checks:
        raise ValueError(f"the record does not continue the one of {checks[0]['at']}")
    if whole <= last:
        return None
    return {"at": iso(now), "sha256": digest.hexdigest(), "bytes": whole,
            "addresses": len(seen), "new_to_wayback": len(new)}


class Repository:
    def __init__(self, root: Path) -> None:
        self._root = root

    def git(self, *arguments: str, text: str | None = None, index: str | None = None) -> str:
        environment = os.environ | {"GIT_TERMINAL_PROMPT": "0"}  # Nobody may be there to answer.
        if index:
            environment["GIT_INDEX_FILE"] = index
        try:
            done = subprocess.run(
                ["git", "-C", str(self._root), "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                 *arguments],
                input=text or "", capture_output=True, text=True, env=environment,
                timeout=GIT_SECONDS, check=True)
        except subprocess.TimeoutExpired:
            raise ValueError(f"git {arguments[0]} took too long") from None
        except subprocess.CalledProcessError as exc:
            # Its last line says why. Addresses can hold a name or a password.
            why = (exc.stderr.strip().splitlines() or ["no reason given"])[-1]
            why = re.sub(r"//[^/@\s]*@", "//", why)
            raise ValueError(f"git {arguments[0]} failed: {why[:200]}") from None
        return done.stdout

    def _lines(self, commit: str) -> list[Line]:
        if not self.git("ls-tree", commit, "--", FILE):
            return []
        return read_lines(self.git("show", f"{commit}:{FILE}"))

    def address(self, commit: str) -> str | None:
        """Of the file as it is in this commit. Unlike a branch's, it is never an older version."""
        found = re.fullmatch(
            r"(?:https://(?:[^/@]*@)?github\.com/|git@github\.com:)([\w-]+/[\w.-]+?)(?:\.git)?/?",
            self.git("remote", "get-url", "origin").strip(), re.ASCII)
        return f"https://raw.githubusercontent.com/{found[1]}/{commit}/{FILE}" if found else None

    def publish(self, record: Path, now: datetime) -> tuple[str, Line, bool] | None:
        """(commit, its last fingerprint, whether that is new). None if there is no record yet."""
        heads = {name.removeprefix("refs/heads/"): commit for commit, name in (
            line.split("\t") for line in self.git(
                "ls-remote", "origin", f"refs/heads/{MAIN}", f"refs/heads/{BRANCH}").splitlines())}
        if MAIN not in heads:
            raise ValueError(f"GitHub has no branch {MAIN}")
        self.git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin",
                 *(f"refs/heads/{name}" for name in heads))
        main, tip = heads[MAIN], heads.get(BRANCH)
        base, parents, known = main, [main], self._lines(main)
        if tip and (fork := self.git("merge-base", main, tip).strip()) != tip:  # Not merged yet.
            changed = self.git("diff", "--name-only", fork, tip).splitlines()
            if set(changed) - {FILE}:
                raise ValueError(f"the branch {BRANCH} has changes to other files")
            if known == self._lines(fork):
                base, parents = tip, [tip]
            else:  # Main got others meanwhile, which would be a conflict in the pull request.
                parents = [tip, main]
            both = {line["bytes"]: line for line in known + self._lines(tip)}
            known = [both[size] for size in sorted(both)]
        line = next_line(record, known, now)
        if line is None:
            if not known:
                return None
            return (main if known[-1] in self._lines(main) or not tip else tip), known[-1], False
        text = "".join(json.dumps(entry) + "\n" for entry in [*known, line])
        with tempfile.TemporaryDirectory() as folder:
            index = str(Path(folder) / "index")
            blob = self.git("hash-object", "-w", "--stdin", text=text).strip()
            self.git("read-tree", base, index=index)
            self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{FILE}", index=index)
            tree = self.git("write-tree", index=index).strip()
        commit = self.git("commit-tree", tree, *(part for name in parents for part in ("-p", name)),
                          text=f"Note a Wayback fingerprint, {now:%Y-%m-%d %H:%M} UTC\n").strip()
        self.git("push", "--quiet", "origin", f"{commit}:refs/heads/{BRANCH}")
        return commit, line, True


def read_state(folder: Path) -> dict[str, Any]:
    try:
        state = json.loads((folder / STATE).read_text())
        datetime.fromisoformat(state["at"])
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return {}


async def have_it_saved(
    service: Service, state: dict[str, Any],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Notes the answer in `state`. Without one, the next look asks again."""
    state["tries"] = state.get("tries", 0) + 1
    if not state.get("job"):
        status, _, answer = await service.submit(Item(state["url"], "", "", changed=True))
        answer = answer if isinstance(answer, dict) else {}
        job = answer.get("job_id")
        if status != 200 or not isinstance(job, str) or not re.fullmatch(r"[\w-]{8,100}", job):
            state["code"] = _code(answer) or f"http_{status}"
            return
        state["job"] = job
    for _ in range(POLLS):
        await sleep(POLL_SECONDS)
        _, _, answer = await service.results([state["job"]])
        results = answer if isinstance(answer, list) else [answer]
        result = next((r for r in results if isinstance(r, dict)
                       and r.get("job_id") == state["job"]), {})
        stamp = str(result.get("timestamp"))
        if result.get("status") == "success" and re.fullmatch(r"\d{14}", stamp):
            state["saved"] = stamp
            return
        if result.get("status") == "error":
            state.update(job=None, code=_code(result))
            return
    if state["tries"] > 1:
        state["job"] = None  # Its answer is not kept for long.
    state["code"] = "no-result"


async def _ask(folder: Path, state: dict[str, Any]) -> None:
    agent = load_settings(folder.parents[1] / "config/collection.yaml").run.user_agent
    upstream = KeptUpstream()
    try:
        await have_it_saved(Service(upstream, key_of_this_mac(), agent, 1), state)
    finally:
        await upstream.aclose()


def _paused(folder: Path) -> bool:
    """Whether the Internet Archive asked the submitting job to wait. Then this waits too."""
    try:
        return json.loads((folder / PROGRESS_NAME).read_text())["until"] > iso()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def update(folder: Path, *, push: bool = True) -> None:
    """Publish a fingerprint if there is something new, and have the latest one saved."""
    state = read_state(folder)
    if push:
        repository = Repository(folder.parents[2])
        found = repository.publish(folder / RECORD, datetime.now(UTC))
        if found is None:
            return
        commit, line, new = found
        if state.get("bytes") != line["bytes"]:
            state = {"at": line["at"], "bytes": line["bytes"], "commit": commit,
                     "url": repository.address(commit)}
            atomic_write_json(folder / STATE, state)
        if new:
            print(f"{iso()} published a fingerprint of {line['addresses']} addresses, "
                  f"{line['new_to_wayback']} of them new to the Wayback Machine, "
                  f"on the branch {BRANCH}", flush=True)
    if wants_saving(state) and not _paused(folder):
        try:
            asyncio.run(_ask(folder, state))
        finally:
            atomic_write_json(folder / STATE, state)
        if state.get("saved"):
            print(f"{iso()} the Wayback Machine has it: "
                  f"https://web.archive.org/web/{state['saved']}/{state['url']}", flush=True)
        elif state["tries"] >= MAX_TRIES:
            print(f"{iso()} the Wayback Machine did not save the fingerprint "
                  f"({state.get('code')}). GitHub has it", flush=True)


def wants_saving(state: dict[str, Any]) -> bool:
    return bool(state.get("url") and not state.get("saved")
                and state.get("tries", 0) < MAX_TRIES)


def attempt(folder: Path, *, push: bool = True) -> str | None:
    """What went wrong, if anything did. Nothing here is worth ending a run."""
    try:
        with (folder / ".publishing").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            update(folder, push=push)
    except BlockingIOError:
        return "another one is being published just now"
    except (OSError, ValueError, KeyError, TypeError, ConfigError) as exc:
        return str(exc)
    return None


def daily(folder: Path, *, sleep: Callable[[float], None] = time.sleep,
          clock: Callable[[], float] = time.time) -> None:
    """Until the run that started it is gone."""
    parent, not_before, told = os.getppid(), 0.0, ""
    sleep(60)  # A run that ends at once publishes at its end anyway.
    while os.getppid() == parent:
        state, now = read_state(folder), clock()
        due = not state or now - datetime.fromisoformat(state["at"]).timestamp() >= (
            EVERY.total_seconds())
        if now >= not_before and (due or wants_saving(state)):
            problem = attempt(folder, push=due) or ""
            if problem and problem != told:
                print(f"{iso()} no new fingerprint: {problem}. It tries again every hour",
                      flush=True)
            told = problem
            not_before = now + RETRY_SECONDS
        sleep(LOOK_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(prog="publish")
    parser.add_argument("when", choices=["now", "daily"])
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    try:
        if args.when == "daily":
            return daily(folder)
        if not (folder / RECORD).is_file():
            sys.exit("there is no record of submissions yet")
        problem = attempt(folder)
    except KeyboardInterrupt:
        problem = "interrupted"
    if problem:
        sys.exit(f"no new fingerprint: {problem}. To try again: ./infra wayback fingerprint")
    print(f"The latest fingerprint is of {read_state(folder).get('at')}")


if __name__ == "__main__":
    main()
