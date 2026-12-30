"""Submit the addresses of public files to the Wayback Machine, slowly, and note the answers.

One batch job, apart from everything that collects. It reads the archive, holds the key of an
Internet Archive account, and talks to one address, which is fixed here. It sends addresses only,
never a file: the Internet Archive fetches each one itself. No model takes part.

The interface is Save Page Now 2. Its documentation is a draft that changes, so an answer that is
not understood counts as a failure, and several in a row end the run:
https://docs.google.com/document/d/1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pydantic import ValidationError

from police_archive.config import ConfigError, WaybackSettings, load_settings
from police_archive.models import Category, Classification
from police_archive.network.connector import HttpsUpstream, Upstream, UpstreamError
from police_archive.network.url_policy import PolicyError, host_of, normalize_url
from police_archive.security.preflight import (
    SecurityConfigurationError,
    attestation_problems,
    container_problems,
    forbidden_credentials,
    require_live_opt_in,
)
from police_archive.storage.memory import stable_url
from police_archive.util import UnsafePathError, iso, read_regular

SAVE = "https://web.archive.org/save"
STATUS = f"{SAVE}/status"
SECRET = Path("/run/secrets/internet_archive_key")
LOG_NAME = "submissions.jsonl"
MAX_FILE = 256 * 1024 * 1024  # Of our own manifests and lists.
MAX_ANSWER = 16 * 1024 * 1024  # The answer about a page lists everything that it loaded.
TIMEOUT = 60.0
POLL_SECONDS = 15.0
GIVE_UP_SECONDS = 900.0  # The answer about a job is kept for a limited time only.
FIRST_WAIT, LONGEST_WAIT = 60.0, 900.0  # After a refusal. It doubles.
MAX_REFUSALS = 6  # Of the service, in a row.
MAX_HOST_REFUSALS = 5  # Of one website, in a row. Then the others have their turn.
MAX_TRIES = 3  # In as many runs.
SHOW_EVERY = 25

SAVED, HAD, FAILED, RETRY = "saved", "already_there", "failed", "try_again"
_DONE = frozenset({SAVED, HAD, FAILED})
# About the account, for today.
_USED_UP = frozenset({"max-daily-bandwidth"})
# The website refuses the Internet Archive, or has had enough for now.
_HOST = frozenset({
    "no-access", "unauthorized", "blocked", "blocked-client-ip", "too-many-requests",
    "max-daily-bandwidth-host",
})
# About the address. Another run would get the same answer.
_FOR_GOOD = frozenset({
    "bad-request", "not-found", "invalid-url-syntax", "invalid-host-resolution", "blocked-url",
    "filesize-limit", "method-not-allowed", "not-implemented", "too-many-redirects",
})


class Stop(Exception):
    """The run cannot go on. The message is for the operator."""


@dataclass
class Item:
    url: str
    department: str
    kind: str
    sha256: str | None = None  # None: this archive has no copy.
    size: int = 0
    changed: bool = False  # An older version was submitted before.
    tries: int = 0


@dataclass
class Log:
    """What was submitted, one line per answer. The last line about an address counts."""

    path: Path
    last: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for line in _lines(self.path):
            if isinstance(line.get("url"), str):
                self.last[stable_url(line["url"])] = line

    def write(self, item: Item, status: str, **more: Any) -> None:
        known = {"sha256": item.sha256, "size": item.size or None, "tries": item.tries or None}
        line = {"at": iso(), "status": status, "url": item.url, "department_id": item.department,
                "classification": item.kind}
        line |= {key: value for key, value in (known | more).items() if value is not None}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        self.last[stable_url(item.url)] = line

    def bytes_of(self, day: str) -> int:
        return sum(line.get("size") or 0 for line in self.last.values()
                   if line["status"] == SAVED and str(line.get("at")).startswith(day))


def _lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    found = []
    for line in read_regular(path, MAX_FILE).decode("utf-8", "replace").splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue  # The end of a line that a crash cut off.
        if isinstance(value, dict):
            found.append(value)
    return found


def candidates(archive: Path, categories: Iterable[Category], log: Log) -> list[Item]:
    """Public files that were not submitted yet. Those that nobody kept come first, and the
    departments take turns, so that no website gets all requests at once."""
    wanted = {kind.value for kind in Classification if kind.category in set(categories)}
    left_out: dict[str, list[Item]] = defaultdict(list)
    kept: dict[str, dict[str, tuple[int, Item]]] = defaultdict(dict)  # The newest version.
    for folder in sorted(archive.glob("US/*/*")):
        try:
            data = json.loads(read_regular(folder / "left-out.json", MAX_FILE))["files"]
            entries = list(data.values())
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnsafePathError):
            entries = []
        for entry in entries:
            # Only packets and agendas are on this list. Their addresses were never opened.
            packet = isinstance(entry, dict) and entry.get("why") == "kind_left_out_for_now"
            kind = "meeting_packet" if packet else "meeting_agenda"
            if isinstance(entry, dict) and isinstance(entry.get("url"), str) and kind in wanted:
                left_out[folder.name].append(Item(entry["url"], folder.name, kind))
        for manifest in sorted(folder.glob("*/manifest.jsonl")):
            for entry in _lines(manifest):
                url, version = entry.get("source_url"), entry.get("version")
                if not isinstance(url, str) or entry.get("classification") not in wanted:
                    continue
                version = version if isinstance(version, int) else 1
                known = kept[folder.name].get(stable_url(url))
                if known is None or version >= known[0]:
                    size = entry["size"] if type(entry.get("size")) is int else 0
                    kept[folder.name][stable_url(url)] = version, Item(
                        url, folder.name, entry["classification"], entry.get("sha256"), size)
    found, seen = [], set()
    saved = [[item for _, item in files.values()] for files in kept.values()]
    for lists in (list(left_out.values()), saved):
        for item in _in_turn(lists):
            key = stable_url(item.url)
            before = log.last.get(key, {})
            item.tries = before.get("tries", 0) if type(before.get("tries", 0)) is int else 0
            item.changed = bool(item.sha256 and before.get("sha256")
                                and item.sha256 != before["sha256"])
            done = before.get("status") in _DONE or item.tries >= MAX_TRIES
            if key in seen or (done and not item.changed):
                continue
            seen.add(key)
            try:
                item.url = normalize_url(item.url)
            except PolicyError:
                continue
            item.tries = 0 if item.changed else item.tries
            found.append(item)
    return found


def _in_turn(lists: list[list[Item]]) -> list[Item]:
    waiting = deque(deque(items) for items in lists if items)
    result = []
    while waiting:
        items = waiting.popleft()
        result.append(items.popleft())
        if items:
            waiting.append(items)
    return result


class Service:
    """The two requests that are needed. Every answer is checked before it is used."""

    def __init__(self, upstream: Upstream, key: str, agent: str, keep_days: int) -> None:
        self._upstream = upstream
        self._keep_days = keep_days
        self._headers = {
            "Accept": "application/json", "Accept-Encoding": "identity",
            "Authorization": f"LOW {key}", "User-Agent": agent,
            "Content-Type": "application/x-www-form-urlencoded",
        }

    async def submit(self, item: Item) -> tuple[int, dict[str, str], Any]:
        return await self._post(SAVE, {
            "url": item.url,
            # If it has a copy that is newer than this, that one counts. A file that changed since
            # needs a new one.
            "if_not_archived_within": f"{1 if item.changed else self._keep_days}d",
            "skip_first_archive": "1",
            "delay_wb_availability": "1",  # Costs them less. The copy shows after about 12 hours.
        })

    async def results(self, jobs: Iterable[str]) -> tuple[int, dict[str, str], Any]:
        return await self._post(STATUS, {"job_ids": ",".join(jobs)})

    async def _post(self, url: str, form: dict[str, str]) -> tuple[int, dict[str, str], Any]:
        """Status 0 means that there was no answer."""
        data = bytearray()
        try:
            async with (
                asyncio.timeout(TIMEOUT),
                self._upstream.open(
                    "POST", url, self._headers, TIMEOUT, urlencode(form).encode()) as response,
            ):
                async for chunk in response.body:
                    data += chunk
                    if len(data) > MAX_ANSWER:
                        return 0, {}, None
        except (UpstreamError, TimeoutError):
            return 0, {}, None
        try:
            return response.status, response.headers, json.loads(data)
        except ValueError:
            return response.status, response.headers, None


@dataclass
class _Job:
    item: Item
    since: float
    sent: datetime


class Submitter:
    def __init__(
        self, service: Service, log: Log, rules: WaybackSettings, *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._service, self._log, self._rules = service, log, rules
        self._sleep, self._clock, self._now = sleep, clock, now
        self._jobs: dict[str, _Job] = {}
        self._refusals: Counter[str] = Counter()
        self._host_refusals: Counter[str] = Counter()
        self._shown = 0
        self.counts: Counter[str] = Counter()
        self.codes: Counter[str] = Counter()

    async def run(self, items: list[Item]) -> None:
        """Returns when all is done. Raises Stop if the service, or a limit, ends it before."""
        waiting = deque(items)
        next_submit = next_poll = self._clock()
        problem: Stop | None = None
        while waiting or self._jobs:
            now = self._clock()
            if waiting and problem is None and now >= next_submit and (
                len(self._jobs) < self._rules.max_active
            ):
                item = waiting.popleft()
                if self._host_refusals[host_of(item.url)] >= MAX_HOST_REFUSALS:
                    self.counts["skipped"] += 1  # Nothing is noted, so the next run tries again.
                    continue
                pause = 60 / self._rules.captures_per_minute
                try:
                    self._check_day(item)
                    again = await self._submit(item)
                except Stop as exc:
                    problem = exc  # What was accepted still gets its answer noted.
                    continue
                if again:
                    waiting.appendleft(item)
                next_submit = self._clock() + max(pause, again)
            elif self._jobs and now >= next_poll:
                try:
                    await self._poll()
                except Stop as exc:
                    problem = problem or exc
                    if self._refusals[STATUS] >= MAX_REFUSALS:
                        raise problem from None  # The next run asks for these files again.
                next_poll = self._clock() + POLL_SECONDS
            elif problem is not None and not self._jobs:
                break
            else:
                times = [next_poll] if self._jobs else []
                if waiting and problem is None and len(self._jobs) < self._rules.max_active:
                    times.append(next_submit)
                await self._sleep(max(0.05, min(times) - now))
        if problem:
            raise problem

    def _check_day(self, item: Item) -> None:
        used = self._log.bytes_of(f"{self._now():%Y-%m-%d}")
        used += sum(job.item.size for job in self._jobs.values())
        if used and used + item.size > self._rules.max_daily_bytes:
            raise Stop("today's share is used up (wayback.max_daily_bytes). "
                       "Run it again after midnight UTC")

    async def _submit(self, item: Item) -> float:
        """0 if the item is dealt with, else the seconds after which to try it again."""
        sent = self._now()
        status, headers, answer = await self._service.submit(item)
        if status == 401:
            raise Stop("the Internet Archive refuses the key: "
                       "sudo archival set-secret police internet_archive_key")
        answer = answer if isinstance(answer, dict) else {}
        code = _code(answer)
        job = answer.get("job_id")
        if code in _USED_UP:
            raise Stop("the Internet Archive takes no more from this account today")
        if status == 200 and "same snapshot" in str(answer.get("message")).lower():
            self._refusals[SAVE] = 0
            self._note(item, HAD)
            return 0
        if status == 200 and isinstance(job, str) and re.fullmatch(r"[\w-]{8,100}", job):
            self._refusals[SAVE] = 0
            self._jobs[job] = _Job(item, self._clock(), sent)
            return 0
        if code and code != "user-session-limit":
            self._refusals[SAVE] = 0
            self._judge(item, code)
            return 0
        return self._refused(SAVE, headers, code or f"http_{status}")

    def _refused(self, what: str, headers: dict[str, str], code: str) -> float:
        """The service has no room, or gave an answer that is not understood."""
        self._refusals[what] += 1
        self.codes[code] += 1
        if self._refusals[what] >= MAX_REFUSALS:
            raise Stop(f"the Internet Archive refused {MAX_REFUSALS} requests in a row ({code}). "
                       "Try again in some hours")
        asked = headers.get("retry-after", "")
        wait = min(LONGEST_WAIT, FIRST_WAIT * 2 ** (self._refusals[what] - 1))
        return max(wait, float(asked)) if re.fullmatch(r"\d{1,4}", asked) else wait

    async def _poll(self) -> None:
        status, headers, answer = await self._service.results(self._jobs)
        if status != 200 or not isinstance(answer, list | dict):
            await self._sleep(self._refused(STATUS, headers, f"status_http_{status}"))
            for job in self._jobs.values():
                job.since = self._clock()  # They were not asked about, so they are not late.
            return
        self._refusals[STATUS] = 0
        for result in answer if isinstance(answer, list) else [answer]:
            if not isinstance(result, dict) or result.get("job_id") not in self._jobs:
                continue
            if result.get("status") == "success":
                self._success(self._jobs.pop(result["job_id"]), str(result.get("timestamp")))
            elif result.get("status") == "error":
                self._judge(self._jobs.pop(result["job_id"]).item, _code(result) or "unknown")
        for name, job in list(self._jobs.items()):
            if self._clock() - job.since > GIVE_UP_SECONDS:
                del self._jobs[name]
                self._judge(job.item, "no-result")

    def _success(self, job: _Job, stamp: str) -> None:
        self._host_refusals[host_of(job.item.url)] = 0
        if not re.fullmatch(r"\d{14}", stamp):
            return self._judge(job.item, "no-timestamp")
        taken = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        status = HAD if taken < job.sent - timedelta(minutes=10) else SAVED
        self._note(job.item, status, timestamp=stamp)

    def _judge(self, item: Item, code: str) -> None:
        self.codes[code] += 1
        if code in _USED_UP:
            raise Stop("the Internet Archive takes no more from this account today")
        if code in _HOST:
            self._host_refusals[host_of(item.url)] += 1
        item.tries += 1
        self._note(item, FAILED if code in _FOR_GOOD else RETRY, code=code)

    def _note(self, item: Item, status: str, **more: Any) -> None:
        self._log.write(item, status, **more)
        self.counts[status] += 1
        if sum(self.counts.values()) - self._shown >= SHOW_EVERY:
            self._shown = sum(self.counts.values())
            print(self.summary(), flush=True)

    def summary(self) -> str:
        words = {SAVED: "new in the Wayback Machine", HAD: "were already there",
                 FAILED: "failed", RETRY: "to try again", "skipped": "skipped for now"}
        text = ", ".join(f"{self.counts[key]} {word}" for key, word in words.items()
                         if self.counts[key]) or "nothing yet"
        codes = ", ".join(f"{count} {code}" for code, count in self.codes.most_common(6))
        return f"{iso()} {text}" + (f" ({codes})" if codes else "")


def _code(answer: dict[str, Any]) -> str:
    """Such as "not-found", from the documented "error:not-found"."""
    text = str(answer.get("status_ext") or "").removeprefix("error:")
    if re.fullmatch(r"[a-z-]{3,60}", text):
        return text
    return "unknown" if answer.get("status") == "error" else ""


def load_key(path: Path = SECRET) -> str:
    try:
        key = read_regular(path, 4096).decode("ascii").strip()
    except (ValueError, OSError, UnsafePathError) as exc:
        raise ConfigError("the secret internet_archive_key is not readable") from exc
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}:[A-Za-z0-9]{8,64}", key):
        raise ConfigError(
            "internet_archive_key must hold both keys of https://archive.org/account/s3.php, "
            "as accesskey:secret")
    return key


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="wayback")
    parser.add_argument("--live", action="store_true", help="submit. Without it, only count")
    parser.add_argument("--limit", type=int, help="the most addresses in this run")
    parser.add_argument("--category", action="append", choices=[item.value for item in Category])
    args = parser.parse_args(argv)
    try:
        settings = load_settings(Path("/config/collection.yaml"))
        rules = settings.wayback
        if args.live:
            require_live_opt_in(os.environ)
            problems = container_problems() + forbidden_credentials(os.environ)
            problems += attestation_problems(Path("/config/deployment-attestation.yaml"))
            if problems:
                raise SecurityConfigurationError(problems)
            key = load_key()
        log = Log(Path("/data/wayback") / LOG_NAME)
        categories = [Category(name) for name in args.category or rules.categories]
        items = candidates(Path("/data/archive"), categories, log)
    except (ConfigError, SecurityConfigurationError, ValidationError) as exc:
        sys.exit(f"submission refused: {exc}")
    except (OSError, UnsafePathError) as exc:
        sys.exit(f"submission failed: {type(exc).__name__}. Check the archive and its folder")
    print(f"{len(items)} addresses are not submitted yet: " + (", ".join(
        f"{count} {kind}" for kind, count in Counter(i.kind for i in items).most_common())
        or "none"))
    print(f"{sum(item.size for item in items) / 1e9:.1f} GB, and "
          f"{sum(item.sha256 is None for item in items)} of unknown size", flush=True)
    items = items[: args.limit] if args.limit is not None else items
    if not args.live:
        print("nothing was sent. Add --live to submit")
        return
    print(f"Submitting {len(items)}, at the same time: {rules.max_active}", flush=True)
    submitter = Submitter(
        Service(HttpsUpstream(), key, settings.run.user_agent, rules.keep_days), log, rules)
    try:
        asyncio.run(submitter.run(items))
        print("submission complete")
    except Stop as exc:
        print(f"submission ended early: {exc}")
    except KeyboardInterrupt:
        print("submission interrupted. The next run goes on")
    print(submitter.summary(), flush=True)


if __name__ == "__main__":
    main()
