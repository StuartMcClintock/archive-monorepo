"""One survey of one department: what was seen, what the model sees, and what each call may do.

Every check here holds whatever the model intended. The gateway enforces the approved hosts again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Hashable, Iterable
from datetime import date
from typing import Any, Literal, get_args

from pydantic import BaseModel

from police_archive.agent.state import NEW, UNAPPROVED, AgentState, LinkRecord, PageRecord
from police_archive.agent.tools import InvalidToolCall, ListLinks, parse_call
from police_archive.config import Department, Limits, Mode
from police_archive.documents.dates import extract_spans
from police_archive.fetch.client import Fetcher, FetchError
from police_archive.fetch.html import ParsedLink, parse_page
from police_archive.fetch.page import read_page
from police_archive.fetch.retry import Sleep
from police_archive.llm.base import MAX_OBSERVATION_CHARS
from police_archive.network.url_policy import host_of
from police_archive.scout import tools
from police_archive.scout.models import (
    Basis,
    Example,
    FileReading,
    FoundDocuments,
    OutsideHost,
    PageProblem,
)
from police_archive.scout.reader import WEBPAGE, FileReader
from police_archive.util import clean_metadata

LINK_WINDOW, OUTSIDE_WINDOW, ELSEWHERE_WINDOW = 60, 15, 20
MAX_SEEDS, MAX_EXAMPLES, MAX_FINDINGS, MAX_OUTSIDE, MAX_OTHER = 4, 8, 60, 20, 5
TEXT_CHARS = 1_500
SHOWN_EXCERPTS = 3
ROLES = ("typical", "oldest", "newest")
BASES: tuple[str, ...] = get_args(Basis)
OUT_OF_SCOPE = "records_about_named_people_are_out_of_scope"

_POLICE = re.compile(r"\b(police|sheriff\w*|public safety|law enforcement|\w*pd)\b", re.I)
_RECORDS = re.compile(
    r"\b(records?|transparen\w+|open data|data|reports?|statistics|stats|logs?|calls?|dispatch|"
    r"polic(?:y|ies)|general orders?|procedures?|manual|use of force|force|stops?|racial profiling|"
    r"complaints?|internal affairs|oversight|accountability|surveillance|drones?|alpr|"
    r"military equipment|ab ?481|crime|archives?|documents?|foia|public information|"
    r"histor(?:y|ical)|newsletters?|bulletins?|directives?|memos?|memorand\w+|minutes|agendas?|"
    r"commission|audits?|inspections?|agreements?|contracts?|mous?|budgets?|plans?|studies|study|"
    r"surveys?|maps?|dashboards?|publications?|library)\b",
    re.I,
)
# Records about named people stay out of the map, unless the label also names something wanted.
_PEOPLE = re.compile(
    r"\b(arrest(?:s|ees?)?|bookings?|jail|inmates?|rosters?|mug ?shots?|warrants?|most wanted|"
    r"sex offenders?)\b",
    re.I,
)
_NOT_PEOPLE = re.compile(
    r"\b(calls?|dispatch|incidents?|use of force|force|stops?|polic(?:y|ies)|annual|statistics|"
    r"stats|complaints?|demographics?|surveillance|equipment|inspections?|audits?|histor(?:y|ical)|"
    r"agreements?|contracts?|budgets?)\b",
    re.I,
)
_RETENTION = re.compile(
    r"\b(?:last|past|previous|most recent)\s+(?:\w+\s+)?\(?\d{0,3}\)?\s*(?:hours?|days?|weeks?)\b",
    re.I,
)


def about_people(*texts: str | None) -> bool:
    words = re.sub(r"[_%+./-]+", " ", " ".join(text for text in texts if text))
    return bool(_PEOPLE.search(words)) and not _NOT_PEOPLE.search(words)


def _labels(record: LinkRecord) -> tuple[str | None, ...]:
    return record.link.text, record.link.heading, record.filename


def _score(record: LinkRecord) -> int:
    words = re.sub(r"[_%+./-]+", " ", f"{record.link.text} {record.filename}")
    return 2 * bool(_POLICE.search(words)) + bool(_RECORDS.search(words))


class ScoutSession:
    def __init__(
        self,
        department: Department,
        limits: Limits,
        max_pages: int,
        max_files: int,
        fetcher: Fetcher,
        reader: FileReader,
        sleep: Sleep,
    ) -> None:
        self.finished = False
        self.state = AgentState(department, limits, Mode.BACKFILL)
        self.police_page: PageRecord | None = None
        self.findings: dict[tuple[str, str], FoundDocuments] = {}
        self.outside: dict[tuple[str, str], OutsideHost] = {}
        self.problems: list[PageProblem] = []
        self.summary: str | None = None
        self.pages_used = 0
        self.files_used = 0
        self.files: dict[str, FileReading] = {}  # By link id.
        self._excerpts: dict[str, str] = {}  # Read, but not recorded yet.
        self._dated: dict[tuple[str, str], dict[str, LinkRecord]] = {}
        self._max_files = max_files
        self._reader = reader
        # What the current page shows stays in view until the model asks for more, because it
        # records a series only after it has read a file of it.
        self._view: tuple[str, list[str]] | None = None
        self._max_pages = max_pages
        self._fetcher = fetcher
        self._sleep = sleep

    async def open_seeds(self) -> bool:
        """Open the approved starting pages. False if none of them can be read."""
        for url in self.state.department.seed_urls[:MAX_SEEDS]:
            link = self.state.add_link(ParsedLink(url=url, text="Starting page"), None, False)
            if link.status == NEW:
                await self._open(link)
        if self.state.pages:
            self.state.focus = next(iter(self.state.pages))
        return bool(self.state.pages)

    def progress(self) -> Hashable:
        return (
            len(self.state.pages), self.state.looked, len(self.findings), len(self.outside),
            len(self.problems), len(self.files), self.police_page and self.police_page.id,
            sum(len(found.examples) + len(found.other_descriptions) + len(found.notes or "")
                + bool(found.description) for found in self.findings.values()),
        )

    # ---- what the model may do

    async def execute(self, name: str, arguments: Any) -> dict[str, Any]:
        try:
            call = parse_call(name, arguments, tools.TOOLS)
        except InvalidToolCall as exc:
            return {"tool": name[:64], "ok": False, "result": str(exc)}
        ok, result = await self._dispatch(call)
        target = getattr(call, "link_id", None) or getattr(call, "page_id", None)
        return {"tool": name, "target": target, "ok": ok, "result": result}

    async def _dispatch(self, call: BaseModel) -> tuple[bool, str]:
        state = self.state
        if isinstance(call, tools.Finish):
            self.finished, self.summary = True, clean_metadata(call.summary, 500)
            return True, "finished"
        if isinstance(call, tools.OpenPage | tools.ReadFile | tools.NoteOutsideHost):
            link = state.links.get(call.link_id)
            if link is None:
                return False, "unknown_link_id"
            if isinstance(call, tools.NoteOutsideHost):
                return self._note_outside(link, call.kind, call.series_name)
            if isinstance(call, tools.ReadFile):
                return await self._read_file(link)
            return await self._open(link)
        page = state.pages.get(getattr(call, "page_id", ""))
        if page is None:
            return False, "unknown_page_id"
        if isinstance(call, ListLinks):
            ok, result = state.list_page(page, call.again, bool(self._not_shown(page)))
            if ok:
                self._view = None
            return ok, result
        if isinstance(call, tools.SetPolicePage):
            self.police_page = page
            return True, "set"
        if isinstance(call, tools.RecordDocuments):
            return self._record(page, call)
        return False, "unknown_tool"

    async def _open(self, link: LinkRecord) -> tuple[bool, str]:
        state = self.state
        if link.status == UNAPPROVED:
            return False, "host_not_approved"
        if link.status != NEW:
            return False, "already_opened"
        if link.link.kind != "page_or_unknown":
            return False, "not_a_page_use_read_file"
        if self.pages_used >= self._max_pages:
            return False, "page_budget_exhausted"
        self.pages_used += 1
        try:
            fetched, data = await read_page(
                self._fetcher, state.department.id, link.url, state.limits, self._sleep
            )
        except FetchError as exc:
            if exc.code == "not_a_page":  # Many websites link to files without an extension.
                link.status = "is_a_file"
                return False, "not_a_page_use_read_file"
            link.status = "failed"
            self.problems.append(PageProblem(url=link.url, code=exc.code))
            if exc.code == "redirect_not_approved" and exc.url:
                self._add_outside(exc.url, link.url, link.link.text, None, None)
            return False, exc.code
        link.status = "opened"
        parsed = parse_page(data, fetched.final_url, fetched.content_type)
        page = state.add_page(link, fetched.final_url, parsed, ())
        if parsed.requires_javascript:
            self.problems.append(PageProblem(url=page.url, code="seems_empty_without_scripts"))
        return True, f"page:{page.id}"

    async def _read_file(self, link: LinkRecord) -> tuple[bool, str]:
        if link.status == UNAPPROVED:
            return False, "host_not_approved"
        if link.id in self.files:
            return False, "already_read"
        page = self.state.pages.get(link.page_id or "")
        # Separately, so that a harmless title cannot excuse the link, or the other way around.
        if about_people(*_labels(link)) or about_people(page.page.title if page else None):
            return False, OUT_OF_SCOPE
        if link.link.kind == "unsupported_file":
            self.files[link.id] = FileReading(
                read=False, problem="unsupported_type", format=link.link.extension)
            return False, "not_readable:unsupported_type"
        if self.files_used >= self._max_files:
            return False, "file_budget_exhausted"
        self.files_used += 1
        try:
            reading, text = await self._reader.read(link.url)
        except FetchError as exc:
            self.files[link.id], link.status = FileReading(read=False, problem=exc.code), "failed"
            if exc.code == "redirect_not_approved" and exc.url:
                self._add_outside(exc.url, link.url, link.link.text, None, None)
            return False, f"not_readable:{exc.code}"
        # Only where open_page would accept the link. A dead link to a file often shows a webpage.
        if reading.problem == WEBPAGE and link.status == NEW and (
            link.link.kind == "page_or_unknown"
        ):
            return False, "is_a_webpage_use_open_page"
        self.files[link.id], link.status = reading, "read" if reading.read else "not_readable"
        if not reading.read:
            return False, f"not_readable:{reading.problem}"
        # Some logs only say inside what they are.
        if about_people(text[:200]):
            reading.read, reading.problem = False, OUT_OF_SCOPE
            return False, OUT_OF_SCOPE
        self._excerpts[link.id] = text
        return True, "read_by_text_recognition" if reading.by_ocr else "read"

    def _record(self, page: PageRecord, call: tools.RecordDocuments) -> tuple[bool, str]:
        chosen: dict[str, LinkRecord] = {}
        remarks = []
        for role in ROLES:
            link_id = getattr(call, f"{role}_link" if role != "typical" else "example_link")
            if link := self.state.links.get(link_id or ""):
                chosen[role] = link
            elif link_id:
                remarks.append(f"{role} link ignored, unknown id")
        # Separately, so that a harmless name cannot excuse a label, or the other way around.
        if (
            about_people(call.series_name)
            or any(about_people(*_labels(link)) for link in chosen.values())
            or (not chosen and about_people(page.page.title))
        ):
            return False, OUT_OF_SCOPE
        name = clean_metadata(call.series_name, 200)
        if name is None:
            return False, "name_is_empty"
        # A page can hold several series. Call logs are one, whatever they are called.
        key = (page.url, "" if call.kind == "calls_for_service" else name.casefold())
        found = self.findings.get(key)
        if found is None:
            if len(self.findings) >= MAX_FINDINGS:
                return False, "too_many_findings"
            found = self.findings[key] = FoundDocuments(
                kind=call.kind, name=name, page_url=page.url, page_title=page.page.title)
        self._describe_finding(found, name, call, self._basis(call, chosen.values()))
        if call.access != "unknown":
            found.access = call.access
        if call.updates != "unknown":
            found.updates = call.updates
        if call.keeps_only_recent or (
            call.kind == "calls_for_service" and _RETENTION.search(page.page.excerpt)
        ):
            found.keeps_only_recent = True
        for role, link in chosen.items():
            self._add_example(found, link, role, "model")
            self._excerpts.pop(link.id, None)
        example = chosen.get("typical") or next(iter(chosen.values()), None)
        self._read_dates(key, found, page, example)
        missing = [field for field in ("description", "historical_interest")
                   if not getattr(found, field)]
        if missing:
            remarks.append(f"call again to add {' and '.join(missing)}")
        return True, "; ".join(["recorded", *remarks])

    def _basis(self, call: tools.RecordDocuments, links: Iterable[LinkRecord]) -> Basis:
        read = [file for link in links if (file := self.files.get(link.id)) and file.read]
        if read:
            return "scanned_file" if all(file.by_ocr for file in read) else "file"
        return "page" if call.access == "table_on_page" else "link"

    def _describe_finding(
        self, found: FoundDocuments, name: str, call: tools.RecordDocuments, basis: Basis
    ) -> None:
        """The description with the best basis leads. What it replaces, or adds to, is kept."""
        said = clean_metadata(call.description, TEXT_CHARS)
        better = BASES.index(basis) > BASES.index(found.described_from)
        if said and found.description and said != found.description:
            other = f"{found.name}: {found.description}" if better else f"{name}: {said}"
            if other not in found.other_descriptions and len(found.other_descriptions) < MAX_OTHER:
                found.other_descriptions.append(other)
        elif name != found.name and len(found.other_descriptions) < MAX_OTHER:
            found.other_descriptions.append(f"also called: {name}")
        if said and (better or not found.description):
            found.name, found.description, found.described_from = name, said, basis
        interest = clean_metadata(call.historical_interest, TEXT_CHARS)
        if interest and (better or not found.historical_interest):
            found.historical_interest = interest
        reason = clean_metadata(call.archive_gap_reason, TEXT_CHARS)
        if call.archive_gap != "unknown" and (better or found.archive_gap == "unknown"):
            found.archive_gap, found.archive_gap_reason = call.archive_gap, reason
        found.archive_gap_reason = found.archive_gap_reason or reason
        notes = clean_metadata(call.notes, TEXT_CHARS)
        if notes and notes not in (found.notes or ""):
            found.notes = clean_metadata(f"{found.notes or ''} {notes}", 2 * TEXT_CHARS)

    def _add_example(
        self, found: FoundDocuments, link: LinkRecord, role: str,
        chosen_by: Literal["model", "dates"],
    ) -> None:
        for example in found.examples:
            if example.url == link.url:
                if role not in example.roles:
                    example.roles.append(role)
                return
        if len(found.examples) < MAX_EXAMPLES:
            found.examples.append(self._example(link, [role], chosen_by))

    def _example(
        self, link: LinkRecord, roles: list[str], chosen_by: Literal["model", "dates"] = "model"
    ) -> Example:
        page = self.state.pages.get(link.page_id or "")
        return Example(
            url=link.url, label=link.link.text, roles=roles, chosen_by=chosen_by,
            heading=link.link.heading, found_on=page.url if page else None,
            file=self.files.get(link.id),
        )

    def documents(self) -> list[FoundDocuments]:
        """The findings, completed with what ordinary code knows about the links."""
        for key, found in self.findings.items():
            named = {role for example in found.examples for role in example.roles}
            for role, link in self._dated.get(key, {}).items():
                if role not in named:
                    self._add_example(found, link, role, "dates")
            for example in found.examples:  # A file can be read after it was recorded.
                link_id = self.state.link_id_of(example.url)
                example.file = self.files.get(link_id or "")
        return list(self.findings.values())

    def files_opened(self) -> list[Example]:
        return [self._example(self.state.links[link_id], []) for link_id in self.files]

    def _read_dates(
        self, key: tuple[str, str], found: FoundDocuments, page: PageRecord,
        example: LinkRecord | None,
    ) -> None:
        """How far back the records go, from the labels of the links that belong together."""
        today = date.today()
        for link_id in page.link_ids:
            record = self.state.links[link_id]
            alike = (
                (record.link.heading, record.link.kind) == (example.link.heading, example.link.kind)
                if example
                else record.link.kind == "document"
            )
            text = f"{record.link.text} {record.link.row or ''} {record.filename}"
            for span in extract_spans(text) if alike else []:
                if span.start > today:
                    continue
                # Without an example, the page can mix several series, so no link is picked.
                ends = self._dated.setdefault(key, {}) if (
                    example and not about_people(*_labels(record))) else {}
                if not found.oldest or span.start < found.oldest:
                    found.oldest, ends["oldest"] = span.start, record
                end = min(span.end, today)
                if not found.newest or end > found.newest:
                    found.newest, ends["newest"] = end, record

    def _note_outside(
        self, link: LinkRecord, kind: tools.DocumentKind, name: str
    ) -> tuple[bool, str]:
        if link.status != UNAPPROVED:
            return False, "host_is_already_approved"
        if about_people(link.link.text, link.link.heading) or about_people(name):
            return False, OUT_OF_SCOPE
        page = self.state.pages.get(link.page_id or "")
        if page is None or not self._add_outside(
            link.url, page.url, link.link.text, kind, clean_metadata(name, 200)
        ):
            return False, "too_many_hosts"
        return True, "recorded_for_manual_review"

    def _add_outside(
        self, url: str, linked_from: str, label: str, kind: tools.DocumentKind | None,
        name: str | None,
    ) -> bool:
        host = host_of(url)
        key = (host, (name or "").casefold())  # One host can hold several series.
        if key not in self.outside and len(self.outside) >= MAX_OUTSIDE:
            return False
        found = OutsideHost(
            host=host, example_url=url, linked_from=linked_from, label=label, kind=kind, name=name
        )
        self.outside.setdefault(key, found)
        return True

    # ---- what the model sees

    def observation(self, turns_left: int, results: list[dict[str, Any]]) -> str:
        state = self.state
        if state.focus and (self._view is None or self._view[0] != state.focus):
            page = state.pages[state.focus]
            # After the last link, or back on a page that was shown completely: from the start.
            links = self._not_shown(page) or self._in_order(page)
            self._view = (page.id, [record.id for record in links[:LINK_WINDOW]])
        window = LINK_WINDOW
        while True:
            text = self._render(turns_left, results, window)
            if len(text) <= MAX_OBSERVATION_CHARS or window <= 1:
                break
            window //= 2
        if self._view:
            seen = self._view[1][:window]
            self._view = (self._view[0], seen)
            state.mark_shown(link_id for link_id in seen if not state.shown[link_id])
        return text[:MAX_OBSERVATION_CHARS]

    def _in_order(self, page: PageRecord) -> list[LinkRecord]:
        """Menus repeat on every page of a site, so what is new on this page comes first."""
        records = [self.state.links[link_id] for link_id in page.link_ids]
        return sorted(
            (record for record in records if record.status != UNAPPROVED),
            key=lambda record: (record.page_id != page.id, -_score(record)),
        )

    def _not_shown(self, page: PageRecord) -> list[LinkRecord]:
        return [record for record in self._in_order(page) if not self.state.shown[record.id]]

    def _render(self, turns_left: int, results: list[dict[str, Any]], window: int) -> str:
        state, department = self.state, self.state.department
        focus = state.pages[state.focus] if state.focus else None
        shown = set(focus.link_ids) if focus else set()
        elsewhere = [
            record
            for record in state.links.values()
            if record.status == NEW
            and record.id not in shown
            and record.link.kind == "page_or_unknown"
            and _score(record)
        ]
        elsewhere.sort(key=_score, reverse=True)
        value = {
            "department": {
                "name": department.name, "city": department.city, "state": department.state,
            },
            "remaining": {
                "turns": turns_left, "pages": self._max_pages - self.pages_used,
                "files": self._max_files - self.files_used,
            },
            "police_page": self.police_page.id if self.police_page else None,
            "recorded_so_far": [
                {"kind": found.kind, "name": found.name[:80], "page_title": found.page_title[:80],
                 "described_from": found.described_from}
                for found in self.findings.values()
            ],
            "outside_hosts_noted": [
                {"host": found.host, "name": (found.name or "")[:80]}
                for found in self.outside.values()
            ],
            "opened_pages": [
                {
                    "id": page.id, "title": page.page.title[:80],
                    "links_not_shown_yet": len(self._not_shown(page)),
                }
                for page in state.pages.values()
            ],
            "files_read_but_not_recorded": [
                _describe(state.links[link_id]) | {"start_of_text": text}
                for link_id, text in list(self._excerpts.items())[-SHOWN_EXCERPTS:]
            ],
            "current_page": self._page_view(focus, window) if focus else None,
            "promising_links_on_other_pages": [
                _describe(record) for record in elsewhere[: min(window, ELSEWHERE_WINDOW)]
            ],
            "results_of_last_turn": results,
        }
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def _page_view(self, page: PageRecord, window: int) -> dict[str, Any]:
        records = [self.state.links[link_id] for link_id in page.link_ids]
        shown = [self.state.links[link_id] for link_id in (self._view or ("", []))[1][:window]]
        more = {record.id for record in self._not_shown(page)} - {record.id for record in shown}
        outside = [record for record in records if record.status == UNAPPROVED]
        outside.sort(key=_score, reverse=True)
        return {
            "id": page.id,
            "title": page.page.title,
            "excerpt": page.page.excerpt,
            "login_form_present": page.page.login_form,
            "links": [_describe(record) for record in shown],
            "links_not_shown_yet": len(more),
            "unapproved_external_links": [
                _describe(record) | {"host": host_of(record.url)}
                for record in outside[: min(window, OUTSIDE_WINDOW)]
            ],
        }


def _describe(record: LinkRecord) -> dict[str, Any]:
    fields = {
        "id": record.id,
        "text": record.link.text,
        "heading": record.link.heading,
        "file": record.filename[:100] if record.link.kind != "page_or_unknown" else None,
        "kind": record.link.kind,
        "status": record.status,
    }
    return {name: value for name, value in fields.items() if value}
