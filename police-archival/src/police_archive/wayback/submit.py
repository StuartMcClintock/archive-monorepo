"""Submit the addresses of public files to the Wayback Machine, slowly, and note the answers.

One batch job, apart from everything that collects. It reads the archive, holds the key of an
Internet Archive account, and talks to one address, which is fixed here. It sends addresses only,
never a file: the Internet Archive fetches each one itself. No model takes part.

Before each submission it looks up the first copy that the Wayback Machine has, and notes that, so
that the record shows which files were not there before. Without this answer nothing is sent.

It reads the list again and again, so what a collection finds meanwhile is submitted too, and ends
when no collection is running and nothing is left.

The interface is Save Page Now 2. Its documentation is a draft that changes, so an answer that is
not understood counts as a failure, and several in a row end the run:
https://docs.google.com/document/d/1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pydantic import ValidationError

from police_archive.config import ConfigError, WaybackSettings, load_settings
from police_archive.models import Category, Classification
from police_archive.network.connector import KeptUpstream, Upstream, UpstreamError
from police_archive.network.url_policy import PolicyError, host_of, normalize_url
from police_archive.privacy.verdicts import (
    LEVELS,
    STRICTEST,
    Verdict,
    read_records,
    strictest,
    verdict_of,
)
from police_archive.security.preflight import (
    SecurityConfigurationError,
    attestation_problems,
    container_problems,
    forbidden_credentials,
    require_live_opt_in,
)
from police_archive.storage.memory import stable_url
from police_archive.util import (
    COLLECTING_NAME,
    UnsafePathError,
    atomic_write_json,
    iso,
    new_run_id,
    read_regular,
)
from police_archive.wayback.history import DAILY, RECORD, SESSION, History, tomorrow

SAVE = "https://web.archive.org/save"
STATUS = f"{SAVE}/status"
INDEX = "https://web.archive.org/cdx/search/cdx"  # Documented, and needs no key.
SECRET = Path("/run/secrets/internet_archive_key")
LOG_NAME = RECORD
MAX_FILE = 256 * 1024 * 1024  # Of our own manifests and lists.
MAX_LIST = 1024 * 1024 * 1024  # Of the list for a Mac, which is about all departments.
MAX_ANSWER = 16 * 1024 * 1024  # The answer about a page lists everything that it loaded.
TIMEOUT = 60.0
SHORT_TIMEOUT = 20.0  # For questions. They take a second or two, and can be asked again.
POLL_SECONDS = 15.0
GIVE_UP_SECONDS = 900.0  # The answer about a job is kept for a limited time only.
FIRST_WAIT, LONGEST_WAIT = 60.0, 900.0  # After a refusal. It doubles.
NO_ANSWER_WAIT = 10.0  # One lost connection is no refusal. The second in a row counts as one.
LOOK_PAUSE = 4.0  # After a look without a submission. The index refuses about one a second.
MAX_REFUSALS = 6  # Of the service, in a row.
MAX_HOST_REFUSALS = 5  # Of one website, in a row. Then the others have their turn.
MAX_TRIES = 3  # In as many runs.
SHOW_EVERY = 25
READ_AGAIN_SECONDS = 600.0
# Longer than that, so the list is read once more after a collection has ended. One that was just
# started may also need some minutes until it shows.
QUIET_SECONDS = 900.0
SERVICE_PAUSE = 900.0
SESSION_WAITS = (900, 1800, 3600)
RECOVERY_SECONDS = 3600  # After the cooldown ends, one capture per minute, one at a time.
PROGRESS_NAME = "progress.json"
LIST_NAME = "addresses.json"  # On a Mac, instead of the archive. See ./infra wayback.
KEYCHAIN = "archival-internet-archive-key"
HELD_SECONDS = 3600.0  # How far back the dashboard is told what held the job up.
PROGRESS_SECONDS = 15.0  # After 5 minutes without one, the dashboard says it stopped.

SAVED, HAD, FAILED, RETRY = "saved", "already_there", "failed", "try_again"
SENT = "sent"  # Accepted, without a result yet.
NONE = "none"  # Instead of the time of the first copy.
_DONE = frozenset({SAVED, HAD, FAILED})
# For the operator, after the name of what was asked.
_ASKED = {INDEX: "its index", SAVE: "its submission service"}
_NO_ANSWER = {
    "timeout": "did not answer in time", "transport_error": "refused or lost the connection",
    "dns_failure": "could not be found, so this computer may be offline",
}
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


class Later(Stop):
    """It cannot go on now. A run that is allowed to wait goes on after `seconds`."""

    def __init__(self, message: str, seconds: float, whole_day: bool = False) -> None:
        super().__init__(message)
        self.seconds, self.whole_day = seconds, whole_day


class SessionLimit(Later):
    """The account must rest, even if other requests succeeded in between."""

    def __init__(self, seconds: float, pause_polling: bool) -> None:
        super().__init__(f"{SESSION}: pausing new captures", seconds)
        self.pause_polling = pause_polling


def retry_after(headers: dict[str, str], now: datetime) -> int:
    asked = headers.get("retry-after", "").strip()
    if re.fullmatch(r"[0-9]{1,9}", asked):
        return int(asked)
    try:
        return max(0, math.ceil((parsedate_to_datetime(asked) - now).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 0


@dataclass(frozen=True)
class Source:
    """Where new addresses come from while a run goes on."""

    items: Callable[[], list[Item]]
    collecting: Callable[[], bool]
    patient: bool = False  # Waiting costs nothing, as on your own computer.


def is_collecting(archive: Path) -> bool:
    """Whether a collection holds its lock, also while it waits for a plan limit. Never waits."""
    try:
        descriptor = os.open(archive / COLLECTING_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(descriptor)
    return False


@dataclass
class Item:
    url: str
    department: str
    kind: str
    sha256: str | None = None  # None: this archive has no copy.
    size: int = 0
    changed: bool = False  # An older version was submitted before.
    tries: int = 0
    before: str | None = None  # The first copy at the time of `checked`, or NONE.
    checked: str | None = None

    @property
    def key(self) -> tuple[str, str | None]:
        return stable_url(self.url), self.sha256


@dataclass
class Log:
    """What was submitted, one line per answer. The last line about an address counts."""

    path: Path
    last: dict[str, dict[str, Any]] = field(default_factory=dict)
    first: dict[str, dict[str, Any]] = field(default_factory=dict)  # Were not there before.
    now: Callable[[], datetime] = lambda: datetime.now(UTC)  # As the submitter.

    read_only: bool = False
    history: History = field(init=False)

    def __post_init__(self) -> None:
        self.history = History(self.path.parent, read_only=self.read_only)
        self.history.sync()
        for key, latest, first in self.history.db.execute("SELECT key,latest,first_save FROM urls"):
            self.last[key] = json.loads(latest)
            if first:
                self.first[key] = json.loads(first)

    def _keep(self, line: dict[str, Any]) -> None:
        key = stable_url(line["url"])
        self.last[key] = line
        if line.get("status") == SAVED and line.get("first_copy_before") == NONE:
            self.first[key] = line  # For good, also if a later version is submitted.

    def write(self, item: Item, status: str, **more: Any) -> None:
        if self.read_only:
            raise ConfigError("cannot submit in a dry run")
        known = {"sha256": item.sha256, "size": item.size or None, "tries": item.tries or None,
                 "changed": item.changed or None, "first_copy_before": item.before,
                 "looked_up_at": item.checked}
        line = {"at": iso(self.now()), "status": status, "url": item.url,
                "department_id": item.department,
                "category": Classification(item.kind).category.value,
                "classification": item.kind}
        line |= {key: value for key, value in (known | more).items() if value is not None}
        if self.history.run_id:
            line["run_id"] = self.history.run_id
        raw = (json.dumps(line, ensure_ascii=False) + "\n").encode()
        with self.path.open("ab") as handle:
            if handle.tell() != self.history.offset:
                raise ConfigError("the submission record changed during this run")
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        with self.history.db:
            self.history.index(raw)
        self._keep(line)

    def totals(self) -> list[str]:
        """Of all runs. An address counts once: as new if it ever was, else by its last result."""
        groups: dict[str, Counter[str]] = defaultdict(Counter)
        for key, line in (self.last | self.first).items():
            name = "first" if key in self.first else str(line.get("status"))
            groups[name][str(line.get("classification"))] += 1
        words = {"first": "were not in the Wayback Machine before, and now are",
                 SAVED: "had an older copy, and now a new one",
                 HAD: "were already there", FAILED: "failed", RETRY: "to try again",
                 SENT: "were sent, without a result yet"}
        return [f"  {sum(groups[key].values())} {word}: " + ", ".join(
                    f"{count} {kind}" for kind, count in groups[key].most_common())
                for key, word in words.items() if groups[key]] or ["  nothing yet"]

    def bytes_of(self, day: str) -> int:
        return self.history.bytes_of(day)


def is_final(line: dict[str, Any]) -> bool:
    """No run asks again, unless the file changes."""
    tries = line.get("tries")
    return line.get("status") in _DONE or (type(tries) is int and tries >= MAX_TRIES)


class Progress:
    """How much of the whole list has an answer, over all runs, for the dashboard."""

    def __init__(self, path: Path, items: Callable[[], list[Item]], log: Log) -> None:
        self._path, self._items, self._log = path, items, log
        self._open: set[str] = set()
        self._total = 0
        self._started = iso()
        self.collecting = False

    def read(self) -> None:
        try:
            self._open = {stable_url(item.url) for item in self._items()}
        except (OSError, ValueError):  # For example moved a moment ago.
            return
        answered = {key for key, line in self._log.last.items() if is_final(line)}
        self._total = len(self._open | answered)

    def answered(self, item: Item) -> None:
        self._open.discard(stable_url(item.url))

    def write(self, state: str, until: str | None = None, message: str | None = None,
              held: dict[str, Any] | None = None) -> None:
        with contextlib.suppress(OSError):  # Never worth ending a run.
            atomic_write_json(self._path, {
                "at": iso(), "started_at": self._started, "state": state, "until": until,
                "message": message, "total": self._total, "left": len(self._open),
                "collecting": self.collecting, "held": held})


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


def _departments(archive: Path) -> Iterator[tuple[str, list[Any], list[Any]]]:
    """(department, files of which only the address is noted, saved files)"""
    if archive.name == LIST_NAME:
        for name, files in json.loads(read_regular(archive, MAX_LIST))["departments"].items():
            yield name, files["noted"], files["saved"]
        return
    for folder in sorted(archive.glob("US/*/*")):
        try:
            data = json.loads(read_regular(folder / "left-out.json", MAX_FILE))["files"]
            noted = list(data.values())
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnsafePathError):
            noted = []
        yield folder.name, noted, [
            entry for path in sorted(folder.glob("*/manifest.jsonl")) for entry in _lines(path)]


_CALLS = frozenset(kind.value for kind in Classification if kind.category is Category.CALLS)


@dataclass
class Privacy:
    """Which call logs may be submitted, by what review-call-logs found out about them."""

    level: int = STRICTEST
    reviews: Path | None = None  # On a Mac, the list has the verdicts itself.
    held_back: Counter[str] = field(default_factory=Counter)  # Of the latest list.

    def records(self) -> dict[str, dict[str, Any]]:
        return read_records(self.reviews) if self.reviews else {}

    def allows(self, versions: list[Verdict | None]) -> bool:
        if LEVELS[self.level].issuperset(versions):
            return True
        self.held_back[strictest(versions) or "not reviewed"] += 1
        return False


def candidates(
    archive: Path, kinds: Iterable[Classification], log: Log, rules: WaybackSettings,
    privacy: Privacy | None = None,
) -> list[Item]:
    """Public files that were not submitted yet, in the order in which to submit them."""
    privacy = privacy or Privacy()
    privacy.held_back.clear()
    records = privacy.records()
    # Of every address that is a call log somewhere: the verdicts about all its saved versions.
    judged: dict[str, list[Verdict | None]] = defaultdict(list)
    wanted = {kind.value for kind in kinds}
    left_out: dict[str, list[Item]] = defaultdict(list)
    kept: dict[str, dict[str, tuple[int, Item]]] = defaultdict(dict)  # The newest version.
    for department, noted, files in _departments(archive):
        for entry in noted:
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                continue
            # The first lists had only packets and agendas, and did not say which.
            kind = entry.get("classification") or (
                "meeting_packet" if entry.get("why") == "kind_left_out_for_now"
                else "meeting_agenda")
            if kind in _CALLS:
                judged[stable_url(entry["url"])].append(None)  # Nobody has its text.
            if kind in wanted:
                left_out[department].append(Item(entry["url"], department, kind))
        for entry in files:
            url, version = entry.get("source_url"), entry.get("version")
            if not isinstance(url, str):
                continue
            if entry.get("classification") in _CALLS:
                judged[stable_url(url)].append(
                    verdict_of(entry.get("review") or records.get(str(entry.get("sha256")))))
            if entry.get("classification") not in wanted:
                continue
            version = version if isinstance(version, int) else 1
            known = kept[department].get(stable_url(url))
            if known is None or version >= known[0]:
                size = entry["size"] if type(entry.get("size")) is int else 0
                kept[department][stable_url(url)] = version, Item(
                    url, department, entry["classification"], entry.get("sha256"), size)
    found, seen = [], set()
    departments = [left_out[name] + [item for _, item in kept[name].values()]
                   for name in sorted(left_out.keys() | kept.keys())]
    for lists in _rounds(departments, rules):
        for item in _in_turn(lists):
            key = stable_url(item.url)
            before = log.last.get(key, {})
            item.tries = before.get("tries", 0) if type(before.get("tries", 0)) is int else 0
            item.changed = bool(item.sha256 and before.get("sha256")
                                and item.sha256 != before["sha256"])
            new = item.changed
            if before.get("status") in (SENT, RETRY) and before.get("changed"):
                item.changed = True  # The new version did not get there yet.
            if before.get("status") == SENT or before.get("code") == "no-result":
                # A copy that is there by now can be the one that was asked for then.
                item.before, item.checked = before.get("first_copy_before"), before.get(
                    "looked_up_at")
            done = before.get("status") in _DONE or item.tries >= MAX_TRIES
            if key in seen or (done and not new):
                continue
            seen.add(key)
            if key in judged and not privacy.allows(judged[key]):
                continue
            try:
                item.url = normalize_url(item.url)
            except PolicyError:
                continue
            item.tries = 0 if new else item.tries
            found.append(item)
    return found


def _rounds(departments: list[list[Item]], rules: WaybackSettings) -> list[list[list[Item]]]:
    """Each department's most valuable files first, but only so many before the next round. What
    was submitted already counts, so a new run goes on with the same round. Within a round, the
    kinds follow each other, and of each kind what nobody kept comes first."""
    place = {kind.value: number for number, kind in enumerate(rules.order)}
    groups: dict[tuple[int, int], list[list[Item]]] = defaultdict(list)
    for items in departments:
        unique = list({stable_url(item.url): item for item in items}.values())
        unique.sort(key=lambda item: place.get(item.kind, len(place)))
        own: dict[tuple[int, int], list[Item]] = defaultdict(list)
        for number, item in enumerate(unique):
            own[number // rules.department_round, place.get(item.kind, len(place))].append(item)
        for key, some in own.items():
            groups[key].append(some)
    return [groups[key] for key in sorted(groups)]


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
    """The three requests that are needed. Every answer is checked before it is used."""

    def __init__(self, upstream: Upstream, key: str, agent: str, keep_days: int) -> None:
        self._upstream = upstream
        self._keep_days = keep_days
        self._agent = agent
        self._headers = {
            "Accept": "application/json", "Accept-Encoding": "identity",
            "Authorization": f"LOW {key}", "User-Agent": agent,
            "Content-Type": "application/x-www-form-urlencoded",
        }

    async def first_copy(self, url: str) -> tuple[int, dict[str, str], Any]:
        """The oldest copy of a page or file, but not of an error."""
        query = urlencode({"url": url, "output": "json", "fl": "timestamp", "limit": "1",
                           "filter": "statuscode:200"})
        return await self._request("GET", f"{INDEX}?{query}", {
            "Accept-Encoding": "identity", "User-Agent": self._agent}, timeout=SHORT_TIMEOUT)

    async def submit(self, item: Item) -> tuple[int, dict[str, str], Any]:
        return await self._post(SAVE, {
            "url": item.url,
            # If it has a copy that is newer than this, that one counts. A file that changed since
            # needs a new one.
            "if_not_archived_within": f"{1 if item.changed else self._keep_days}d",
            "delay_wb_availability": "1",  # Costs them less. The copy shows after about 12 hours.
        })

    async def results(self, jobs: Iterable[str]) -> tuple[int, dict[str, str], Any]:
        return await self._post(STATUS, {"job_ids": ",".join(jobs)}, SHORT_TIMEOUT)

    async def _post(
        self, url: str, form: dict[str, str], timeout: float = TIMEOUT,
    ) -> tuple[int, dict[str, str], Any]:
        return await self._request("POST", url, self._headers, urlencode(form).encode(), timeout)

    async def _request(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None = None,
        timeout: float = TIMEOUT,
    ) -> tuple[int, dict[str, str], Any]:
        """Status 0 means that there was no answer. Then "no-answer" says why."""
        data = bytearray()
        try:
            async with (
                asyncio.timeout(timeout),
                self._upstream.open(method, url, headers, timeout, body) as response,
            ):
                async for chunk in response.body:
                    data += chunk
                    if len(data) > MAX_ANSWER:
                        return 0, {"no-answer": "sent too much"}, None
        except (UpstreamError, TimeoutError) as exc:
            code = exc.code if isinstance(exc, UpstreamError) else "timeout"
            return 0, {"no-answer": _NO_ANSWER.get(code, "did not answer properly")}, None
        try:
            return response.status, response.headers, json.loads(data)
        except ValueError:
            return response.status, response.headers, None


@dataclass
class _Job:
    item: Item
    since: float | None
    sent: datetime


class Submitter:
    def __init__(
        self, service: Service, log: Log, rules: WaybackSettings, *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        progress: Progress | None = None,
    ) -> None:
        self._progress, self._told = progress, (-PROGRESS_SECONDS, "")
        self._pause: tuple[float, str, str] | None = None  # Until when, also as text, and why.
        self._held: deque[tuple[float, float, str]] = deque()  # (when, for how long, why)
        self._captured = False  # Whether the latest item needed a submission.
        self._service, self._log, self._rules = service, log, rules
        self._sleep, self._clock, self._now = sleep, clock, now
        self._jobs: dict[str, _Job] = {}
        self._refusals: Counter[str] = Counter()
        self._host_refusals: Counter[str] = Counter()
        self._handled: set[tuple[str, str | None]] = set()  # In this run.
        self._shown = 0
        self._blocked_until = 0.0
        self._blocked_seconds = 0.0
        self._recovery_until = 0.0
        self._capture_started = 0.0
        self.counts: Counter[str] = Counter()
        self.codes: Counter[str] = Counter()

    async def run(self, items: list[Item], source: Source | None = None) -> None:
        """Returns when all is done. Raises Stop if the service, or a limit, ends it before."""
        history = self._log.history
        history.run_id = new_run_id()
        history.note("runs", self._now(), state="started")
        state = "interrupted"
        try:
            await self._process(items, source)
            state = "complete"
        except Stop:
            state = "ended"
            raise
        finally:
            history.note("runs", self._now(), state=state, counts=self.counts, codes=self.codes,
                         waiting_seconds=round(self._blocked_seconds))

    async def _process(self, items: list[Item], source: Source | None) -> None:
        waiting = deque(self._eligible(items))
        next_submit = next_poll = now = self._clock()
        history = self._log.history
        prior = history.last_session_limit()
        if prior.get("retry_at"):
            remaining = (datetime.fromisoformat(prior["retry_at"]) - self._now()).total_seconds()
            self._recovery_until = now + remaining + RECOVERY_SECONDS
            if remaining <= 0 and now < self._recovery_until:
                # A restart just after an accepted capture must not start a second one.
                latest = max((row.get("at", "") for row in self._log.last.values()
                              if row.get("status") != HAD), default="")
                if latest:
                    age = (self._now() - datetime.fromisoformat(latest)).total_seconds()
                    next_submit += max(0, 60 - age)
        for scope in ("submit", "poll"):
            event = history.cooldown(scope, self._now())
            if not event:
                continue
            seconds = (datetime.fromisoformat(event["retry_at"]) - self._now()).total_seconds()
            if scope == "poll":
                next_poll += seconds
            else:
                delay = Later(f"resuming {event['code']} cooldown", seconds, True)
                if not self._waits(delay, source):
                    raise delay
                next_submit = max(next_submit, now + seconds)
                self._blocked_until = next_submit
        next_read = now + READ_AGAIN_SECONDS
        quiet: float | None = None  # Since when nothing is left and nothing is being collected.
        problem: Stop | None = None
        if self._progress:
            self._progress.read()
        while True:
            now = self._clock()
            self._tell(now, bool(waiting or self._jobs), source)
            if source and problem is None and now >= next_read:
                waiting = deque(self._new(source, waiting))
                if self._progress:
                    self._progress.read()
                next_read = now + READ_AGAIN_SECONDS
            if not waiting and not self._jobs:
                if source is None or problem:
                    break
                if source.collecting():
                    quiet = None
                elif quiet is None:
                    quiet = now
                elif now - quiet >= QUIET_SECONDS:
                    break
                await self._sleep(60)
                continue
            quiet = None
            recovering = now < self._recovery_until
            capacity = 1 if recovering else self._rules.max_active
            if waiting and problem is None and now >= next_submit and len(self._jobs) < capacity:
                item = waiting.popleft()
                if self._host_refusals[host_of(item.url)] >= MAX_HOST_REFUSALS:
                    self.counts["skipped"] += 1  # Nothing is noted, so the next run tries again.
                    self._handled.add(item.key)
                    continue
                self._captured = False
                try:
                    self._check_day(item)
                    again = await self._submit(item)
                except Stop as exc:
                    if not self._waits(exc, source):
                        problem = exc  # What was accepted still gets its answer noted.
                        continue
                    again = exc.seconds if isinstance(exc, Later) else 0
                if again:
                    waiting.appendleft(item)
                elif not self._log.last.get(item.key[0], {}).get("retry_at"):
                    self._handled.add(item.key)
                ready = now + LOOK_PAUSE
                if self._captured:
                    gap = max(60 if recovering else 0, 60 / self._rules.captures_per_minute)
                    ready = self._capture_started + gap
                next_submit = max(ready, self._clock() + max(1.0, again))
            elif self._jobs and now >= next_poll:
                try:
                    pause = await self._poll() or POLL_SECONDS
                except Stop as exc:
                    pause = POLL_SECONDS
                    refused = self._refusals[STATUS] >= MAX_REFUSALS
                    poll_blocked = isinstance(exc, SessionLimit) and exc.pause_polling
                    if self._waits(exc, source) and isinstance(exc, Later):
                        if poll_blocked:
                            pause = exc.seconds
                            next_submit = max(next_submit, self._clock() + exc.seconds)
                        elif refused:
                            pause = exc.seconds
                        else:
                            next_submit = max(next_submit, self._clock() + exc.seconds)
                    else:
                        problem = problem or exc
                        if refused or poll_blocked:
                            raise problem from None  # The next run asks for these files again.
                next_poll = self._clock() + pause
            elif problem is not None and not self._jobs:
                break
            else:
                times = [next_poll] if self._jobs else []
                if waiting and problem is None and len(self._jobs) < capacity:
                    times.append(next_submit)
                if source and problem is None:
                    times.append(next_read)
                sleep = min(60.0, max(0.05, min(times) - now))
                try:
                    await self._sleep(sleep)
                finally:
                    # Count only time asleep in this process. Concurrent pauses count once.
                    self._blocked_seconds += max(
                        0, min(self._clock(), now + sleep, self._blocked_until) - now)
        if problem:
            raise problem

    def _tell(self, now: float, busy: bool, source: Source | None) -> None:
        if self._progress is None:
            return
        if self._pause and now >= self._pause[0]:
            self._pause = None
        state = "waiting" if self._pause else "submitting" if busy else "watching"
        if state == "submitting" and now < self._recovery_until:
            state = "recovering"
        if state != self._told[1] or now - self._told[0] >= PROGRESS_SECONDS:
            self._told = now, state
            self._progress.collecting = bool(source and source.collecting())
            self._progress.write(state, *(self._pause or (0, None, None))[1:], self._held_up(now))

    def _held_up(self, now: float) -> dict[str, Any]:
        """What refusals cost in the last hour. Without it, a slow run looks like a healthy one."""
        while self._held and sum(self._held[0][:2]) < now - HELD_SECONDS:
            self._held.popleft()
        whys = Counter[str]()
        for at, seconds, why in self._held:
            whys[why] += round(min(now, at + seconds) - max(at, now - HELD_SECONDS))
        return {"seconds": whys.total(), "times": len(self._held),
                "why": whys.most_common(1)[0][0] if whys else None}

    def _eligible(self, items: Iterable[Item]) -> Iterator[Item]:
        now = iso(self._now())
        for item in items:
            if self._log.last.get(item.key[0], {}).get("retry_at", "") <= now:
                yield item

    def _new(self, source: Source, waiting: Iterable[Item]) -> list[Item]:
        """The list as it is now, without what this run has dealt with."""
        try:
            found = source.items()
        except (OSError, ValueError):  # For example moved a moment ago.
            return list(waiting)
        return [item for item in self._eligible(found) if item.key not in self._handled]

    def _waits(self, problem: Stop, source: Source | None) -> bool:
        """A new day always comes. A service that is down is worth the wait only while a collection
        keeps the server on anyway, or if there is no server to pay for."""
        if source is None or not isinstance(problem, Later) or not (
            problem.whole_day or source.patient or source.collecting()
        ):
            return False
        minutes = problem.seconds / 60
        wait = f"{minutes / 60:.1f} hours" if minutes > 90 else f"{minutes:.0f} minutes"
        print(f"{iso(self._now())} waiting for {wait}: {problem}", flush=True)
        until = self._now() + timedelta(seconds=problem.seconds)
        deadline = self._clock() + problem.seconds
        if not self._pause or deadline >= self._pause[0]:
            self._pause = deadline, iso(until), str(problem)
        return True

    def _tomorrow(self, message: str, code: str, service: str) -> Later:
        now = self._now()
        midnight = tomorrow(now)
        self._blocked_until = self._clock() + (midnight - now).total_seconds()
        self._log.history.note("events", now, scope="submit", service=service,
                               code=code, retry_at=iso(midnight))
        return Later(message, (midnight - now).total_seconds(), whole_day=True)

    def _check_day(self, item: Item) -> None:
        used = self._log.bytes_of(f"{self._now():%Y-%m-%d}")
        used += sum(job.item.size for job in self._jobs.values())
        if used and used + item.size > self._rules.max_daily_bytes:
            raise self._tomorrow("today's share is used up (wayback.max_daily_bytes). "
                                 "Run it again after midnight UTC", "local-daily-bytes", "local")

    async def _submit(self, item: Item) -> float:
        """0 if the item is dealt with, else the seconds after which to try it again."""
        if item.before is None:
            status, headers, answer = await self._service.first_copy(item.url)
            found = _first(answer) if status == 200 else None
            if found is None:
                return self._refused(INDEX, headers, f"index_http_{status}", status == 0, status)
            self._refusals[INDEX] = 0
            item.before, item.checked = found, iso(self._now())
            oldest = self._now() - timedelta(days=self._rules.keep_days)
            if found != NONE and _time(found) > oldest and not item.changed:
                self._note(item, HAD, timestamp=found)
                return 0
        sent = self._now()
        self._captured = True
        self._capture_started = self._clock()
        status, headers, answer = await self._service.submit(item)
        if status == 401:
            raise Stop("the Internet Archive refuses the key: "
                       "sudo archival set-secret police internet_archive_key")
        answer = answer if isinstance(answer, dict) else {}
        code = _code(answer)
        job = answer.get("job_id")
        if code == SESSION:
            raise self._session_limit("submit", headers, status)
        if code in _USED_UP:
            raise self._tomorrow("the Internet Archive takes no more from this account today",
                                 code, "submit")
        if status == 200 and "same snapshot" in str(answer.get("message")).lower():
            self._refusals[SAVE] = 0
            # There was none at the look before, so this one was made since, for an earlier request.
            self._note(item, SAVED if item.before == NONE else HAD)
            return 0
        if status == 200 and isinstance(job, str) and re.fullmatch(r"[\w-]{8,100}", job):
            self._refusals[SAVE] = 0
            self._jobs[job] = _Job(item, self._clock(), sent)
            self._log.write(item, SENT, job_id=job)
            return 0
        if status == 429 and code != DAILY:
            return self._refused(SAVE, headers, "http_429", False, status)
        if code:
            self._refusals[SAVE] = 0
            self._judge(item, code, "submit")
            return 0
        return self._refused(SAVE, headers, code or f"http_{status}", status == 0, status)

    def _session_limit(self, service: str, headers: dict[str, str], status: int,
                       *, pause_polling: bool = False) -> SessionLimit:
        now = self._now()
        history = self._log.history
        level = 0
        if self._clock() < self._recovery_until:
            last = history.last_session_limit()
            level = min(last.get("level", 0) + 1, len(SESSION_WAITS) - 1)
        wait = max(SESSION_WAITS[level], retry_after(headers, now))
        # Round the stored deadline up, so a restart cannot shorten the server's delay.
        deadline = now + timedelta(seconds=wait)
        if deadline.microsecond:
            deadline = deadline.replace(microsecond=0) + timedelta(seconds=1)
        history.note("events", now, scope="submit", service=service, code=SESSION, level=level,
                     http_status=status, retry_at=iso(deadline), wait_seconds=wait)
        self.codes[SESSION] += 1
        clock = self._clock()
        self._recovery_until = clock + wait + RECOVERY_SECONDS
        self._blocked_until = max(self._blocked_until, clock + wait)
        self._held.append((clock, wait, "the Internet Archive session is full"))
        return SessionLimit(wait, pause_polling)

    def _refused(
        self, what: str, headers: dict[str, str], code: str, no_answer: bool,
        status: int | None = None,
    ) -> float:
        """The service has no room, or gave an answer that is not understood."""
        self._refusals[what] += 1
        self.codes[code] += 1
        wait = self._wait_after(what, headers, no_answer)
        now = self._now()
        self._log.history.note(
            "events", now, scope="poll" if what == STATUS else "submit",
            service={INDEX: "index", SAVE: "submit", STATUS: "poll"}[what],
            code=code, http_status=status, reason=headers.get("no-answer"),
            retry_at=iso(now + timedelta(seconds=wait)), wait_seconds=wait)
        if what in _ASKED:  # Questions about results hold nothing up.
            self._blocked_until = max(self._blocked_until, self._clock() + wait)
            reason = headers.get("no-answer") if no_answer else (
                f"answered with {code.rpartition('http_')[2]}")
            self._held.append((self._clock(), wait, f"{_ASKED[what]} {reason}"))
        if self._refusals[what] >= MAX_REFUSALS:
            raise Later(f"the Internet Archive refused {MAX_REFUSALS} requests in a row ({code}). "
                        "Try again later", wait)
        return wait

    def _wait_after(self, what: str, headers: dict[str, str], no_answer: bool) -> float:
        if self._refusals[what] >= MAX_REFUSALS:
            return max(SERVICE_PAUSE, retry_after(headers, self._now()))
        if no_answer and self._refusals[what] == 1:
            return NO_ANSWER_WAIT
        wait = min(LONGEST_WAIT, FIRST_WAIT * 2 ** (self._refusals[what] - 1))
        return max(wait, retry_after(headers, self._now()))

    async def _poll(self) -> float:
        """0, or the seconds after which to ask again. New files are submitted meanwhile."""
        status, headers, answer = await self._service.results(self._jobs)
        if isinstance(answer, dict) and _code(answer) == SESSION and not answer.get("job_id"):
            for job in self._jobs.values():
                job.since = None
            raise self._session_limit("poll", headers, status, pause_polling=True)
        if status != 200 or not isinstance(answer, list | dict):
            for job in self._jobs.values():
                job.since = None  # Nothing is known about them, so they are not late.
            return self._refused(STATUS, headers, f"status_http_{status}", status == 0, status)
        self._refusals[STATUS] = 0
        for job in self._jobs.values():
            job.since = self._clock() if job.since is None else job.since
        limited = False
        for result in answer if isinstance(answer, list) else [answer]:
            if not isinstance(result, dict) or result.get("job_id") not in self._jobs:
                continue
            if result.get("status") == "success":
                self._success(self._jobs.pop(result["job_id"]), result)
            elif result.get("status") == "error":
                item = self._jobs.pop(result["job_id"]).item
                if _code(result) == SESSION:
                    self._handled.discard(item.key)
                    limited = True
                else:
                    self._judge(item, _code(result) or "unknown")
        if limited:
            raise self._session_limit("poll", headers, status)
        for name, job in list(self._jobs.items()):
            if job.since is not None and self._clock() - job.since > GIVE_UP_SECONDS:
                del self._jobs[name]
                self._judge(job.item, "no-result")
        return 0

    def _success(self, job: _Job, result: dict[str, Any]) -> None:
        stamp = str(result.get("timestamp"))
        self._host_refusals[host_of(job.item.url)] = 0
        if not re.fullmatch(r"\d{14}", stamp):
            return self._judge(job.item, "no-timestamp")
        item, since = job.item, job.sent
        if item.before == NONE and item.checked:  # Earlier than `sent` if an earlier run asked.
            since = datetime.fromisoformat(item.checked)
        status = HAD if _time(stamp) < since - timedelta(minutes=10) else SAVED
        # Not documented, but a second witness if it is there.
        first = result.get("first_archive")
        self._note(item, status, timestamp=stamp,
                   first_archive=first if isinstance(first, bool) else None)

    def _judge(self, item: Item, code: str, service: str = "poll") -> None:
        self.codes[code] += 1
        if code == DAILY:
            self._handled.discard(item.key)
            self._note(item, RETRY, code=code, service=service,
                       retry_at=iso(tomorrow(self._now())))
            return
        if code in _USED_UP:
            self._handled.discard(item.key)  # Not its fault. It is still on the list.
            raise self._tomorrow("the Internet Archive takes no more from this account today",
                                 code, service)
        if code in _HOST:
            self._host_refusals[host_of(item.url)] += 1
        item.tries += 1
        self._note(item, FAILED if code in _FOR_GOOD else RETRY, code=code)

    def _note(self, item: Item, status: str, **more: Any) -> None:
        self._log.write(item, status, **more)
        if self._progress and is_final(self._log.last[stable_url(item.url)]):
            self._progress.answered(item)
        self.counts["first" if status == SAVED and item.before == NONE else status] += 1
        if sum(self.counts.values()) - self._shown >= SHOW_EVERY:
            self._shown = sum(self.counts.values())
            print(self.summary(), flush=True)

    def summary(self) -> str:
        words = {"first": "are there for the first time", SAVED: "have a newer copy",
                 HAD: "were already there",
                 FAILED: "failed", RETRY: "to try again", "skipped": "skipped for now"}
        text = ", ".join(f"{self.counts[key]} {word}" for key, word in words.items()
                         if self.counts[key]) or "nothing yet"
        codes = ", ".join(f"{count} {code}" for code, count in self.codes.most_common(6))
        return f"{iso()} {text}" + (f" ({codes})" if codes else "")


def _time(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def _first(answer: Any) -> str | None:
    """The time in [["timestamp"], ["20020120142510"]], NONE for [], or None if it is neither."""
    if answer == []:
        return NONE
    try:
        header, row = answer
        _time(row[0])
        return str(row[0]) if header == ["timestamp"] else None
    except (TypeError, ValueError, IndexError, KeyError):
        return None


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
    return _checked(key)


def key_of_this_mac() -> str:
    """From the Keychain. It is never an argument or a file, where other programs could see it."""
    found = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN, "-w"],
        capture_output=True, text=True, check=False)
    if found.returncode:
        raise ConfigError("no key in the Keychain of this Mac: ./infra wayback key")
    return _checked(found.stdout.strip())


@contextlib.contextmanager
def only_one(folder: Path) -> Iterator[None]:
    """Two jobs would ask for the same files twice, and pass the limits of the account."""
    descriptor = os.open(folder / ".submitting", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError:
        raise ConfigError("it is already running on this computer") from None
    finally:
        os.close(descriptor)


def _checked(key: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}:[A-Za-z0-9]{8,64}", key):
        raise ConfigError(
            "internet_archive_key must hold both keys of https://archive.org/account/s3.php, "
            "as accesskey:secret")
    return key


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="wayback")
    parser.add_argument("--live", action="store_true", help="submit. Without it, only count")
    parser.add_argument("--limit", type=int,
                        help="only so many addresses, and nothing found meanwhile")
    parser.add_argument("--category", action="append", choices=[item.value for item in Category],
                        help="instead of wayback.categories. May be repeated")
    parser.add_argument("--kind", action="append", choices=[item.value for item in Classification],
                        help="also this one, such as unsolved_case. May be repeated")
    parser.add_argument(
        "--privacy-level", type=int, choices=sorted(LEVELS), default=STRICTEST,
        help="of call logs. 1: submit all, also private ones and those that were not reviewed. "
        "2: those that the review found safe or unclear. 3, the default: only safe ones")
    parser.add_argument("--on-mac", metavar="folder", help=argparse.SUPPRESS)  # ./infra wayback
    args = parser.parse_args(argv)
    if not args.on_mac:
        return _run(args, Path("/config/collection.yaml"), Path("/data/wayback"),
                    Path("/data/archive"), Path("/data/reviews"))
    folder = Path(args.on_mac)
    try:
        with only_one(folder) if args.live else contextlib.nullcontext():
            _run(args, folder.parents[1] / "config/collection.yaml", folder, folder / LIST_NAME)
    except ConfigError as exc:
        sys.exit(f"submission refused: {exc}")


async def _submit_all(
    submitter: Submitter, items: list[Item], source: Source | None, upstream: KeptUpstream,
) -> None:
    try:
        await submitter.run(items, source)
    finally:
        await upstream.aclose()


def _run(args: argparse.Namespace, config: Path, folder: Path, archive: Path,
         reviews: Path | None = None) -> None:
    on_mac = bool(args.on_mac)
    try:
        settings = load_settings(config)
        rules = settings.wayback
        if args.live and on_mac:
            # No container is needed: this job talks to web.archive.org only, and opens no website.
            key = key_of_this_mac()
        elif args.live:
            require_live_opt_in(os.environ)
            problems = container_problems() + forbidden_credentials(os.environ)
            problems += attestation_problems(Path("/config/deployment-attestation.yaml"))
            if problems:
                raise SecurityConfigurationError(problems)
            key = load_key()
        log = Log(folder / LOG_NAME, read_only=not args.live)
        kinds = {Classification(name) for name in args.kind or []}
        usual = {kind for kind in Classification
                 if kind.category in rules.categories and kind not in rules.leave_out}
        if args.category:
            kinds |= {kind for kind in Classification
                      if kind.category in {Category(name) for name in args.category}
                      and kind not in rules.leave_out}
        elif not args.kind:
            kinds = usual
        privacy = Privacy(args.privacy_level, reviews)
        items = candidates(archive, kinds, log, rules, privacy)
        held_back = Counter(privacy.held_back)
        others = candidates(archive, set(Classification) - kinds, log, rules, Privacy(1))
    except (ConfigError, SecurityConfigurationError, ValidationError) as exc:
        sys.exit(f"submission refused: {exc}")
    except (OSError, UnsafePathError, ValueError, KeyError) as exc:
        sys.exit("submission failed: there is no usable list: ./infra wayback list" if on_mac else
                 f"submission failed: {type(exc).__name__}. Check the archive and its folder")
    print(f"{len(items)} addresses are not submitted yet: " + (", ".join(
        f"{count} {kind}" for kind, count in Counter(i.kind for i in items).most_common())
        or "none"))
    print(f"{sum(item.size for item in items) / 1e9:.1f} GB, and "
          f"{sum(item.sha256 is None for item in items)} of unknown size", flush=True)
    if held_back:
        print(f"{held_back.total()} call logs are held back (--privacy-level "
              f"{args.privacy_level}): " + ", ".join(
                  f"{count} {name}" for name, count in held_back.most_common()))
    if others:
        print(f"{len(others)} are not chosen (--category, --kind): " + ", ".join(
            f"{count} {kind}" for kind, count in Counter(i.kind for i in others).most_common()))
    print("\n".join(["All runs so far:", *log.totals()]), flush=True)
    if args.limit is not None:
        now = iso()
        items = [i for i in items if log.last.get(i.key[0], {}).get("retry_at", "") <= now]
        items = items[:args.limit]
    if not args.live:
        print("nothing was sent. " + ("To submit: ./infra wayback run" if on_mac
                                      else "Add --live to submit"))
        return
    print(f"Submitting {len(items)}, at the same time: {rules.max_active}", flush=True)
    # Of the whole list, also if this run is about a part of it.
    progress = Progress(log.path.with_name(PROGRESS_NAME),
                        lambda: candidates(archive, kinds | usual, log, rules, privacy), log)
    upstream = KeptUpstream()
    submitter = Submitter(
        Service(upstream, key, settings.run.user_agent, rules.keep_days), log, rules,
        progress=progress)
    end: tuple[str, str | None] = "ended", "an error. See its output"
    try:
        source = Source(
            lambda: candidates(archive, kinds, log, rules, privacy), lambda: is_collecting(archive),
            patient=on_mac)
        asyncio.run(_submit_all(submitter, items, source if args.limit is None else None, upstream))
        end = "complete", None
        print("submission complete")
    except Stop as exc:
        end = "ended", str(exc)
        print(f"submission ended early: {exc}")
    except KeyboardInterrupt:
        end = "interrupted", None
        print("submission interrupted. The next run goes on")
    finally:
        progress.collecting = is_collecting(archive)
        progress.write(end[0], message=end[1])
    print("\n".join([submitter.summary(), "All runs so far:", *log.totals()]), flush=True)


if __name__ == "__main__":
    main()
