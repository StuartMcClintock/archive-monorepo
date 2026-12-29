"""Per-department agent state and the bounded observation built from it.

Every model turn is a fresh request holding one observation. Nothing the model or a website wrote
accumulates in a transcript, so prompt size is bounded and injected text does not persist.
"""

from __future__ import annotations

import json
import re
from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from police_archive.agent.relevance import looks_relevant, out_of_scope
from police_archive.config import UNLIMITED, Department, Limits, Mode
from police_archive.fetch.html import ParsedLink, ParsedPage, url_filename
from police_archive.models import Category
from police_archive.network.url_policy import host_of

if TYPE_CHECKING:
    from police_archive.orchestration.acquire import AcquireRequest

LINK_WINDOW = 60
EXTERNAL_WINDOW = 15
OTHER_PAGES = 25
NEW, ARCHIVED, UNAPPROVED = "new", "archived", "unapproved_host"
# The model has no memory, so the application remembers what it was shown, and goes on from there.
# A link that may be wanted gets a second look: the model often acts on a part of a list first.
LOOKS = 2
FOLDER_LOOKS = 8  # More, for the other folders in a list while the model opens them bit by bit.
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


@dataclass
class AgentState:
    department: Department
    limits: Limits
    mode: Mode
    categories: tuple[Category, ...] = tuple(Category)
    links: dict[str, LinkRecord] = field(default_factory=dict)
    pages: dict[str, PageRecord] = field(default_factory=dict)
    source_ids: list[str] = field(default_factory=list)
    focus: str | None = None
    shown: Counter[str] = field(default_factory=Counter)  # How often, since the last "again".
    _looks: Counter[str] = field(default_factory=Counter)  # The same, but never reset.
    _listed: bool = False  # Whether a page was asked for since the last observation.
    _wanted: dict[str, bool] = field(default_factory=dict)
    recent: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=30))
    pages_used: int = 0
    files_used: int = 0
    steps_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_estimated: int = 0  # Stands in for unreported usage, for the budget only.
    turns_without_usage: int = 0
    large: list[AcquireRequest] = field(default_factory=list)  # For the end, if storage is left.
    _by_url: dict[str, str] = field(default_factory=dict)

    @property
    def tokens_used(self) -> int:
        return self.tokens_in + self.tokens_out + self.tokens_estimated

    def add_link(self, link: ParsedLink, page_id: str | None, archived: bool) -> LinkRecord:
        known = self._by_url.get(link.url)
        if known:
            return self.links[known]
        record = LinkRecord(id=f"L{len(self.links) + 1}", link=link, page_id=page_id)
        if host_of(link.url) not in self.department.allowed_hosts:
            record.status = UNAPPROVED
        elif archived:
            record.status = ARCHIVED
        self.links[record.id] = record
        self._by_url[link.url] = record.id
        return record

    def add_page(
        self, source: LinkRecord, final_url: str, page: ParsedPage, archived: Iterable[str]
    ) -> PageRecord:
        known = set(archived)
        record = PageRecord(f"P{len(self.pages) + 1}", source.id, final_url, page)
        self.pages[record.id] = record
        # A redirect target is the same page; do not offer it again as something new.
        self._by_url.setdefault(final_url, source.id)
        for link in page.links:
            entry = self.add_link(link, record.id, link.url in known)
            if entry.id != source.id and entry.id not in record.link_ids:
                record.link_ids.append(entry.id)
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
        return list(dict.fromkeys(name for name in names if name))[:20]

    # ---- what was shown

    def list_page(self, page: PageRecord, again: bool, something_left: bool) -> tuple[bool, str]:
        """Choose the page that the next observation shows."""
        if self._listed:
            return False, "one_page_per_turn"
        if again:
            for link_id in page.link_ids:
                del self.shown[link_id]
        elif not something_left:
            return False, "all_links_were_shown"
        self.focus, self._listed = page.id, True
        return True, "shown_as_current_page"

    def mark_shown(self, link_ids: Iterable[str]) -> None:
        ids = list(link_ids)
        self.shown.update(ids)
        self._looks.update(ids)
        self._listed = False

    @property
    def looked(self) -> int:
        """Grows while the model sees links for the first or second time, so it always ends."""
        return sum(min(count, LOOKS) for count in self._looks.values())

    def _may_be_wanted(self, record: LinkRecord) -> bool:
        if record.id not in self._wanted:
            text = f"{record.link.text} {record.link.row or ''}"
            self._wanted[record.id] = out_of_scope(
                record.link.text, record.filename, record.link.heading
            ) is None and (self._promising(record) or bool(_DATED.search(text)))
        return self._wanted[record.id]

    def left_to_show(self, page: PageRecord) -> tuple[list[LinkRecord], int]:
        """The unhandled links of a page that are still to be shown, in order, and how many of them
        may be wanted. Menus repeat on every page of a site, so what is new on this page comes
        first."""
        records = [self.links[link_id] for link_id in page.link_ids]
        # Next to something that was opened or saved, as with a list of years.
        own = [r for r in records if r.link.heading and r.page_id == page.id]
        lists = {r.link.heading for r in own if r.status not in (NEW, UNAPPROVED, "out_of_scope")}
        opened = Counter(r.link.heading for r in own if r.status == "opened")
        wanted, others = [], []
        for record in records:
            if record.status != NEW:
                continue
            if self._may_be_wanted(record) or (
                record.page_id == page.id and record.link.heading in lists
            ):
                folder = record.page_id == page.id and record.link.kind == "page_or_unknown"
                extra = min(opened[record.link.heading], FOLDER_LOOKS) if folder else 0
                if self.shown[record.id] < LOOKS + extra:
                    wanted.append(record)
            elif not self.shown[record.id]:
                others.append(record)

        def order(record: LinkRecord) -> tuple[int, bool]:
            return self.shown[record.id], record.page_id != page.id

        return [*sorted(wanted, key=order), *sorted(others, key=order)], len(wanted)

    def likely_missed(self) -> list[LinkRecord]:
        """Links that look like wanted records but were never opened, collected or ruled out."""
        return [
            record
            for record in self.links.values()
            if record.status == NEW
            and record.link.kind != "page_or_unknown"
            and self._looks_relevant(record)
        ]

    def _looks_relevant(self, record: LinkRecord) -> bool:
        link = record.link
        return looks_relevant(link.text, record.filename, link.heading, self.categories)

    def observation(
        self, outcome_counts: Counter[str], max_chars: int, files: Counter[str] | None = None
    ) -> str:
        """Serialize the state, showing fewer links if needed to stay within the limit."""
        left = {page.id: self.left_to_show(page) for page in self.pages.values()}
        if self.focus and not left[self.focus][0]:
            # Nothing new here. Go on where most may be wanted, on the page that was opened last.
            best = max(left, key=lambda name: (left[name][1], bool(left[name][0]), int(name[1:])))
            if left[best][0]:
                self.focus = best
        window = LINK_WINDOW
        while True:
            text = self._render(outcome_counts, files or Counter(), left, window)
            if len(text) <= max_chars or window <= 1:
                break
            window //= 2
        if self.focus:
            self.mark_shown(record.id for record in left[self.focus][0][:window])
        return text

    def _render(
        self,
        outcome_counts: Counter[str],
        files: Counter[str],
        left: dict[str, tuple[list[LinkRecord], int]],
        window: int,
    ) -> str:
        department = self.department
        focus = self.pages.get(self.focus) if self.focus else None
        others = [
            {
                "id": page.id,
                "title": page.page.title[:80],
                "unhandled_links": len(left[page.id][0]),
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
            "files_by_category": {
                category.value: files[category.value] for category in self.categories
            },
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
            "other_pages_with_unhandled_links": others[:OTHER_PAGES],
            "results_of_last_turn": list(self.recent),
        }
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def _promising(self, record: LinkRecord) -> bool:
        return record.link.kind == "document" or self._looks_relevant(record)

    def _page_view(
        self, page: PageRecord, left: list[LinkRecord], window: int
    ) -> dict[str, Any]:
        records = [self.links[link_id] for link_id in page.link_ids]
        internal = [record for record in records if record.status != UNAPPROVED]
        external = [record for record in records if record.status == UNAPPROVED]
        external.sort(key=lambda record: not self._looks_relevant(record))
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
                "already_archived": sum(record.status == ARCHIVED for record in internal),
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
    }
    return {name: value for name, value in fields.items() if value}
