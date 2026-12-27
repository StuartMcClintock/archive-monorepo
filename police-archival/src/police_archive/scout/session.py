"""One survey of one department: what was seen, what the model sees, and what each call may do.

Every check here holds whatever the model intended. The gateway enforces the approved hosts again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Hashable
from datetime import date
from typing import Any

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
from police_archive.scout.models import Example, FoundDocuments, OutsideHost, PageProblem
from police_archive.util import clean_metadata

LINK_WINDOW, OUTSIDE_WINDOW, ELSEWHERE_WINDOW = 60, 15, 20
MAX_SEEDS, MAX_EXAMPLES, MAX_FINDINGS, MAX_OUTSIDE = 4, 5, 60, 20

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


def _score(record: LinkRecord) -> int:
    words = re.sub(r"[_%+./-]+", " ", f"{record.link.text} {record.filename}")
    return 2 * bool(_POLICE.search(words)) + bool(_RECORDS.search(words))


class ScoutSession:
    def __init__(
        self,
        department: Department,
        limits: Limits,
        max_pages: int,
        fetcher: Fetcher,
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
            self.state.focus, self.state.focus_offset = next(iter(self.state.pages)), None
        return bool(self.state.pages)

    def progress(self) -> Hashable:
        return (
            len(self.state.pages), len(self.state.viewed), len(self.findings), len(self.outside),
            len(self.problems), self.police_page and self.police_page.id,
            sum(len(found.examples) for found in self.findings.values()),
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
        if isinstance(call, tools.OpenPage | tools.NoteOutsideHost):
            link = state.links.get(call.link_id)
            if link is None:
                return False, "unknown_link_id"
            if isinstance(call, tools.NoteOutsideHost):
                return self._note_outside(link, call.kind, call.series_name)
            return await self._open(link)
        page = state.pages.get(getattr(call, "page_id", ""))
        if page is None:
            return False, "unknown_page_id"
        if isinstance(call, ListLinks):
            state.focus, state.focus_offset = page.id, call.offset
            if call.offset < max(1, len(page.link_ids)):
                state.viewed.add((page.id, call.offset))
            return True, "shown_as_current_page"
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
            return False, "not_a_page"  # The scout only maps files. It never requests them.
        if self.pages_used >= self._max_pages:
            return False, "page_budget_exhausted"
        self.pages_used += 1
        try:
            fetched, data = await read_page(
                self._fetcher, state.department.id, link.url, state.limits, self._sleep
            )
        except FetchError as exc:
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

    def _record(self, page: PageRecord, call: tools.RecordDocuments) -> tuple[bool, str]:
        example = self.state.links.get(call.example_link) if call.example_link else None
        if call.example_link and (example is None or example.id not in page.link_ids):
            return False, "example_link_is_not_on_that_page"
        label = (example.link.text, example.link.heading, example.filename) if example else (
            page.page.title,
        )
        # Separately, so that a harmless name cannot excuse the label, or the other way around.
        if about_people(*label) or about_people(call.series_name):
            return False, "records_about_named_people_are_out_of_scope"
        name = clean_metadata(call.series_name, 200)
        if name is None:
            return False, "name_is_empty"
        # A page can hold several series. Call logs are one, whatever they are called.
        key = (page.url, "" if call.kind == "calls_for_service" else name.casefold())
        found = self.findings.get(key)
        if found is None:
            if len(self.findings) >= MAX_FINDINGS:
                return False, "too_many_findings"
            found = FoundDocuments(
                kind=call.kind, name=name, page_url=page.url, page_title=page.page.title,
                description=clean_metadata(call.description, 600),
                historical_interest=clean_metadata(call.historical_interest, 600),
                archive_gap=call.archive_gap,
                archive_gap_reason=clean_metadata(call.archive_gap_reason, 600),
            )
            self.findings[key] = found
        if call.access != "unknown":
            found.access = call.access
        if call.updates != "unknown":
            found.updates = call.updates
        if call.keeps_only_recent or (
            call.kind == "calls_for_service" and _RETENTION.search(page.page.excerpt)
        ):
            found.keeps_only_recent = True
        if example and len(found.examples) < MAX_EXAMPLES:
            entry = Example(url=example.url, label=example.link.text)
            if entry not in found.examples:
                found.examples.append(entry)
        self._read_dates(found, page, example)
        return True, "recorded"

    def _read_dates(
        self, found: FoundDocuments, page: PageRecord, example: LinkRecord | None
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
                found.oldest = min(found.oldest or span.start, span.start)
                found.newest = max(found.newest or span.start, min(span.end, today))

    def _note_outside(
        self, link: LinkRecord, kind: tools.DocumentKind, name: str
    ) -> tuple[bool, str]:
        if link.status != UNAPPROVED:
            return False, "host_is_already_approved"
        if about_people(link.link.text, link.link.heading) or about_people(name):
            return False, "records_about_named_people_are_out_of_scope"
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
        window = LINK_WINDOW
        while True:
            text = self._render(turns_left, results, window)
            if len(text) <= MAX_OBSERVATION_CHARS or window <= 1:
                return text[:MAX_OBSERVATION_CHARS]
            window //= 2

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
            "remaining": {"turns": turns_left, "pages": self._max_pages - self.pages_used},
            "police_page": self.police_page.id if self.police_page else None,
            "recorded_so_far": [
                {"kind": found.kind, "name": found.name[:80], "page_title": found.page_title[:80]}
                for found in self.findings.values()
            ],
            "outside_hosts_noted": [
                {"host": found.host, "name": (found.name or "")[:80]}
                for found in self.outside.values()
            ],
            "opened_pages": [
                {"id": page.id, "title": page.page.title[:80]} for page in state.pages.values()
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
        # Menus repeat on every page of a site, so what is new on this page comes first. The order
        # never changes, so list_links offsets stay valid.
        internal = sorted(
            (record for record in records if record.status != UNAPPROVED),
            key=lambda record: (record.page_id != page.id, -_score(record)),
        )
        outside = [record for record in records if record.status == UNAPPROVED]
        outside.sort(key=_score, reverse=True)
        offset = self.state.focus_offset or 0
        return {
            "id": page.id,
            "title": page.page.title,
            "excerpt": page.page.excerpt,
            "login_form_present": page.page.login_form,
            "links": [_describe(record) for record in internal[offset : offset + window]],
            "links_in_total": len(internal),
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
