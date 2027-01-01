"""Judge saved call logs: may they be copied to a public archive?

Two independent checks read the whole text of every log. Patterns settle the certain cases without
a model. Otherwise a model answers a checklist, and "safe" needs both: the model found nothing, and
no pattern saw a sign of private details. What was not read completely is never "safe".

It reads the archive and writes only its own folder, so it can run beside a collection.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from police_archive.agent.tools import InvalidToolCall, parse_call
from police_archive.llm.base import LlmError
from police_archive.llm.session import RunModel
from police_archive.models import Category, Classification, ExtractionStatus
from police_archive.orchestration.experiment_report import csv_text
from police_archive.privacy.rules import CERTAIN, signs
from police_archive.privacy.tools import TOOLS
from police_archive.privacy.verdicts import RULES, Verdict, verdict_of
from police_archive.util import (
    UnsafePathError, atomic_write_text, iso, new_run_id, read_regular, resolve_inside,
)

CALLS = frozenset(kind.value for kind in Classification if kind.category is Category.CALLS)
PART_CHARS = 30_000
MAX_PARTS = 10  # Of one log. A larger one is read in samples, and then never counts as safe.
BEGINNING_CHARS = 600  # Of the log, shown with each later part: the names of the columns.
MAX_BYTES = 30_000_000  # Of text. A few are read at the same time.
MAX_FAILURES = 10  # In a row. Then something is wrong with the service, not with a log.
_UNREAD = re.compile(r"pages_with_errors|scanned_pages_not_read|ocr_failed|time_limit")
_ENCODING = re.compile(r"encoding:([\w-]+)")


@dataclass(frozen=True)
class CallLog:
    department: str
    agency: str
    kind: str
    format: str
    url: str
    sha256: str
    original: str
    extracted: tuple[str, ...]
    encoding: str | None  # Set if the original is text itself, such as a csv file.
    incomplete: bool


def call_logs(archive: Path) -> Iterator[CallLog]:
    """Every saved version, each content once."""
    seen = set()
    for path in sorted(archive.glob("US/*/*/*/manifest.jsonl")):
        with path.open("rb") as lines:
            for line in lines:
                try:
                    entry = json.loads(line)
                    if entry["classification"] not in CALLS or entry["sha256"] in seen:
                        continue
                    detail = entry.get("extraction_detail") or ""
                    encoding = None
                    if entry["extraction_status"] == ExtractionStatus.NATIVE:
                        known = _ENCODING.search(detail)
                        encoding = known[1] if known else "utf-8"
                    log = CallLog(
                        entry["department_id"], entry["publishing_agency"],
                        entry["classification"], entry["format"], entry["source_url"],
                        entry["sha256"], entry["original_path"],
                        tuple(item["path"] for item in entry["extracted"]),
                        encoding, bool(_UNREAD.search(detail)))
                except (ValueError, KeyError, TypeError):
                    continue  # A line that is being written just now. The next review sees it.
                seen.add(log.sha256)
                yield log


def in_turn(logs: Iterable[CallLog]) -> list[CallLog]:
    """One of each department, then the next of each, so that a short review sees many layouts."""
    waiting: dict[str, deque[CallLog]] = defaultdict(deque)
    for log in logs:
        waiting[log.department].append(log)
    queue, result = deque(waiting.values()), []
    while queue:
        logs_of_one = queue.popleft()
        result.append(logs_of_one.popleft())
        if logs_of_one:
            queue.append(logs_of_one)
    return result


@dataclass
class Text:
    parts: list[str]
    signs: set[str]
    complete: bool


def _clean(text: str) -> str:
    """Control characters would take up to six characters each in the observation."""
    return "".join(c if c in "\n\t" or c.isprintable() else " " for c in text)


def split(text: str) -> list[str]:
    """Parts that end at the end of a line, if there is one."""
    parts, start = [], 0
    while start < len(text):
        end = min(start + PART_CHARS, len(text))
        if end < len(text) and (cut := text.rfind("\n", start, end)) > start:
            end = cut + 1
        parts.append(text[start:end])
        start = end
    return parts


def read(archive: Path, log: CallLog) -> Text:
    """Raises UnsafePathError, OSError or LookupError if it cannot be read at all."""
    def content(path: str, encoding: str = "utf-8") -> str:
        return read_regular(resolve_inside(archive, path), MAX_BYTES).decode(encoding, "replace")
    text = content(log.original, log.encoding) if log.encoding else "\n".join(
        content(path) for path in log.extracted)
    found = signs(text, table=log.format in ("csv", "xlsx"))
    if log.format == "html":  # The copy would have the whole page, also what it does not show.
        found |= signs(content(log.original)) & CERTAIN
    parts = [part for part in split(_clean(text)) if part.strip()]
    complete = bool(parts) and not log.incomplete
    if len(parts) > MAX_PARTS:
        last = len(parts) - 1
        parts = [parts[number * last // (MAX_PARTS - 1)] for number in range(MAX_PARTS)]
        complete = False
    return Text(parts, found, complete)


def observation(log: CallLog, text: Text, number: int) -> str:
    seen = {"agency": log.agency, "kind": log.kind, "format": log.format,
            "part": f"{number + 1} of {len(text.parts)}", "text": text.parts[number]}
    if number:
        seen["beginning_of_the_log"] = text.parts[0][:BEGINNING_CHARS]
    return json.dumps(seen, ensure_ascii=False)


class NoAnswer(Exception):
    """The model did not fill in the checklist, twice."""


async def _ask(model: RunModel, question: str) -> dict[str, str]:
    """The worst answers, if it called the tool more than once."""
    for _ in range(2):
        answers: dict[str, str] = {}
        for call in (await model.decide(question)).calls:
            try:
                given = parse_call(call.name, call.arguments, TOOLS).model_dump()
            except InvalidToolCall:
                continue
            for name, answer in given.items():
                answers[name] = max(answers.get(name, "no"), answer, key=_WORST.index)
        if answers:
            return answers
    raise NoAnswer


_WORST = ("no", "unsure", "yes")


async def judge(archive: Path, log: CallLog, model: RunModel) -> tuple[Verdict, list[str], str]:
    """(verdict, what led to it, who decided). Raises LlmError or NoAnswer."""
    try:
        text = await asyncio.to_thread(read, archive, log)
    except (OSError, UnsafePathError, LookupError):
        return Verdict.UNCLEAR, ["cannot_be_read"], "patterns"
    if certain := sorted(text.signs & CERTAIN):
        return Verdict.PRIVATE, certain, "patterns"
    if not text.parts:
        return Verdict.UNCLEAR, ["no_text"], "patterns"
    unsure: set[str] = set()
    for number in range(len(text.parts)):
        answers = await _ask(model, observation(log, text, number))
        if answers.pop("unreadable") != "no":
            unsure.add("unreadable")
        if private := sorted(name for name, answer in answers.items() if answer == "yes"):
            return Verdict.PRIVATE, private, model.config.setting
        unsure |= {name for name, answer in answers.items() if answer == "unsure"}
    unsure |= {f"pattern_{sign}" for sign in text.signs}
    if not text.complete:
        unsure.add("not_read_completely")
    return (Verdict.UNCLEAR if unsure else Verdict.SAFE), sorted(unsure), model.config.setting


async def review(
    archive: Path, logs: list[CallLog], model: RunModel, add: Callable[[dict[str, Any]], None],
    *, workers: int, say: Callable[[str], None] = lambda _: None,
) -> Counter[str]:
    """Judge them all, `workers` at a time. Each verdict is kept at once, so a review that is cut
    off goes on with the rest the next time. What fails keeps no verdict."""
    waiting, counts = iter(logs), Counter[str]()
    failures = 0

    async def worker() -> None:
        nonlocal failures
        for log in waiting:
            if model.halted or failures >= MAX_FAILURES:
                return
            try:
                verdict, reasons, by = await judge(archive, log, model)
            except (LlmError, NoAnswer):
                failures += 1
                counts["failed"] += 1
                continue
            failures = 0
            add({"at": iso(), "sha256": log.sha256, "department": log.department,
                 "verdict": verdict.value, "reasons": reasons, "by": by, "rules": RULES})
            counts[verdict.value] += 1
            if (done := counts.total()) % 25 == 0:
                say(f"{done} of {len(logs)}: {summary(counts)}")

    await asyncio.gather(*(worker() for _ in range(workers)))
    return counts


def summary(counts: Counter[str]) -> str:
    return ", ".join(f"{counts[name]} {name}" for name in (*Verdict, "failed")
                     if counts[name] or name != "failed")


def overview(logs: list[CallLog], records: dict[str, dict[str, Any]]) -> list[str]:
    """Counts only."""
    verdicts = {log.sha256: verdict_of(records.get(log.sha256)) for log in logs}
    counts = Counter(verdict.value for verdict in verdicts.values() if verdict)
    missing = len(logs) - counts.total()
    departments = defaultdict(set)
    for log in logs:
        departments[verdicts[log.sha256]].add(log.department)
    lines = [f"{len(logs)} call logs of {len({log.department for log in logs})} departments are "
             f"saved. {missing} have no verdict yet"]
    for verdict in Verdict:
        reasons = Counter(reason for sha, own in verdicts.items() if own is verdict
                          for reason in records[sha].get("reasons", []))
        why = ", ".join(f"{count} {name}" for name, count in reasons.most_common())
        lines.append(f"  {verdict.value}: {counts[verdict.value]} of "
                     f"{len(departments[verdict])} departments" + (f" ({why})" if why else ""))
    return lines


def write_sample(
    folder: Path, logs: list[CallLog], records: dict[str, dict[str, Any]], size: int,
    choose: random.Random | None = None,
) -> Path | None:
    """Up to `size` logs of each verdict, mixed, from as many departments as there are. You judge
    sample.csv by opening the addresses, and only then look at sample-key.csv."""
    choose = choose or random.Random()
    picked = []
    for verdict in Verdict:
        own = [log for log in logs if verdict_of(records.get(log.sha256)) is verdict]
        choose.shuffle(own)
        turns = in_turn(own)
        picked += [(verdict, log) for log in turns[:size]]
    if not picked:
        return None
    choose.shuffle(picked)
    rows: list[list[object]] = [["number", "department", "url", "safe, unclear or private"]]
    key: list[list[object]] = [["number", "verdict", "reasons", "by"]]
    for number, (verdict, log) in enumerate(picked, 1):
        record = records[log.sha256]
        rows.append([number, log.department, log.url, ""])
        key.append([number, verdict.value, " ".join(record["reasons"]), record["by"]])
    target = folder / "samples" / new_run_id()
    atomic_write_text(target / "sample.csv", csv_text(rows))
    atomic_write_text(target / "sample-key.csv", csv_text(key))
    return target
