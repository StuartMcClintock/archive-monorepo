"""What the collector remembers of a website between runs: memory.json in the department's folder.

It holds the pages that were opened and the links that were decided against. A later run opens the
pages with records by itself, shows the model only links that nobody decided on yet, and gives old
decisions a second look by the rules below. Saved files are not in here, but in sources.json. If
this file is lost or damaged, nothing is missed: the next run only explores the website again.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, ValidationError

from police_archive.config import SecondLooks
from police_archive.models import Classification, Strict
from police_archive.util import atomic_write_text

if TYPE_CHECKING:
    from police_archive.agent.state import AgentState, LinkRecord

FILE_NAME = "memory.json"
KNOWN, LATER = "decided_in_an_earlier_run", "second_look_at_the_end"
PASSED_OVER, UNSUPPORTED = "passed_over", "unsupported"
NOT_SAVED, NO_PAGE = "could_not_be_saved", "page_not_available"
_GONE = frozenset({"unavailable", "access_denied", "quarantined", "failed"})
# Facts about the link. No later run can see them differently.
_FOR_GOOD = frozenset({"same_record_as_another_link", "of_another_place"})
# Decided by what is collected, so only a change of that opens them again.
_LEFT_OUT = "kind_left_out_for_now"
_BY_RULE = frozenset({"excluded_kind_of_record", "category_not_wanted", _LEFT_OUT})
_SECOND_DECISION = 2
# Raised when pages that could not be opened may work now, so that each is tried once more. Files
# have three runs anyway, and most of the others are refused by the rules of the website.
# 2: redirects to http:// are followed over HTTPS.
_FETCHING = 2
_SAVED = frozenset({"collected", "unchanged", "archived", "queued", "address_only"})
_FAILED = frozenset({"failed", "unavailable", "access_denied"})
# Some websites write the time of the visit into every address of a file.
_CHANGES_EVERY_TIME = frozenset({"tmstv"})


def stable_url(url: str) -> str:
    """The same for each visit. For comparisons only, never for a request."""
    parts = urlsplit(url)
    query = "&".join(
        item for item in parts.query.split("&")
        if item.partition("=")[0].lower() not in _CHANGES_EVERY_TIME
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


class LinkMemory(Strict):
    why: str
    on: date
    times: int = 1  # How often it was decided.
    scope: int = 0  # What was collected then: an index into SiteMemory.scopes.
    fetching: int = 1  # The _FETCHING of then, for a page that was not available.

    @property
    def may_work_now(self) -> bool:
        return self.why == NO_PAGE and self.fetching < _FETCHING


class PageMemory(Strict):
    url: str
    final_url: str
    label: str = ""
    path: list[str] = Field(default_factory=list)  # What led here. It helps to date the files.
    depth: int | None = None
    records: bool = False  # It offered a file that was saved. Opened in every run.
    unfinished: bool = False  # Links are left that nobody decided on. Opened first.
    opened_on: date
    wait_days: int
    scope: int = 0


class SiteMemory(Strict):
    schema_version: int = 1
    scopes: list[list[str]] = Field(default_factory=list)
    pages: dict[str, PageMemory] = Field(default_factory=dict)
    links: dict[str, LinkMemory] = Field(default_factory=dict)


class Memory:
    def __init__(
        self, folder: Path, rules: SecondLooks, kinds: Iterable[Classification], today: date
    ) -> None:
        self._path = folder / FILE_NAME
        self.rules = rules
        self._today = today
        self._kinds = sorted(kind.value for kind in kinds)
        self.damaged = False
        self._before = self._load()  # As it was when the run began. Never changed.
        self._covered = [set(self._kinds) <= set(scope) for scope in self._before.scopes]
        self._pages = {
            url
            for key, page in self._before.pages.items()
            if self._covered[page.scope]
            for url in (key, stable_url(page.final_url))
        }

    def _load(self) -> SiteMemory:
        if not self._path.exists():
            return SiteMemory()
        try:
            found = SiteMemory.model_validate_json(self._path.read_text(encoding="utf-8"))
            if all(
                0 <= item.scope < len(found.scopes)
                for item in (*found.pages.values(), *found.links.values())
            ):
                return found
        except (ValueError, ValidationError):
            pass
        self.damaged = True
        return SiteMemory()

    def status_of(self, url: str) -> str | None:
        """KNOWN, LATER, or None for a link that is new, or new for what is collected now."""
        key = stable_url(url)
        if key in self._pages:
            return KNOWN
        link = self._before.links.get(key)
        if link is None:
            return None
        if link.why in _FOR_GOOD:
            return KNOWN
        if link.may_work_now or not self._covered[link.scope]:
            return None
        if link.why in _BY_RULE or link.times >= _SECOND_DECISION:
            return KNOWN
        due = link.on + timedelta(days=self.rules.link_days)
        return LATER if self._today >= due else KNOWN

    def gaps(self) -> list[tuple[str, str]]:
        """Files that no run could save. They stay gaps, although nobody tries them for now."""
        return sorted((link.why, url) for url, link in self._before.links.items()
                      if link.why in (UNSUPPORTED, NOT_SAVED))

    def opened_recently(self, url: str) -> bool:
        """Whether an earlier run has just read this page to its end, for all that is wanted now."""
        page = self._before.pages.get(stable_url(url))
        return page is not None and not page.unfinished and self._covered[page.scope] and (
            self._today < page.opened_on + timedelta(days=self.rules.record_page_days))

    def pages_to_open(self, skip_recent: bool = False) -> list[PageMemory]:
        """Pages with something left to do, then those with records, the longest unseen first."""
        wanted = [page for page in self._before.pages.values() if page.unfinished or (
            page.records and not (skip_recent and self.opened_recently(page.url)))]
        return sorted(wanted, key=lambda page: (not page.unfinished, page.opened_on))

    def pages_due(self) -> list[PageMemory]:
        """Pages without records whose time for a second look has come."""
        due = [
            page for page in self._before.pages.values()
            if not (page.unfinished or page.records)
            and self._today >= page.opened_on + timedelta(days=page.wait_days)
        ]
        return sorted(due, key=lambda page: page.opened_on)

    # ---- after each turn, and at the end

    def save(self, state: AgentState, finished: bool) -> None:
        """Always worked out from the state before this run, so saving twice changes nothing."""
        before = self._before
        scopes = [*before.scopes]
        if self._kinds not in scopes:
            scopes.append(self._kinds)
        scope = scopes.index(self._kinds)
        pages, links = dict(before.pages), dict(before.links)
        for page in state.pages.values():
            source = state.links[page.link_id]
            key = stable_url(source.url)
            old = before.pages.get(key)
            own = [
                link for item in page.link_ids if (link := state.links[item]).page_id == page.id
            ]
            pages[key] = PageMemory(
                url=source.url,
                final_url=page.url,
                label=source.link.text[:200],
                path=old.path if old and source.page_id is None else [
                    text for text in (source.link.row, source.link.heading) if text
                ] + state.path_to(source),
                depth=page.depth,
                records=bool(old and old.records) or source.registered
                or any(link.status in _SAVED for link in own),
                unfinished=any(self._is_open(state, link, finished) for link in own),
                opened_on=self._today,
                wait_days=self._wait(old, any(link.fresh for link in own)),
                scope=scope,
            )
        for link in state.links.values():
            key = stable_url(link.url)
            if (old_page := before.pages.get(key)) and link.status in _FAILED:
                pages[key] = old_page.model_copy(update={
                    "opened_on": self._today, "wait_days": self._wait(old_page, False)})
            if link.page_id is None and link.why != NOT_SAVED:
                continue  # Not found on a page: a starting page, or a file from the queue.
            if link.status in _SAVED or link.status == "opened":
                links.pop(key, None)
            elif why := self._decision(state, link, finished):
                old_link = before.links.get(key)
                again = old_link is not None and not old_link.may_work_now and (
                    self._covered[old_link.scope])
                links[key] = LinkMemory(
                    why=why, on=self._today, scope=scope,
                    fetching=_FETCHING if why == NO_PAGE else 1,
                    times=old_link.times + 1 if old_link and again else 1,
                )
        memory = SiteMemory(scopes=scopes, pages=pages, links=links)
        atomic_write_text(self._path, json.dumps(
            memory.model_dump(mode="json", exclude_defaults=True) | {"schema_version": 1},
            ensure_ascii=False, separators=(",", ":"),
        ) + "\n")

    def _wait(self, old: PageMemory | None, something_new: bool) -> int:
        if old is None or something_new:
            return self.rules.page_days
        return min(2 * old.wait_days, self.rules.page_max_days)

    @staticmethod
    def _is_open(state: AgentState, link: LinkRecord, finished: bool) -> bool:
        """Whether the next run has something to do with this link."""
        if link.status == "new":
            return not state.shown[link.id] or (not finished and state.may_be_undecided(link))
        return link.status == "failed" and link.why != NOT_SAVED and link.url not in state.queue

    @staticmethod
    def _decision(state: AgentState, link: LinkRecord, finished: bool) -> str | None:
        if link.status == "skipped":
            return link.why
        if link.status == _LEFT_OUT and state.shown[link.id]:
            return _LEFT_OUT  # Only the model could tell. The others are sorted out without it.
        if link.status in _GONE and link.why in (NOT_SAVED, NO_PAGE):
            return link.why
        if link.status == "unsupported":
            return UNSUPPORTED
        # The model saw it and did nothing. If the run was cut short, it may not have been done.
        if link.status == "new" and state.shown[link.id] and (
            finished or not state.may_be_undecided(link)
        ):
            return PASSED_OVER
        return None
