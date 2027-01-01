"""Per-department agent state and the bounded observation built from it.

Every model turn is a fresh request holding one observation. Nothing the model or a website wrote
accumulates in a transcript, so prompt size is bounded and injected text does not persist.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from police_archive.agent.relevance import (
    about_police,
    leads_to_records,
    looks_relevant,
    meeting_part,
    out_of_scope,
    public_body,
)
from police_archive.config import UNLIMITED, Department, Limits, Mode
from police_archive.documents.dates import extract_spans
from police_archive.fetch.html import ParsedLink, ParsedPage, url_filename
from police_archive.models import Category, Classification
from police_archive.network.site_rules import SiteRules
from police_archive.network.url_policy import host_of
from police_archive.storage.memory import KNOWN, LATER, Memory, stable_url
from police_archive.storage.queue import ADDRESS_ONLY, AddressList, DownloadQueue

LINK_WINDOW = 60
EXTERNAL_WINDOW = 15
OTHER_PAGES = 25
ELSEWHERE_WINDOW = 30
ELSEWHERE_PER_PAGE = 8  # So that one page with hundreds of agendas does not hide all others.
ELSEWHERE_TURNS = 4  # Then other promising links have their turn.
SECTION_DEPTH = 2  # Levels below the police page. Names there, such as "Resources", say little.
NEW, ARCHIVED, UNAPPROVED, SKIPPED = "new", "archived", "unapproved_host", "skipped"
LEFT_OUT, HAS_MINUTES = "kind_left_out_for_now", "its_meeting_has_minutes"
QUEUED = "queued"
MINUTES_MAY_FOLLOW = "minutes_may_follow"  # A later run decides.
_MEETING_KINDS = {
    "minutes": Classification.MEETING_MINUTES, "agenda": Classification.MEETING_AGENDA,
    "packet": Classification.MEETING_PACKET,
}
_DATED = re.compile(
    r"(?<!\d)(?:19|20)\d\d(?!\d)|\b(?:january|february|march|april|june|july|august|september|"
    r"october|november|december|quarter|older|previous|next|archives?)\b",
    re.IGNORECASE,
)


@dataclass
class LinkRecord:
    id: str
    link: ParsedLink
    page_id: str | None = None
    status: str = NEW
    registered: bool = False  # During this run, so the model sees that it is done.
    fresh: bool = False  # No earlier run decided on it.
    second_look: bool = False
    outside: bool = False  # A file on a host that may not be opened. Only its address is noted.
    why: str = ""  # It was skipped.
    kind: Classification | None = None  # If only its address is noted.
    path: list[str] = field(default_factory=list)  # From an earlier run, if no page led here now.
    depth: int | None = None  # The same.

    @property
    def url(self) -> str:
        return self.link.url

    @property
    def filename(self) -> str:
        return url_filename(self.link.url)


def _remaining(limit: int, used: int) -> int | str:
    return "unlimited" if limit == UNLIMITED else limit - used


@dataclass
class PageRecord:
    id: str
    link_id: str
    url: str
    page: ParsedPage
    link_ids: list[str] = field(default_factory=list)
    depth: int | None = None  # Below the police page. None: not in the section of the police.
    view: list[str] | None = None  # Links that stay in view until the model asks for more.
    untouched: bool = False  # Whether the model saw this view and acted on nothing in it.


@dataclass
class AgentState:
    department: Department
    limits: Limits
    mode: Mode
    categories: tuple[Category, ...] = tuple(Category)
    # Within the categories. What is not in here is left out for now.
    kinds: frozenset[Classification] = frozenset(Classification)
    address_only: frozenset[Classification] = frozenset()  # Noted, but not downloaded.
    agendas_after_days: int | None = None  # Only without minutes. None: every agenda.
    rules: SiteRules | None = None  # Hosts beyond those that a person named. The scout has none.
    linked_from: dict[str, str] = field(default_factory=dict)  # Hosts that a rule opened, by page.
    memory: Memory | None = None  # Of earlier runs. The scout has none.
    seconds: float | None = None  # For exploring the website.
    clock: Callable[[], float] = time.monotonic
    on_pause: Callable[[float], None] = lambda _: None
    download_seconds: float = 0  # Working through the queue, which has no time limit.
    paused_seconds: float = 0  # Waiting for the plan limit, which is not the fault of a website.
    links: dict[str, LinkRecord] = field(default_factory=dict)
    pages: dict[str, PageRecord] = field(default_factory=dict)
    source_ids: list[str] = field(default_factory=list)
    focus: str | None = None
    shown: Counter[str] = field(default_factory=Counter)
    reviewing: bool = False  # The model wants to finish, and passed over likely links.
    reviewed: set[str] = field(default_factory=set)
    _elsewhere: Counter[str] = field(default_factory=Counter)
    _listed: bool = False  # Whether a page was asked for since the last observation.
    _wanted: dict[str, bool] = field(default_factory=dict)
    _relevant: dict[str, bool] = field(default_factory=dict)
    _scores: dict[str, int] = field(default_factory=dict)
    recent: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=30))
    pages_used: int = 0
    files_used: int = 0
    steps_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_estimated: int = 0  # Stands in for unreported usage, for the budget only.
    turns_without_usage: int = 0
    queue: DownloadQueue = field(default_factory=DownloadQueue)
    addresses: AddressList = field(default_factory=AddressList)
    _by_url: dict[str, str] = field(default_factory=dict)
    _minutes: dict[date, list[frozenset[str]]] = field(default_factory=dict)  # Bodies by day.
    _minutes_urls: set[str] = field(default_factory=set)
    _agendas: list[LinkRecord] = field(default_factory=list)
    _meeting_days: dict[str, list[date]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._started = self.clock()

    def spent(self) -> float:
        return self.clock() - self._started - self.paused_seconds - self.download_seconds

    def pause(self, seconds: float) -> None:
        self.paused_seconds += seconds
        self.on_pause(seconds)

    def out_of_time(self, share: float = 1) -> bool:
        return self.seconds is not None and self.spent() >= share * self.seconds

    @property
    def tokens_used(self) -> int:
        return self.tokens_in + self.tokens_out + self.tokens_estimated

    def add_link(self, link: ParsedLink, page_id: str | None, archived: bool) -> LinkRecord:
        page = self.pages.get(page_id or "")
        opens = self.may_open(link.url, page.url if page else None)
        known = self._by_url.get(link.url)
        if known:
            return self.links[known]
        record = LinkRecord(id=f"L{len(self.links) + 1}", link=link, page_id=page_id)
        self._decide(record, opens, archived)
        self.links[record.id] = record
        self._by_url[link.url] = record.id
        return record

    def may_open(self, url: str, linked_from: str | None) -> bool:
        """Whether the host of a link may be opened. What a rule opens stays open in this run."""
        host = host_of(url)
        if host in self.department.allowed_hosts or host in self.linked_from:
            return True
        if not (self.rules and self.rules.opens(host, linked_from)):
            return False
        if self.rules.service_of(host) and linked_from:
            self.linked_from[host] = linked_from
            for record in self.links.values():  # Seen before, on a page that could not open them.
                if host_of(record.url) == host and (record.status == UNAPPROVED or record.outside):
                    record.outside = False
                    if record.status == UNAPPROVED:
                        self._decide(record, True, False)
        return True

    def _decide(self, record: LinkRecord, opens: bool, archived: bool) -> None:
        """What is known of a link when it is seen first."""
        link = record.link
        record.status = NEW
        if not opens:
            # Nothing is requested to note an address, so for a file its host does not matter.
            # What is at the Internet Archive is archived already, and an address that expires is
            # worth nothing by the time that it would be submitted.
            record.outside = bool(self.address_only) and link.kind == "document" and not (
                link.expires or f".{host_of(link.url)}".endswith(".archive.org"))
        if not opens and not record.outside:
            record.status = UNAPPROVED
        elif archived:
            record.status = ARCHIVED
        elif link.url in self.queue:
            record.status = QUEUED
        elif self.addresses.holds(link.url, self.address_only):
            record.status = ADDRESS_ONLY
        elif self.memory and (decided := self.memory.status_of(link.url)):
            record.status = decided
        else:
            record.fresh = True

    def add_page(
        self, source: LinkRecord, final_url: str, page: ParsedPage, archived: Iterable[str]
    ) -> PageRecord:
        known = set(archived)
        record = PageRecord(f"P{len(self.pages) + 1}", source.id, final_url, page)
        self.pages[record.id] = record
        parent = self.pages.get(source.page_id or "")
        if about_police(page.title, source.link.text):
            record.depth = 0
        elif parent and parent.depth is not None and parent.depth < SECTION_DEPTH:
            record.depth = parent.depth + 1
        elif parent is None:
            record.depth = source.depth
        # A redirect target is the same page; do not offer it again as something new.
        self._by_url.setdefault(final_url, source.id)
        for link in page.links:
            entry = self.add_link(link, record.id, stable_url(link.url) in known)
            if entry.id != source.id and entry.id not in record.link_ids:
                record.link_ids.append(entry.id)
        self._sort_out_meetings(record)
        self.focus = record.id
        return record

    def link_id_of(self, url: str) -> str | None:
        return self._by_url.get(url)

    def path_to(self, link: LinkRecord) -> list[str]:
        """What the opened pages on the way to a link are called, the nearest first."""
        names: list[str] = []
        seen: set[str] = set()
        while link.page_id and link.page_id not in seen:
            seen.add(link.page_id)
            page = self.pages[link.page_id]
            link = self.links[page.link_id]
            names += [link.link.text, link.link.row or "", link.link.heading or "", page.page.title]
        names += link.path
        return list(dict.fromkeys(name for name in names if name))[:20]

    def note_address(
        self, record: LinkRecord, kind: Classification, found_on: str | None = None
    ) -> None:
        """Instead of a download. The file can then be submitted to another archive."""
        page = self.pages.get(record.page_id or "")
        record.status, record.kind = ADDRESS_ONLY, kind
        self.addresses.note(record.url, ADDRESS_ONLY, kind, record.link,
                            next(iter(self.days_of(record)), None),
                            page.url if page else found_on)

    # ---- meetings

    def days_of(self, record: LinkRecord) -> list[date]:
        """The day of a meeting. A row can also name the day when the file was posted, after it."""
        if record.id not in self._meeting_days:
            link, days = record.link, []
            for words in (link.text, record.filename, link.row):
                spans = extract_spans(words or "")
                if days := [span.start for span in spans if span.start == span.end]:
                    days = days[:1] if words is link.row else days
                    break
            self._meeting_days[record.id] = days
        return self._meeting_days[record.id]

    @staticmethod
    def _pair(url: str, part: str) -> str:
        """Some websites give the files of one meeting the same address, except for one folder."""
        path = url.lower().partition("?")[0]
        return path.replace(f"/{part}/", "/*/") if f"/{part}/" in path else ""

    def _body(self, record: LinkRecord) -> frozenset[str]:
        page = self.pages.get(record.page_id or "")
        return public_body(record.link.text, record.link.heading, page and page.page.title)

    def _sort_out_meetings(self, page: PageRecord) -> None:
        """Take packets and agendas with minutes out of view, so that they cost no decision."""
        files = [
            (record, meeting_part(record.link.text, record.url))
            for link_id in page.link_ids
            if (record := self.links[link_id]).page_id == page.id
        ]
        # Not every file has an ending in its address, but a page has no day of a meeting.
        files = [
            (record, part) for record, part in files
            if part and (record.link.kind == "document" or self.days_of(record))
        ]
        any_date = not (self.department.collect_from or self.department.collect_to)
        for record, part in files:
            kind = _MEETING_KINDS[part]
            if record.status == NEW and kind in self.address_only and any_date and (
                self.days_of(record)
            ):
                self.note_address(record, kind)  # Its day and its words leave nothing to decide.
            if part == "minutes":
                self._minutes_urls.add(self._pair(record.url, "minutes"))
                for day in self.days_of(record):
                    self._minutes.setdefault(day, []).append(self._body(record))
            elif part == "agenda":
                self._agendas.append(record)
            elif record.status == NEW and Classification.MEETING_PACKET not in self.kinds:
                record.status, record.kind = LEFT_OUT, kind
        if self.agendas_after_days is None or Classification.MEETING_AGENDA in self.address_only:
            return
        for record in self._agendas:  # Of all pages: this one may hold the minutes for them.
            if record.status != NEW:
                continue
            if self.minutes_exist(record):
                record.status, record.kind = HAS_MINUTES, Classification.MEETING_AGENDA
            elif self.minutes_may_follow(record):
                record.status = MINUTES_MAY_FOLLOW

    def minutes_exist(self, record: LinkRecord) -> bool:
        """Whether minutes of the same day and body were seen in this run, saved or not."""
        if (pair := self._pair(record.url, "agenda")) and pair in self._minutes_urls:
            return True
        body = self._body(record)
        return any(body == other for day in self.days_of(record)
                   for other in self._minutes.get(day, ()))

    def minutes_may_follow(self, record: LinkRecord) -> bool:
        days = self.days_of(record)
        return bool(days) and self.agendas_after_days is not None and (
            max(days) > date.today() - timedelta(days=self.agendas_after_days)
        )

    # ---- what was shown

    # The model has no memory, so the application remembers for it. Links of a page stay in view
    # until the model has dealt with them or asks for more, and the best links of all other pages
    # are always in view. A link that was passed over comes back before the end.

    def list_page(self, page: PageRecord, something_left: bool) -> tuple[bool, str]:
        """Choose the page that the next observation shows."""
        if self._listed:
            return False, "one_page_per_turn"
        if not something_left:
            return False, "all_links_were_shown"
        self.focus, self._listed = page.id, True
        return True, "shown_as_current_page"

    def go_on(self, page: PageRecord) -> tuple[bool, str]:
        """The next links of a page. Back on a page that the model is still busy with, the rest of
        what it saw there comes first."""
        view, elsewhere = page.view, page.id != self.focus
        if not elsewhere or page.untouched:
            page.view = None
            if not self.left_to_show(page)[0]:
                page.view = view  # Nothing follows. Back on this page, that is still of use.
                if not elsewhere:
                    return self.list_page(page, False)
        return self.list_page(page, bool(self.left_to_show(page)[0]))

    def mark_shown(self, link_ids: Iterable[str]) -> None:
        self.shown.update(link_ids)
        self._listed = False

    @property
    def looked(self) -> int:
        """Grows only while the model sees links for the first time, so it always ends."""
        return len(self.shown) + len(self.reviewed)

    def _may_be_wanted(self, record: LinkRecord) -> bool:
        if record.id not in self._wanted:
            text = f"{record.link.text} {record.link.row or ''}"
            self._wanted[record.id] = out_of_scope(
                record.link.text, record.filename, record.link.heading
            ) is None and (self._promising(record) or bool(_DATED.search(text)))
        return self._wanted[record.id]

    def _in_view(self, page: PageRecord) -> list[LinkRecord]:
        return [self.links[item] for item in page.view or [] if self.links[item].status == NEW]

    def left_to_show(self, page: PageRecord) -> tuple[list[LinkRecord], int]:
        """What is in view on a page and not dealt with, then the links that were never shown, and
        how many of all these may be wanted. A menu repeats on every page of a site, but counts
        only for the first one."""
        in_view = self._in_view(page)
        records = [
            record
            for link_id in page.link_ids
            if (record := self.links[link_id]).status == NEW
            and not self.shown[link_id]
            and (record.page_id == page.id or self._may_be_wanted(record))
        ]
        records.sort(key=lambda r: (not self._may_be_wanted(r), r.page_id != page.id))
        left = [*in_view, *records]
        return left, sum(self._may_be_wanted(record) for record in left)

    def _score(self, record: LinkRecord) -> int:
        """How promising a link is that is not on the current page. The words of the wanted
        categories count most. Below the police page, every page has a chance."""
        if record.id not in self._scores:
            link, page = record.link, self.pages.get(record.page_id or "")
            in_section = page is not None and page.depth is not None and page.depth < SECTION_DEPTH
            self._scores[record.id] = 0 if out_of_scope(
                link.text, record.filename, link.heading
            ) else (
                3 * self.is_likely(record)
                + leads_to_records(link.text, record.filename)
                + (in_section and link.kind == "page_or_unknown")
            )
        return self._scores[record.id]

    def _best_elsewhere(self, focus: PageRecord | None) -> list[LinkRecord]:
        here = set(focus.link_ids) if focus else set()
        scored = [
            (score, record)
            for record in self.links.values()
            if record.status == NEW
            and record.page_id
            and record.id not in here
            and (score := self._score(record))
        ]
        scored.sort(key=lambda item: (self._elsewhere[item[1].id] // ELSEWHERE_TURNS, -item[0]))
        best: list[LinkRecord] = []
        of_page: Counter[str | None] = Counter()
        for _, record in scored:
            of_page[record.page_id] += 1
            if of_page[record.page_id] <= ELSEWHERE_PER_PAGE:
                best.append(record)
        return best[:ELSEWHERE_WINDOW]

    # ---- before the end

    def passed_over(self) -> list[LinkRecord]:
        """Likely records, and pages that promise some, for a last decision by the model."""
        return [
            record
            for record in self.links.values()
            if record.status == NEW
            and record.page_id
            and record.id not in self.reviewed
            and self.is_likely(record)
        ]

    def review(self) -> bool:
        """Whether there is something that the model has to decide on before it may finish."""
        self.reviewing = bool(self.passed_over())
        return self.reviewing

    def likely_missed(self) -> list[LinkRecord]:
        """Links that look like wanted records but were never opened, collected or ruled out."""
        return [
            record
            for record in self.links.values()
            if record.status == NEW
            and record.link.kind != "page_or_unknown"
            and self.is_likely(record)
        ]

    def may_be_undecided(self, record: LinkRecord) -> bool:
        """For a run that was cut short: whether the model may still have come to this link."""
        in_view = any(record.id in (page.view or ()) for page in self.pages.values())
        return self.is_likely(record) or (in_view and self._may_be_wanted(record))

    def is_likely(self, record: LinkRecord) -> bool:
        """Whether its words are those of the wanted categories."""
        if record.id not in self._relevant:
            link = record.link
            self._relevant[record.id] = looks_relevant(
                link.text, record.filename, link.heading, self.categories)
        return self._relevant[record.id]

    def observation(
        self, outcome_counts: Counter[str], max_chars: int, files: Counter[str] | None = None
    ) -> str:
        """Serialize the state, showing fewer links if needed to stay within the limit."""
        left = {page.id: self.left_to_show(page) for page in self.pages.values()}
        if self.focus and not left[self.focus][0]:
            # Nothing left here. Go on where most may be wanted, on the page that was opened last.
            best = max(left, key=lambda name: (left[name][1], bool(left[name][0]), int(name[1:])))
            if left[best][0]:
                self.focus = best
        focus = self.pages.get(self.focus) if self.focus else None
        undecided = self.passed_over() if self.reviewing else []
        elsewhere = [] if undecided else self._best_elsewhere(focus)
        window = LINK_WINDOW
        while True:
            text = self._render(
                outcome_counts, files or Counter(), left, window, elsewhere, undecided)
            if len(text) <= max_chars or window <= 1:
                break
            window //= 2
        if focus:
            view = [record.id for record in left[focus.id][0][:window]]
            self.mark_shown(view)
            focus.view, focus.untouched = view, True
        self._elsewhere.update(record.id for record in elsewhere[:window])
        self.reviewed.update(record.id for record in undecided[:window])
        return text

    def touched(self, link: LinkRecord) -> None:
        """The model acted on a link, so it is still busy with the pages that show it."""
        for page in self.pages.values():
            if link.id in (page.view or ()):
                page.untouched = False

    def _render(
        self,
        outcome_counts: Counter[str],
        files: Counter[str],
        left: dict[str, tuple[list[LinkRecord], int]],
        window: int,
        elsewhere: list[LinkRecord],
        undecided: list[LinkRecord],
    ) -> str:
        department = self.department
        focus = self.pages.get(self.focus) if self.focus else None
        others = [
            {
                "id": page.id,
                "title": page.page.title[:80],
                "links_left": len(left[page.id][0]),
                "may_be_wanted": left[page.id][1],
            }
            for page in self.pages.values()
            if page is not focus and left[page.id][0]
        ]
        others.sort(key=lambda item: item["may_be_wanted"], reverse=True)
        value = {
            "department": {
                "name": department.name,
                "city": department.city,
                "state": department.state,
            },
            "mode": self.mode.value,
            "wanted_categories": [category.value for category in self.categories],
            "kinds_left_out_for_now": sorted(
                kind.value for kind in Classification
                if kind.category in self.categories and kind not in self.kinds
            ),
            "agendas": "all" if (
                self.agendas_after_days is None
                or Classification.MEETING_AGENDA in self.address_only
            ) else "only_without_minutes",
            "files_by_category": {
                category.value: files[category.value] for category in self.categories
            },
            "files_waiting_for_download": dict(sorted(self.queue.waiting(self.kinds).items())),
            "wanted_dates": {
                "from": department.collect_from.isoformat() if department.collect_from else None,
                "to": department.collect_to.isoformat() if department.collect_to else None,
            },
            "remaining": {
                "turns": _remaining(self.limits.max_agent_steps, self.steps_used),
                "pages": _remaining(self.limits.max_pages, self.pages_used),
                "files": _remaining(self.limits.max_files, self.files_used),
            },
            "outcomes_so_far": dict(sorted(outcome_counts.items())),
            "starting_points": [_describe(self.links[item]) for item in self.source_ids[:40]],
            "current_page": self._page_view(focus, left[focus.id][0], window) if focus else None,
            "promising_links_on_other_pages": [
                self._describe_elsewhere(record) for record in elsewhere[:window]
            ],
            "other_pages_with_links_left": others[:OTHER_PAGES],
            "results_of_last_turn": list(self.recent),
        }
        if undecided:
            value["decide_before_you_finish"] = {
                "links_passed_over": [
                    self._describe_elsewhere(record) for record in undecided[:window]
                ],
                "links_after_these": len(undecided[window:]),
            }
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def _describe_elsewhere(self, record: LinkRecord) -> dict[str, Any]:
        page = self.pages.get(record.page_id or "")
        return _describe(record) | ({"on_page": page.page.title[:60]} if page else {})

    def _promising(self, record: LinkRecord) -> bool:
        return record.link.kind == "document" or self.is_likely(record)

    def _page_view(
        self, page: PageRecord, left: list[LinkRecord], window: int
    ) -> dict[str, Any]:
        records = [self.links[link_id] for link_id in page.link_ids]
        internal = [record for record in records if record.status != UNAPPROVED]
        external = [record for record in records if record.status == UNAPPROVED]
        external.sort(key=lambda record: not self.is_likely(record))
        return {
            "id": page.id,
            "own_link": page.link_id,
            "registered_as_source": self.links[page.link_id].registered,
            "title": page.page.title,
            "excerpt": page.page.excerpt,
            "login_form_present": page.page.login_form,
            "seems_to_require_javascript": page.page.requires_javascript,
            "links": [_describe(record) for record in left[:window]],
            "links_left_after_these": len(left[window:]),
            "unapproved_external_links": [
                _describe(record) | {"host": host_of(record.url)}
                for record in external[:EXTERNAL_WINDOW]
            ],
            "link_totals": {
                "all": len(internal),
                "unhandled": sum(record.status == NEW for record in internal),
                "already_archived": sum(
                    record.status in (ARCHIVED, ADDRESS_ONLY) for record in internal
                ),
                "decided_in_earlier_runs": sum(
                    record.status in (KNOWN, LATER) for record in internal
                ),
            },
        }


def _describe(record: LinkRecord) -> dict[str, Any]:
    fields = {
        "id": record.id,
        "text": record.link.text,
        "heading": record.link.heading,
        "row": record.link.row if record.link.row != record.link.text else None,
        "file": record.filename[:100] if record.link.kind != "page_or_unknown" else None,
        "kind": record.link.kind,
        "status": record.status,
        "outside_host": host_of(record.url) if record.outside else None,
    }
    return {name: value for name, value in fields.items() if value}
