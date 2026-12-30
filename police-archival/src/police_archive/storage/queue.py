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
from typing import TYPE_CHECKING

from pydantic import Field, ValidationError

from police_archive.models import Category, Classification, DateSpan, Strict
from police_archive.storage.memory import stable_url
from police_archive.util import atomic_write_text

if TYPE_CHECKING:
    from police_archive.agent.state import LinkRecord

FILE_NAME = "queue.json"
LEFT_OUT_NAME = "left-out.json"
_LEFT_OUT = frozenset({"kind_left_out_for_now", "its_meeting_has_minutes"})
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


def note_left_out(
    folder: Path, left_out: Iterable[tuple[LinkRecord, str | None]], today: date
) -> int:
    """Keep the addresses of files that are not collected for now, for example to submit them to
    another archive. A file that was collected after all is taken off the list."""
    path = folder / LEFT_OUT_NAME
    try:
        known = json.loads(path.read_text(encoding="utf-8"))["files"] if path.exists() else {}
    except (ValueError, KeyError, TypeError):
        known = {}
    files = dict(known)
    for link, found_on in left_out:
        key = stable_url(link.url)
        if link.status not in _LEFT_OUT:
            files.pop(key, None)
        elif files.get(key, {}).get("why") != link.status:
            files[key] = {
                "url": link.url, "why": link.status, "label": link.link.text[:300],
                "heading": (link.link.heading or "")[:300], "row": (link.link.row or "")[:300],
                "found_on": found_on, "first_seen": today.isoformat(),
            }
    if files != known:
        atomic_write_text(path, json.dumps(
            {"schema_version": 1, "files": files}, ensure_ascii=False, indent=1) + "\n")
    return len(files)
