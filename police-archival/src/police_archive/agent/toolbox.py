"""Executes validated tool calls. Every check here holds regardless of what the model intended."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any

from pydantic import BaseModel

from police_archive.agent import tools
from police_archive.agent.relevance import meeting_part, out_of_scope
from police_archive.agent.state import (
    ARCHIVED,
    HAS_MINUTES,
    LEFT_OUT,
    MINUTES_MAY_FOLLOW,
    NEW,
    QUEUED,
    SKIPPED,
    UNAPPROVED,
    AgentState,
    LinkRecord,
)
from police_archive.documents.dates import verify_span
from police_archive.fetch.client import Fetched, FetchError
from police_archive.fetch.html import ParsedLink, ParsedPage, parse_page
from police_archive.fetch.retry import with_retries
from police_archive.models import (
    Category,
    Classification,
    DateSpan,
    OutcomeStatus,
    ResourceOutcome,
)
from police_archive.network.url_policy import host_of
from police_archive.orchestration.acquire import (
    TOO_LARGE,
    AcquireRequest,
    Acquirer,
    UnopenedPage,
)
from police_archive.storage.memory import NO_PAGE, NOT_SAVED, stable_url
from police_archive.storage.queue import ADDRESS_ONLY, QueuedFile
from police_archive.util import clean_metadata

_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_NO_STORAGE = "storage_limit"
# Perhaps not a fault of the file, or a later version of the processor can read it.
_MAY_PASS = frozenset({"scanner_error", "processor_error", "processor_rejected"})
_PAGE_OPENED = "not_a_file_opened_as_page"


class Toolbox:
    def __init__(self, state: AgentState, acquirer: Acquirer) -> None:
        self._state = state
        self._acquirer = acquirer
        self._archive = acquirer.archive
        self.finished = False
        self._pages_with_files: set[str | None] = set()
        self._noted = 0  # Addresses, as far as the log says.
        self._recorded = set(state.linked_from)

    async def execute(self, name: str, arguments: Any) -> dict[str, Any]:
        """Run one call and return a short, machine-generated result."""
        try:
            call = tools.parse_call(name, arguments)
        except tools.InvalidToolCall as exc:
            self._acquirer.log.write("tool_refused", code=str(exc))
            return {"tool": name[:64], "ok": False, "result": str(exc)}
        ok, result = await self._dispatch(call)
        target = getattr(call, "link_id", None) or getattr(call, "page_id", None)
        self._acquirer.log.write("tool", tool=name, target=target, code=result)
        return {"tool": name, "target": target, "ok": ok, "result": result}

    async def _dispatch(self, call: BaseModel) -> tuple[bool, str]:
        if isinstance(call, tools.FinishCollection):
            if self._state.review():
                return False, "not_yet:decide_on_the_links_that_were_passed_over"
            self.finished = True
            return True, "finished"
        if isinstance(call, tools.DownloadSeries):
            return await self._download_series(call)
        if isinstance(call, tools.ListLinks):
            if call.page_id not in self._state.pages:
                return False, "unknown_page_id"
            return self._state.go_on(self._state.pages[call.page_id])
        if isinstance(call, tools.SkipLinks):
            return self._skip(call)

        link = self._state.links.get(getattr(call, "link_id", ""))
        if link is None:
            return False, "unknown_link_id"
        self._state.touched(link)
        if isinstance(call, tools.RequestDomainApproval):
            return self._request_approval(link, call.reason)
        if link.status == UNAPPROVED or (
            link.outside and not isinstance(call, tools.DownloadDocument)
        ):
            return False, "host_not_approved"
        if isinstance(call, tools.CheckArchive):
            versions = self._archive.versions_of(link.url)
            return True, f"archived_versions:{len(versions)}"
        if isinstance(call, tools.RegisterSource):
            self._archive.register_page(link.url, clean_metadata(link.link.text))
            link.registered = True
            return True, "registered"
        if isinstance(call, tools.ReportUnsupported):
            return self._report_unsupported(link, call.reason)
        if isinstance(call, tools.FetchPage):
            return await self.fetch_page(link)
        if isinstance(call, tools.DownloadDocument):
            return await self._download(link, call)
        return False, "unknown_tool"

    async def fetch_page(self, link: LinkRecord) -> tuple[bool, str]:
        state = self._state
        if any(page.link_id == link.id for page in state.pages.values()):
            return False, "already_fetched"
        if link.link.kind != "page_or_unknown":
            return False, "not_a_page_use_download_document"
        if state.pages_used >= state.limits.max_pages:
            return False, "page_budget_exhausted"
        state.pages_used += 1
        try:
            fetched, data = await with_retries(
                lambda: self._read_page(link.url), state.limits, self._acquirer.sleep
            )
        except FetchError as exc:
            if moved := self._moved_to(link, exc):
                return await self.fetch_page(moved)
            found_on = self._found_on(link)
            outcome = self._acquirer.record_fetch_failure(
                link.url, exc, link.link.text, discovered_on=found_on
            )
            link.status, link.why = outcome.status.value, NO_PAGE
            return False, f"{outcome.status.value}:{outcome.code}"
        declared = (fetched.content_type or "").split(";", 1)[0].strip().lower()
        if declared not in _HTML_TYPES:
            return False, "not_a_page_use_download_document"
        page_id, parsed = self._add_page(link, fetched, data)
        if parsed.requires_javascript and link.id in state.source_ids:
            self._report_unsupported(link, "requires_javascript")
        return True, f"page:{page_id}"

    def _moved_to(self, link: LinkRecord, error: FetchError) -> LinkRecord | None:
        """The page at one of the meeting services that a page of the department now leads to."""
        state = self._state
        if error.code != "redirect_not_approved" or not error.url or not (
            state.may_open(error.url, link.url)
        ):
            return None
        target = state.add_link(replace(link.link, url=error.url), link.page_id, False)
        link.status, link.why = SKIPPED, "same_record_as_another_link"
        self._record_hosts()
        return target

    def _record_hosts(self) -> None:
        """So that the next run may open them without finding the link again."""
        for host, page in self._state.linked_from.items():
            if host not in self._recorded:
                self._recorded.add(host)
                url = next(link.url for link in self._state.links.values()
                           if host_of(link.url) == host)
                self._archive.record_linked_host(url, page)

    def _add_page(
        self, link: LinkRecord, fetched: Fetched, data: bytes
    ) -> tuple[str, ParsedPage]:
        state = self._state
        parsed = parse_page(data, fetched.final_url, fetched.content_type)
        saved = {stable_url(url): url for url in self._archive.sources.documents}
        page = state.add_page(link, fetched.final_url, parsed, saved)
        if link.status == NEW:
            link.status = "opened"
        self._record_hosts()
        self._note_archived(page.link_ids, saved)
        self._acquirer.log.write(
            "page", url=fetched.final_url, count=len(page.link_ids), waited=fetched.waited
        )
        self._log_noted()
        return page.id, parsed

    def progress(self) -> tuple[int, ...]:
        """Grows only when a turn finds something new, so repeated calls do not count."""
        sources = self._archive.sources
        return (
            len(self._state.pages), self._state.looked, len(self._acquirer.outcomes),
            self._state.queue.added, self._state.addresses.added,
            len(sources.collection_pages), len(sources.pending_domains),
        )

    async def _read_page(self, url: str) -> tuple[Fetched, bytes]:
        data = bytearray()
        async with self._acquirer.fetcher.stream(
            self._state.department.id, url, "page", self._state.limits
        ) as (fetched, chunks):
            async for chunk in chunks:
                data += chunk
        return fetched, bytes(data)

    def _note_archived(self, link_ids: list[str], saved: dict[str, str]) -> None:
        """Count resources archived by an earlier run once, without fetching them again."""
        for link_id in link_ids:
            link = self._state.links[link_id]
            if link.status == ARCHIVED and link.url not in self._acquirer.outcomes:
                known = self._archive.sources.documents[saved[stable_url(link.url)]]
                self._acquirer.add_outcome(
                    ResourceOutcome(
                        status=OutcomeStatus.UNCHANGED,
                        source_url=link.url,
                        label=clean_metadata(link.link.text),
                        classification=known.classification,
                        version_id=known.current_version_id,
                        code="already_archived_not_rechecked",
                    )
                )

    def _skip(self, call: tools.SkipLinks) -> tuple[bool, str]:
        """The model's own memory of what it decided against."""
        try:
            link_ids = tools.expand_links(call.links)
        except ValueError:
            return False, f"between_1_and_{tools.MAX_SERIES}_links_please"
        known = [self._state.links[item] for item in link_ids if item in self._state.links]
        skipped = [link for link in known if link.status == NEW]
        for link in skipped:
            self._state.touched(link)
            link.status, link.why = SKIPPED, call.why
            self._acquirer.log.write("skipped", url=link.url, reason=call.why)
        return bool(skipped), f"{len(skipped)} skipped:{call.why}"

    async def _download_series(self, call: tools.DownloadSeries) -> tuple[bool, str]:
        """Each link passes the same checks as a single download. Only the answer is shorter."""
        try:
            link_ids = tools.expand_links(call.links)
        except ValueError:
            return False, f"between_1_and_{tools.MAX_SERIES}_links_please"
        counts: Counter[str] = Counter()
        succeeded = False
        for link_id in link_ids:
            ok, result = await self._dispatch(tools.DownloadDocument(
                link_id=link_id,
                classification=call.classification,
                pages_are_records=call.pages_are_records,
            ))
            succeeded = succeeded or ok
            kept = 1 if result.startswith(_PAGE_OPENED) else 2
            counts[":".join(result.split(";", 1)[0].split(":")[:kept])] += 1
            if self._acquirer.budget.full or self._state.out_of_time():
                break  # The workflow stops too.
        return succeeded, ", ".join(f"{count} {result}" for result, count in counts.most_common())

    def _is_one_record(self, fetched: Fetched, data: bytes) -> bool:
        """A page with files that were not seen before is opened, so that they are not missed."""
        page = parse_page(data, fetched.final_url, fetched.content_type)
        return not (
            page.login_form
            or page.requires_javascript
            or any(
                link.kind == "document" and self._state.link_id_of(link.url) is None
                for link in page.links
            )
        )

    async def _download(
        self, link: LinkRecord, call: tools.DownloadDocument
    ) -> tuple[bool, str]:
        state = self._state
        if link.status not in (NEW, "opened"):
            return False, f"already_handled:{link.status}"
        classification = Classification(call.classification)
        if classification.category not in state.categories:
            return False, "category_not_wanted"
        if refused := self._left_out(link, classification):
            return False, refused
        if reason := out_of_scope(
            link.link.text, link.filename, link.link.heading, classification.category
        ):
            link.status = "out_of_scope"
            return False, f"out_of_scope:{reason}"
        if link.outside and link.kind not in state.address_only:
            self._request_approval(link, "holds a file of a kind that is saved here")
            return False, "host_not_approved:recorded_for_manual_review"
        if link.link.kind == "unsupported_file":
            return self._report_unsupported(link, f"file_type:{link.link.extension}")

        item = QueuedFile(
            url=link.url,
            classification=classification,
            label=link.link.text,
            day=next(iter(state.days_of(link)), None),
            discovered_on=self._found_on(link),
            unopened=link.link.kind == "page_or_unknown"
            and link.id not in state.source_ids
            and all(page.link_id != link.id for page in state.pages.values()),
            pages_are_records=call.pages_are_records,
            second_look=link.second_look,
            link_context=[text for text in (link.link.row, link.link.heading) if text],
            found_through=state.path_to(link),
        )
        notes = self._apply_dates(item, link, call)
        department = state.department
        if item.coverage and (
            (department.collect_from and item.coverage.end < department.collect_from)
            or (department.collect_to and item.coverage.start > department.collect_to)
        ):
            link.status = "outside_wanted_dates"
            return False, "outside_wanted_dates"
        kind = self._kind(link, classification)
        if kind in state.address_only and not self._needs_a_look(item, link):
            self._note(link, kind)
            return True, ";".join([ADDRESS_ONLY, *notes])
        state.queue.add(item)
        link.status = QUEUED
        # A link that says nothing about its type can lead to a folder, and that is still a part of
        # the exploration. Once a page has offered one file this way, its other links can wait.
        if item.unopened and link.page_id not in self._pages_with_files:
            ok, result = await self.save(item)
            if ok and not result.startswith(_PAGE_OPENED):
                self._pages_with_files.add(link.page_id)
        else:
            ok, result = True, QUEUED
        return ok, ";".join([result, *notes])

    async def save(self, item: QueuedFile) -> tuple[bool, str]:
        """Download one file of the queue. What failed for now stays in it for the next run."""
        state, queue = self._state, self._state.queue
        link = state.links.get(state.link_id_of(item.url) or "") or state.add_link(
            ParsedLink(url=item.url, text=item.label or ""), None, False)
        if link.status == UNAPPROVED:  # The approval was withdrawn since.
            queue.remove(item)
            return False, "host_not_approved"
        if refused := self._left_out(link, item.classification):
            queue.remove(item)  # Now its minutes are known.
            return False, refused
        if self._kind(link, item.classification) in state.address_only:
            return await self._save_address(item, link)
        if link.outside:
            queue.remove(item)
            return False, "host_not_approved"
        if state.files_used >= state.limits.max_files:
            queue.not_now(item)
            return False, "file_budget_exhausted"
        state.files_used += 1
        request = AcquireRequest(
            url=item.url, classification=item.classification, label=item.label,
            discovered_on=item.discovered_on, coverage=item.coverage, suggestion=item.suggestion,
            basis=item.basis, link_context=item.link_context, found_through=item.found_through,
            publication_date=item.publication_date, date_evidence=item.date_evidence,
            large=item.large,
            unopened=item.unopened and all(
                page.link_id != link.id for page in state.pages.values()),
            is_one_record=self._is_one_record if item.pages_are_records else None,
        )
        try:
            outcome = await self._acquirer.acquire(request)
        except UnopenedPage as page:
            # It counts as a page. Its links are now visible, without a second request for it.
            state.files_used -= 1
            return self._was_a_page(item, link, page.fetched, page.data)
        return self._settle(item, link, outcome)

    def _was_a_page(
        self, item: QueuedFile, link: LinkRecord, fetched: Fetched, data: bytes
    ) -> tuple[bool, str]:
        self._state.pages_used += 1
        self._state.queue.remove(item)
        link.status = NEW
        page_id, _ = self._add_page(link, fetched, data)
        return True, f"{_PAGE_OPENED}:{page_id}"

    def _settle(
        self, item: QueuedFile, link: LinkRecord, outcome: ResourceOutcome
    ) -> tuple[bool, str]:
        """What an answer means for the queue."""
        state, queue = self._state, self._state.queue
        link.status = outcome.status.value
        ok = outcome.status in (OutcomeStatus.COLLECTED, OutcomeStatus.UNCHANGED)
        if outcome.code == TOO_LARGE and state.limits.has_large_files and not item.large:
            item.large, link.status = True, QUEUED
            return False, "too_large_for_now:tried_again_at_the_end"
        if ok:
            queue.remove(item)
            if item.second_look:  # Shows whether the rules for second looks fit.
                self._acquirer.log.write("second_look_was_right", url=link.url)
        elif outcome.code == _NO_STORAGE:
            queue.not_now(item)
        elif outcome.code == TOO_LARGE or not (
            outcome.status is OutcomeStatus.FAILED or outcome.code in _MAY_PASS
        ) or not queue.try_later(item):
            queue.remove(item)
            link.why = NOT_SAVED
        return ok, f"{outcome.status.value}:{outcome.code}"

    # ---- files of which only the address is noted

    def _needs_a_look(self, item: QueuedFile, link: LinkRecord) -> bool:
        """A link that says nothing about its type can lead to a page with files of its own. Only
        meetings are clear: such a page has no day of a meeting."""
        return item.unopened and not (
            item.classification.category is Category.MEETINGS and self._state.days_of(link))

    async def _save_address(self, item: QueuedFile, link: LinkRecord) -> tuple[bool, str]:
        state = self._state
        if self._needs_a_look(item, link):
            try:
                page = await with_retries(
                    lambda: self._read_if_page(item.url), state.limits, self._acquirer.sleep)
            except FetchError as exc:
                if exc.code == "redirect_not_approved" and exc.url and (
                    ParsedLink(exc.url, "").kind == "document"
                ):
                    return self._save_noted(item, link)  # A file on another host is enough.
                return self._settle(item, link, self._acquirer.record_fetch_failure(
                    item.url, exc, item.label, item.classification, item.discovered_on))
            if page and not (item.pages_are_records and self._is_one_record(*page)):
                return self._was_a_page(item, link, *page)
        return self._save_noted(item, link)

    def _save_noted(self, item: QueuedFile, link: LinkRecord) -> tuple[bool, str]:
        self._state.queue.remove(item)
        self._note(link, self._kind(link, item.classification), item.discovered_on)
        return True, ADDRESS_ONLY

    async def _read_if_page(self, url: str) -> tuple[Fetched, bytes] | None:
        """None for a file. Nothing more of it is read than its beginning."""
        data, limits = bytearray(), self._state.limits
        async with self._acquirer.fetcher.stream(
            self._state.department.id, url, "document", limits
        ) as (fetched, chunks):
            if (fetched.content_type or "").split(";", 1)[0].strip().lower() not in _HTML_TYPES:
                return None
            async for chunk in chunks:
                data += chunk
                if len(data) > limits.max_page_bytes or data.startswith(b"%PDF"):
                    return None
        return fetched, bytes(data)

    def _note(self, link: LinkRecord, kind: Classification, found_on: str | None = None) -> None:
        self._state.note_address(link, kind, found_on)
        self._log_noted()

    def _log_noted(self) -> None:
        if new := self._state.addresses.added - self._noted:
            self._noted += new
            self._acquirer.log.write("noted", count=new)

    @staticmethod
    def _kind(link: LinkRecord, classification: Classification) -> Classification:
        """The model may call a packet an agenda."""
        packet = classification is Classification.MEETING_AGENDA and (
            meeting_part(link.link.text, link.url) == "packet")
        return Classification.MEETING_PACKET if packet else classification

    def _left_out(self, link: LinkRecord, classification: Classification) -> str | None:
        """Kinds that are not collected for now, and agendas of meetings that have minutes."""
        state = self._state
        link.kind = self._kind(link, classification)
        if link.kind not in state.kinds:
            link.status = LEFT_OUT
            return link.status
        if link.kind in state.address_only:
            return None
        if classification is Classification.MEETING_AGENDA and state.agendas_after_days is not None:
            if state.minutes_exist(link):
                link.status = HAS_MINUTES
                return link.status
            if state.minutes_may_follow(link):
                link.status = MINUTES_MAY_FOLLOW
                return link.status
        return None

    def _apply_dates(
        self, request: QueuedFile, link: LinkRecord, call: tools.DownloadDocument
    ) -> list[str]:
        """Dates in the link's own words are evidence. Others are only the agent's suggestion."""
        text, heading = link.link.text, link.link.heading or ""
        evidence = [text, link.filename, link.link.row or "", f"{text} {heading}"]
        notes = []
        if call.coverage_start and call.coverage_end:
            if call.coverage_start <= call.coverage_end:
                request.suggestion = DateSpan(start=call.coverage_start, end=call.coverage_end)
                request.basis = clean_metadata(call.coverage_basis, 200)
            verified = verify_span(call.coverage_start, call.coverage_end, evidence)
            if verified:
                request.coverage, request.date_evidence = verified
            else:
                notes.append("coverage_dates_not_found_in_evidence")
        elif call.coverage_start or call.coverage_end:
            notes.append("coverage_needs_both_dates")
        if call.publication_date:
            published = verify_span(call.publication_date, call.publication_date, evidence)
            if published:
                request.publication_date = call.publication_date
                request.date_evidence = request.date_evidence or published[1]
            else:
                notes.append("publication_date_not_found_in_evidence")
        return notes

    def _request_approval(self, link: LinkRecord, reason: str) -> tuple[bool, str]:
        if link.status != UNAPPROVED and not link.outside:
            return False, "host_already_approved"
        self._archive.record_pending_domain(
            link.url, self._found_on(link), clean_metadata(reason) or "unspecified"
        )
        self._acquirer.add_outcome(
            ResourceOutcome(
                status=OutcomeStatus.PENDING_DOMAIN_APPROVAL,
                source_url=link.url,
                label=clean_metadata(link.link.text),
                code="host_not_approved",
            )
        )
        link.status = OutcomeStatus.PENDING_DOMAIN_APPROVAL.value
        return True, "recorded_for_manual_review"

    def _report_unsupported(self, link: LinkRecord, reason: str) -> tuple[bool, str]:
        self._acquirer.add_outcome(
            ResourceOutcome(
                status=OutcomeStatus.UNSUPPORTED,
                source_url=link.url,
                label=clean_metadata(link.link.text),
                code="unsupported_source",
                detail=clean_metadata(reason),
            )
        )
        link.status = OutcomeStatus.UNSUPPORTED.value
        return True, "recorded_as_unsupported"

    def _found_on(self, link: LinkRecord) -> str | None:
        page = self._state.pages.get(link.page_id) if link.page_id else None
        return page.url if page else None
