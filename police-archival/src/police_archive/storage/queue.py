"""Files that the model chose and that code downloads later: queue.json in the department's folder.

The model explores the whole website first. Then the files are downloaded without it, those that may
vanish soon before those that will stay. What is left waits here for the next run. If this file is
lost, the pages that offer the files show them to the model again.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field, ValidationError

from police_archive.models import Category, Classification, DateSpan, Strict
from police_archive.storage.memory import stable_url
from police_archive.util import atomic_write_text

if TYPE_CHECKING:
    from police_archive.fetch.html import ParsedLink

FILE_NAME = "queue.json"
LEFT_OUT_NAME = "left-out.json"
ADDRESS_ONLY = "address_only"
MAX_TRIES = 3  # In as many runs.
_RANK = {
    # Call logs and notices are often online for days only. Towns have to keep their minutes.
    Category.CALLS: 0,
    Category.NOTICES: 1,
    Category.RESIDENTS: 2,
    Category.ACCOUNTABILITY: 2,
    Category.NEWS: 3,
    Category.NEWSLETTERS: 3,
    Category.MEETINGS: 4,
}
_LATER = {Classification.MEETING_AGENDA: 1, Classification.MEETING_PACKET: 2}


class QueuedFile(Strict):
    url: str
    classification: Classification
    label: str | None = None
    discovered_on: str | None = None
    day: date | None = None  # Only for the order.
    coverage: DateSpan | None = None
    suggestion: DateSpan | None = None
    basis: str | None = None
    publication_date: date | None = None
    date_evidence: str | None = None
    link_context: list[str] = Field(default_factory=list)
    found_through: list[str] = Field(default_factory=list)
    unopened: bool = False
    pages_are_records: bool = False
    second_look: bool = False
    large: bool = False  # It was too large at first. These come last.
    tries: int = 0

    @property
    def order(self) -> tuple[bool, int, bool, int]:
        kind = self.classification
        # A list of recent call logs loses its oldest first. Of all else, the newest comes first.
        day = self.day.toordinal() if self.day else 0
        return (
            self.large,
            _RANK[kind.category] + _LATER.get(kind, 0),
            self.day is None,
            day if kind.category is Category.CALLS else -day,
        )


class DownloadQueue:
    def __init__(self, folder: Path | None = None, saved: Iterable[str] = ()) -> None:
        self._path = folder / FILE_NAME if folder else None
        self._files: dict[str, QueuedFile] = {}
        self._tried: set[str] = set()  # In this run.
        self.added = 0
        self.damaged = False
        if self._path and self._path.exists():
            try:
                items = json.loads(self._path.read_text(encoding="utf-8"))["files"]
                files = [QueuedFile.model_validate(item) for item in items]
            except (ValueError, KeyError, TypeError, ValidationError):
                self.damaged = True
            else:
                done = {stable_url(url) for url in saved}  # A run may have ended before it said so.
                self._files = {
                    key: item for item in files if (key := stable_url(item.url)) not in done
                }

    def __contains__(self, url: str) -> bool:
        return stable_url(url) in self._files

    def __len__(self) -> int:
        return len(self._files)

    def __iter__(self) -> Iterator[QueuedFile]:
        return iter(self._files.values())

    def add(self, item: QueuedFile) -> None:
        self._files[stable_url(item.url)] = item
        self.added += 1

    def next(self, kinds: Collection[Classification]) -> QueuedFile | None:
        """The most urgent file that was not tried in this run."""
        ready = (
            item for key, item in self._files.items()
            if key not in self._tried and item.classification in kinds
        )
        return min(ready, key=lambda item: item.order, default=None)

    def remove(self, item: QueuedFile) -> None:
        self._files.pop(stable_url(item.url), None)

    def try_later(self, item: QueuedFile) -> bool:
        """Keep a file that failed for the next run. False if it failed too often for that."""
        self._tried.add(stable_url(item.url))
        item.tries += 1
        return item.tries < MAX_TRIES

    def not_now(self, item: QueuedFile) -> None:
        self._tried.add(stable_url(item.url))

    def waiting(self, kinds: Collection[Classification]) -> Counter[str]:
        return Counter(
            item.classification.category.value for item in self._files.values()
            if item.classification in kinds
        )

    def save(self) -> None:
        if self._path is None or not (self._files or self._path.exists()):
            return
        files = [item.model_dump(mode="json", exclude_defaults=True)
                 for item in self._files.values()]
        atomic_write_text(self._path, json.dumps(
            {"schema_version": 1, "files": files}, ensure_ascii=False, separators=(",", ":")
        ) + "\n")


class AddressList:
    """Files whose address is noted instead of a copy, for example to submit it to another archive:
    left-out.json in the department's folder. Some kinds are only kept this way (ADDRESS_ONLY), and
    others are left out by a rule."""

    def __init__(self, folder: Path | None = None) -> None:
        self._path = folder / LEFT_OUT_NAME if folder else None
        self._files: dict[str, dict[str, Any]] = {}
        self.added = 0
        if self._path and self._path.exists():
            try:
                files = json.loads(self._path.read_text(encoding="utf-8"))["files"]
                self._files = {key: item for key, item in files.items() if isinstance(item, dict)}
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        self._saved = dict(self._files)

    def __len__(self) -> int:
        return len(self._files)

    def holds(self, url: str, kinds: Collection[Classification]) -> bool:
        """Whether an earlier run noted this file, and its kind is still kept this way."""
        item = self._files.get(stable_url(url), {})
        return item.get("why") == ADDRESS_ONLY and item.get("classification") in kinds

    def note(
        self, url: str, why: str, kind: Classification | None, link: ParsedLink,
        day: date | None, found_on: str | None,
    ) -> None:
        key = stable_url(url)
        known = self._files.get(key, {})
        name = kind.value if kind else known.get("classification")
        if known.get("why") == why and known.get("classification") == name:
            return
        self._files[key] = {
            "url": url, "why": why, "classification": name, "label": link.text[:300],
            "heading": (link.heading or "")[:300], "row": (link.row or "")[:300],
            "day": day.isoformat() if day else None, "found_on": found_on,
            "first_seen": known.get("first_seen") or date.today().isoformat(),
        }
        self.added += why == ADDRESS_ONLY

    def discard(self, url: str) -> None:
        self._files.pop(stable_url(url), None)

    def by_category(self) -> Counter[str]:
        known = {kind.value: kind.category.value for kind in Classification}
        return Counter(
            known[item["classification"]] for item in self._files.values()
            if item.get("why") == ADDRESS_ONLY and item.get("classification") in known
        )

    def save(self) -> None:
        if self._path is None or self._files == self._saved:
            return
        atomic_write_text(self._path, json.dumps(
            {"schema_version": 1, "files": self._files}, ensure_ascii=False, indent=1) + "\n")
        self._saved = dict(self._files)
