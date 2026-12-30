"""The agent workflow as an explicit state machine.

    REVISIT -> SEED -> DECIDE -> ACT -> DECIDE ... -> SECOND_LOOK -> DECIDE ... -> LARGE -> DONE

Only DECIDE calls the model. REVISIT, SEED, SECOND_LOOK and LARGE are deterministic.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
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
from police_archive.llm.session import RunModel
from police_archive.orchestration.acquire import AcquireRequest, Acquirer
from police_archive.storage.memory import KNOWN, LATER, PageMemory

MAX_IDLE_TURNS = 3
# The most time for what earlier runs found, so that discovery has the rest. First files that may
# have changed, then, up to the second share, pages that may list new records.
REVISIT_SHARE, KNOWN_SHARE = 0.25, 0.5
_OVERHEAD_CHARS = len(SYSTEM_PROMPT) + len(json.dumps(tool_definitions()))


class Phase(StrEnum):
    REVISIT = "revisit"
    SEED = "seed"
    DECIDE = "decide"
    ACT = "act"
    SECOND_LOOK = "second_look"
    LARGE = "large"
    DONE = "done"


class StopReason(StrEnum):
    FINISHED = "finished"
    STEP_BUDGET = "step_budget"
    TOKEN_BUDGET = "token_budget"
    STALLED = "stalled"
    DEPARTMENT_STORAGE_LIMIT = "department_storage_limit"  # limits.max_department_bytes
    ARCHIVE_STORAGE_LIMIT = "archive_storage_limit"  # storage.max_total_bytes, for all departments
    TIME_LIMIT = "time_limit"  # run.department_minutes
    NO_ACCESSIBLE_SOURCE = "no_accessible_source"


class DepartmentWorkflow:
    def __init__(self, state: AgentState, acquirer: Acquirer, model: RunModel) -> None:
        self.state = state
        self._acquirer = acquirer
        self._model = model
        self._toolbox = Toolbox(state, acquirer)
        self._calls: list[ToolCall] = []
        self._idle_turns = 0
        self._progress = self._toolbox.progress()  # When the last turn ended.
        self._looked_again = False
        self._ending = StopReason.FINISHED
        self.stop_reason: StopReason | None = None

    async def run(self) -> StopReason:
        """Run to completion. Raises LlmError when the model stays unavailable."""
        handlers: dict[Phase, Callable[[], Awaitable[Phase]]] = {
            Phase.REVISIT: self._revisit,
            Phase.SEED: self._seed,
            Phase.DECIDE: self._decide,
            Phase.ACT: self._act,
            Phase.SECOND_LOOK: self._second_look,
            Phase.LARGE: self._large,
        }
        phase = Phase.REVISIT if self.state.mode is Mode.INCREMENTAL else Phase.SEED
        while phase is not Phase.DONE:
            self._acquirer.log.write("phase", phase=phase.value)
            phase = await handlers[phase]()
        assert self.stop_reason is not None
        self._remember(finished=self.stop_reason is StopReason.FINISHED)
        return self.stop_reason

    def _remember(self, finished: bool = False) -> None:
        if self.state.memory:
            self.state.memory.save(self.state, finished)

    def _stop(self, reason: StopReason) -> Phase:
        self.stop_reason = reason
        self._acquirer.log.write("stop", reason=reason.value)
        return Phase.LARGE if self.state.large and not self._limit() else Phase.DONE

    async def _large(self) -> Phase:
        """A few huge files could use up the storage of a department, so they come last."""
        for request in self.state.large:
            await self._acquirer.acquire(replace(request, large=True))
            if full := self._limit():
                return self._stop(full)
        return Phase.DONE

    def _limit(self) -> StopReason | None:
        if full := self._storage_limit():
            return full
        return StopReason.TIME_LIMIT if self.state.out_of_time() else None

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
        to_open: list[LinkRecord] = []
        for url, label in pages:
            # Registration never outlives approval: add_link marks unapproved hosts again.
            link = state.add_link(ParsedLink(url=url, text=label), None, False)
            if link.status in (KNOWN, LATER):
                link.status = NEW
            if link.id not in state.source_ids:
                state.source_ids.append(link.id)
                to_open.append(link)
        seeds = len(state.department.seed_urls)
        for page in state.memory.pages_to_open() if state.memory else []:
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
            if self._limit() or state.pages_used >= state.limits.max_pages or (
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
            return self._stop(self._ending)
        self._idle_turns, self._toolbox.finished = 0, False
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
        return self._stop(reason)

    async def _decide(self) -> Phase:
        state = self.state
        if full := self._limit():  # Another department may have used up the archive.
            return self._stop(full)
        if state.steps_used >= state.limits.max_agent_steps:
            return self._stop(StopReason.STEP_BUDGET)
        counts = Counter(item.status.value for item in self._acquirer.outcomes.values())
        files = Counter(
            entry.classification.category.value for entry in self._acquirer.archive.entries
        )
        observation = state.observation(counts, MAX_OBSERVATION_CHARS, files)
        # Four characters per token is rough, but this only decides whether to start a turn.
        estimate = (len(observation) + _OVERHEAD_CHARS) // 4
        if state.tokens_used + estimate > state.limits.token_budget:
            return self._stop(StopReason.TOKEN_BUDGET)
        state.steps_used += 1
        decision = await self._ask(observation, estimate)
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

        decision = await self._model.decide(observation, failed)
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
            if full := self._limit():
                return self._stop(full)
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
