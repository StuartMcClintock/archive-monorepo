"""The agent workflow as an explicit state machine.

    REVISIT -> SEED -> DECIDE -> ACT -> DECIDE ... -> SECOND_LOOK -> DECIDE ... -> DOWNLOAD -> DONE

Only DECIDE calls the model. In ACT, most files are only put in a queue, so that the model gets to
see the whole website early. DOWNLOAD goes back to DECIDE if a link led to a page and not to a file.
If an earlier run left files in the queue, DOWNLOAD also comes first. It has no time limit, but when
it takes long, the next department begins meanwhile.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from enum import StrEnum

from police_archive.agent.prompts import SYSTEM_PROMPT
from police_archive.agent.state import ARCHIVED, NEW, AgentState, LinkRecord
from police_archive.agent.toolbox import Toolbox
from police_archive.agent.tools import tool_definitions
from police_archive.config import Mode
from police_archive.fetch.html import ParsedLink
from police_archive.llm.base import (
    MAX_OBSERVATION_CHARS,
    Decision,
    LlmError,
    ToolCall,
)
from police_archive.llm.session import DepartmentModel, ModelPaused
from police_archive.models import Classification
from police_archive.orchestration.acquire import AcquireRequest, Acquirer
from police_archive.orchestration.slots import Place
from police_archive.storage.memory import KNOWN, LATER, PageMemory
from police_archive.storage.queue import QueuedFile

MAX_IDLE_TURNS = 3
# The most time for what earlier runs found, so that discovery has the rest. First files that may
# have changed, then, up to the second share, pages that may list new records.
REVISIT_SHARE, KNOWN_SHARE = 0.2, 0.35
SAVE_EVERY = 20  # Downloads. After a crash, files that were saved since are recognized.
ASIDE_AFTER_SECONDS = 300  # Of downloads, mostly waiting for a slow website.
_OVERHEAD_CHARS = len(SYSTEM_PROMPT) + len(json.dumps(tool_definitions()))


class Phase(StrEnum):
    REVISIT = "revisit"
    SEED = "seed"
    DECIDE = "decide"
    ACT = "act"
    SECOND_LOOK = "second_look"
    DOWNLOAD = "download"
    DONE = "done"


class StopReason(StrEnum):
    FINISHED = "finished"
    STEP_BUDGET = "step_budget"
    TOKEN_BUDGET = "token_budget"
    STALLED = "stalled"
    DEPARTMENT_STORAGE_LIMIT = "department_storage_limit"  # limits.max_department_bytes
    ARCHIVE_STORAGE_LIMIT = "archive_storage_limit"  # storage.max_total_bytes, for all departments
    TIME_LIMIT = "time_limit"  # run.exploring_minutes. The queue was still downloaded.
    NO_ACCESSIBLE_SOURCE = "no_accessible_source"


class DepartmentWorkflow:
    def __init__(
        self, state: AgentState, acquirer: Acquirer, model: DepartmentModel,
        place: Place | None = None,
    ) -> None:
        self.state = state
        self._place = place
        self._acquirer = acquirer
        self._model = model
        self._toolbox = Toolbox(state, acquirer)
        self._calls: list[ToolCall] = []
        self._idle_turns = 0
        self._progress = self._toolbox.progress()  # When the last turn ended.
        self._looked_again = False
        self._first: Phase | None = None  # What follows the files that an earlier run left.
        self._ending: StopReason | None = None  # Once the model is done, or may not go on.
        self.stop_reason: StopReason | None = None

    async def run(self) -> StopReason:
        """Run to completion. Raises LlmError when the model stays unavailable."""
        handlers: dict[Phase, Callable[[], Awaitable[Phase]]] = {
            Phase.REVISIT: self._revisit,
            Phase.SEED: self._seed,
            Phase.DECIDE: self._decide,
            Phase.ACT: self._act,
            Phase.SECOND_LOOK: self._second_look,
            Phase.DOWNLOAD: self._download,
        }
        phase = Phase.REVISIT if self.state.mode is Mode.INCREMENTAL else Phase.SEED
        if self._next_leftover():
            self._first, phase = phase, Phase.DOWNLOAD
        while phase is not Phase.DONE:
            self._acquirer.log.write("phase", phase=phase.value)
            try:
                phase = await handlers[phase]()
                if phase is not Phase.DONE:
                    await self._come_back()
            except asyncio.CancelledError:
                # Somebody ended the run, or the time is up. In the middle of ACT, the memory would
                # take links for passed over that the model has just chosen.
                if phase in (Phase.DECIDE, Phase.DOWNLOAD):
                    self._remember()
                else:
                    self._save_files()
                raise
            except LlmError:
                # What the model chose before does not need it any more.
                self._ending = StopReason.STALLED
                await self._download()
                self._remember()
                raise
        assert self.stop_reason is not None
        self._remember(finished=self.stop_reason is StopReason.FINISHED)
        return self.stop_reason

    def _remember(self, finished: bool = False) -> None:
        if self.state.memory:
            self.state.memory.save(self.state, finished)
        self._save_files()

    def _save_files(self) -> None:
        self.state.addresses.save()  # First, because they have left the queue.
        self.state.queue.save()

    async def _come_back(self) -> None:
        """Exploring needs a slot again."""
        if self._place and self._place.aside:
            self._acquirer.log.write("waits_for_slot")
            started = self.state.clock()
            await self._place.back()
            self.state.download_seconds += self.state.clock() - started
            self._acquirer.log.write("has_slot")

    def _stop(self, reason: StopReason) -> Phase:
        self.stop_reason = reason
        self._acquirer.log.write("stop", reason=reason.value)
        return Phase.DONE

    def _next_leftover(self) -> QueuedFile | None:
        """What an earlier run chose and can be downloaded before any page is opened. An agenda has
        to wait, because its minutes may turn up. Large files always come last."""
        item = self.state.queue.next(self.state.kinds - {Classification.MEETING_AGENDA})
        return None if item is None or item.large else item

    async def _download(self) -> Phase:
        """Download what the model chose, in this run or an earlier one, the most urgent first."""
        started = self.state.clock()
        try:
            return await self._work_through_queue()
        finally:
            self.state.download_seconds += self.state.clock() - started

    async def _work_through_queue(self) -> Phase:
        state, pages, count = self.state, len(self.state.pages), 0
        started = state.clock()
        first, self._first = self._first, None
        self._acquirer.log.write("queue", count=len(state.queue))
        while item := self._next_leftover() if first else state.queue.next(state.kinds):
            if full := self._storage_limit():
                return self._stop(full)
            new_pages = len(state.pages) - pages
            if new_pages and item.large and self._may_ask():
                break  # A few huge files could use up the storage, so they come last.
            large = item.large
            _, result = await self._toolbox.save(item)
            if item.large == large:  # Else it was too large, and has one more chance at the end.
                state.queue.not_now(item)  # Whatever happened, no file is tried forever.
            self._acquirer.log.write("download", code=result)
            count += 1
            if count % SAVE_EVERY == 0:
                self._remember()
            if self._place and state.clock() - started >= ASIDE_AFTER_SECONDS and (
                self._place.leave()
            ):
                self._acquirer.log.write("stepped_aside")
        self._remember()
        if first:
            return first
        new_pages = len(state.pages) - pages
        if self._ending is None or (new_pages and self._may_ask()):
            self._ending, self._toolbox.finished, self._idle_turns = None, False, 0
            state.recent.append(
                {"ok": True, "result": f"downloads_done:{count};were_pages_and_opened:{new_pages}"}
            )
            self._progress = self._toolbox.progress()
            return Phase.DECIDE
        return self._stop(self._ending or StopReason.FINISHED)

    def _may_ask(self) -> bool:
        """Whether the model could still look at pages that the downloads opened."""
        return self._ending in (None, StopReason.FINISHED, StopReason.STALLED)

    def _storage_limit(self) -> StopReason | None:
        """Every further download would fail, and each would cost tokens and a request."""
        budget = self._acquirer.budget
        if budget.parent is not None and budget.parent.full:
            return StopReason.ARCHIVE_STORAGE_LIMIT
        return StopReason.DEPARTMENT_STORAGE_LIMIT if budget.full else None

    async def _revisit(self) -> Phase:
        """Recheck known URLs, least recently checked first, using HTTP validators."""
        documents = sorted(
            (
                known
                for known in self._acquirer.archive.sources.documents.values()
                if known.classification.category in self.state.categories
                and known.classification not in self.state.address_only
            ),
            key=lambda known: (known.last_checked_at, known.source_url),
        )
        for known in documents[: self.state.limits.max_revisits]:
            if self._storage_limit() or self.state.out_of_time(REVISIT_SHARE):
                break  # The next run begins with those that were not checked now.
            entry = self._acquirer.archive.find_content(known.current_sha256)
            await self._acquirer.acquire(
                AcquireRequest(
                    url=known.source_url,
                    classification=known.classification,
                    label=known.label,
                    discovered_on=entry.discovered_on if entry else None,
                    # The label has not been re-read. If the content changed, its period is worked
                    # out again: some sites replace the file behind the same URL every week.
                    suggestion=entry.coverage if entry else None,
                    basis="the previous version" if entry else None,
                    publication_date=entry.publication_date if entry else None,
                    link_context=entry.link_context if entry else [],
                    found_through=entry.found_through if entry else [],
                    large=bool(entry and entry.size > self.state.limits.max_download_bytes),
                    etag=known.etag,
                    last_modified=known.last_modified,
                )
            )
        return Phase.SEED

    async def _seed(self) -> Phase:
        if full := self._storage_limit():
            return self._stop(full)
        # Opening pages is pointless if the model is already known to be unavailable.
        self._model.ensure_available()
        state, archive = self.state, self._acquirer.archive
        documents = archive.sources.documents
        pages = [(url, "Starting page") for url in state.department.seed_urls]
        pages += [
            (page.url, page.label or "Registered collection page")
            for page in archive.sources.collection_pages
        ]
        # Hosts that waited for a person when a rule came to open them.
        pages += [
            (waiting.example_url, "Linked from the official website")
            for waiting in archive.sources.pending_domains.values()
            if state.rules and state.rules.opens(waiting.host, waiting.found_on)
            and ParsedLink(waiting.example_url, "").kind == "page_or_unknown"
            and not (state.memory and state.memory.status_of(waiting.example_url))
        ]
        to_open: list[LinkRecord] = []
        for number, (url, label) in enumerate(pages):
            if number >= len(state.department.seed_urls) and self._skip_recent() and (
                state.memory and state.memory.opened_recently(url)
            ):
                continue
            # Registration never outlives approval: add_link marks unapproved hosts again.
            link = state.add_link(ParsedLink(url=url, text=label), None, False)
            if link.status in (KNOWN, LATER):
                link.status = NEW
            if link.id not in state.source_ids:
                state.source_ids.append(link.id)
                to_open.append(link)
        seeds = len(state.department.seed_urls)
        for page in state.memory.pages_to_open(self._skip_recent()) if state.memory else []:
            link = self._known_page(page)
            if link not in to_open:
                to_open.append(link)
            elif page.unfinished and to_open.index(link) >= seeds:
                to_open.remove(link)
                to_open.insert(seeds, link)
        for url in state.department.dataset_urls:
            label = "Operator-approved dataset export"
            link = state.add_link(ParsedLink(url=url, text=label), None, url in documents)
            if link.id not in state.source_ids:
                state.source_ids.append(link.id)

        for number, link in enumerate(to_open):
            if number >= seeds and (
                state.out_of_time(KNOWN_SHARE) or state.pages_used >= state.limits.max_pages
            ):
                break  # The next run begins with those that were not opened now.
            if link.status == NEW:
                await self._toolbox.fetch_page(link)
        for link in to_open:
            if link.status == NEW and link.id not in state.source_ids:
                link.status = KNOWN
        usable = state.pages or any(
            state.links[item].status in (NEW, ARCHIVED) for item in state.source_ids
        )
        return Phase.DECIDE if usable else self._stop(StopReason.NO_ACCESSIBLE_SOURCE)

    def _skip_recent(self) -> bool:
        """A backfill that goes on after some hours has no use for pages that it has just read. But
        an incremental run looks for what is new, and an agenda needs to know of all minutes."""
        return self.state.mode is Mode.BACKFILL and not any(
            item.classification is Classification.MEETING_AGENDA for item in self.state.queue)

    def _known_page(self, page: PageMemory) -> LinkRecord:
        """A page of an earlier run, with what led there, because that helps to date its files."""
        link = self.state.add_link(ParsedLink(url=page.url, text=page.label), None, False)
        if link.page_id is None and link.id not in self.state.source_ids:
            link.path, link.depth = page.path, page.depth
        if link.status in (KNOWN, LATER):
            link.status = NEW
        return link

    async def _second_look(self) -> Phase:
        """After everything that is new: links and pages that an earlier run decided against."""
        state, memory = self.state, self.state.memory
        self._looked_again = True
        found = self._show_again()
        started, share = state.spent(), memory.rules.share if memory else 0
        for page in memory.pages_due() if memory else []:
            if state.out_of_time() or state.pages_used >= state.limits.max_pages or (
                state.seconds is not None and state.spent() - started >= share * state.seconds
            ):
                break
            known = state.link_id_of(page.url)
            if known and state.links[known].status != KNOWN:
                continue  # The model opened it by itself.
            ok, _ = await self._toolbox.fetch_page(self._known_page(page))
            if ok:
                found += self._show_again(next(reversed(state.pages)))
        self._acquirer.log.write("second_look", count=found)
        if not found:
            return Phase.DOWNLOAD
        self._ending, self._idle_turns, self._toolbox.finished = None, 0, False
        self._progress = self._toolbox.progress()
        state.recent.append({"ok": False, "result": "not_yet:new_links_on_pages_of_earlier_runs"})
        return Phase.DECIDE

    def _show_again(self, page_id: str | None = None) -> int:
        """Put links in view whose time has come, and count them with the new ones of a page."""
        count = 0
        for link in self.state.links.values():
            if link.status == LATER or (page_id and link.page_id == page_id and link.fresh):
                count += link.status in (LATER, NEW)
                link.status = NEW if link.status == LATER else link.status
                link.second_look = True
        return count

    def _end(self, reason: StopReason) -> Phase:
        """The model is done. What earlier runs decided against has its turn now."""
        self._ending = reason
        if self.state.memory and not self._looked_again:
            return Phase.SECOND_LOOK
        return Phase.DOWNLOAD

    async def _decide(self) -> Phase:
        state = self.state
        if full := self._storage_limit():  # Another department may have used up the archive.
            return self._stop(full)
        if state.out_of_time():
            self._ending = StopReason.TIME_LIMIT
            return Phase.DOWNLOAD
        if state.steps_used >= state.limits.max_agent_steps:
            self._ending = StopReason.STEP_BUDGET
            return Phase.DOWNLOAD
        counts = Counter(item.status.value for item in self._acquirer.outcomes.values())
        files = Counter(
            entry.classification.category.value for entry in self._acquirer.archive.entries
        ) + state.addresses.by_category()
        observation = state.observation(counts, MAX_OBSERVATION_CHARS, files)
        # Four characters per token is rough, but this only decides whether to start a turn.
        estimate = (len(observation) + _OVERHEAD_CHARS) // 4
        if state.tokens_used + estimate > state.limits.token_budget:
            self._ending = StopReason.TOKEN_BUDGET
            return Phase.DOWNLOAD
        state.steps_used += 1
        try:
            decision = await self._ask(observation, estimate)
        except ModelPaused:
            state.steps_used -= 1
            return Phase.DOWNLOAD  # That needs no model. After it, the question is asked again.
        self._acquirer.log.write(
            "decision",
            count=len(decision.calls),
            tokens_in=decision.input_tokens,
            tokens_out=decision.output_tokens,
        )
        self._calls = decision.calls
        return Phase.ACT

    async def _ask(self, observation: str, estimate: int) -> Decision:
        """Retries, concurrency and run-wide failures are the shared model's business."""
        state = self.state

        def failed(error: LlmError, attempt: int) -> None:
            state.tokens_in += error.tokens
            self._acquirer.log.write(
                "llm_error", category=error.category.value, code=error.code, attempt=attempt
            )

        def wait(seconds: float) -> None:
            self._remember()
            state.pause(seconds)
            self._acquirer.log.write("paused", count=round(seconds))

        decision = await self._model.decide(
            observation, failed,
            busy=lambda: state.queue.next(state.kinds) is not None, on_wait=wait,
        )
        state.tokens_in += decision.input_tokens or 0
        state.tokens_out += decision.output_tokens or 0
        if decision.input_tokens is None or decision.output_tokens is None:
            state.turns_without_usage += 1
            state.tokens_estimated += estimate
        return decision

    async def _act(self) -> Phase:
        self.state.recent.clear()
        for call in self._calls:
            result = await self._toolbox.execute(call.name, call.arguments)
            self.state.recent.append(result)
            if self._toolbox.finished:
                return self._end(StopReason.FINISHED)
            if full := self._storage_limit():
                return self._stop(full)
            if self.state.out_of_time():
                break  # DECIDE ends the exploration.
            await asyncio.sleep(0)
        if not self._calls:
            self.state.recent.append(
                {"ok": False, "result": "no tool call received; use finish_collection to end"}
            )
        # A model without memory can repeat harmless calls forever, so "ok" alone is not progress.
        # Links that this turn showed for the first time count too, also if none was of use.
        self._remember()
        progress = self._toolbox.progress()
        self._idle_turns = 0 if progress != self._progress else self._idle_turns + 1
        self._progress = progress
        if self._idle_turns >= MAX_IDLE_TURNS:
            if not self.state.reviewing and self.state.review():
                self._idle_turns = 0  # A last look at what it passed over. Often it helps.
                return Phase.DECIDE
            return self._end(StopReason.STALLED)
        return Phase.DECIDE
