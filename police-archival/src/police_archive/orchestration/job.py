"""One department, start to finish: isolated state, budgets, timeout, result and handoff."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from pathlib import Path

from police_archive.agent.state import HAS_MINUTES, LEFT_OUT, AgentState
from police_archive.agent.workflow import DepartmentWorkflow, StopReason
from police_archive.config import Configuration, Department, Mode, without_work_limits
from police_archive.documents.scanner import Scanner
from police_archive.eventlog import EventLog
from police_archive.fetch.client import Fetcher
from police_archive.fetch.retry import Sleep
from police_archive.llm.base import LlmError
from police_archive.llm.session import DepartmentModel, RunModel
from police_archive.models import (
    Category,
    Classification,
    DepartmentResult,
    JobStatus,
    ModelUse,
    OutcomeStatus,
)
from police_archive.network.site_rules import SiteRules
from police_archive.orchestration.acquire import Acquirer
from police_archive.orchestration.experiment import Assignment
from police_archive.orchestration.slots import Place
from police_archive.processing.client import Extractor
from police_archive.storage.archive import DepartmentArchive, uncovered_between
from police_archive.storage.handoff import (
    ELIGIBLE,
    HandoffError,
    previously_handed_off,
    write_handoff,
)
from police_archive.storage.index import ArchiveIndex
from police_archive.storage.memory import Memory
from police_archive.storage.quarantine import ByteBudget, Quarantine
from police_archive.storage.queue import AddressList, DownloadQueue
from police_archive.util import atomic_write_json, atomic_write_text, iso

_LIMITS = {
    StopReason.DEPARTMENT_STORAGE_LIMIT.value: (
        "this department reached limits.max_department_bytes, which starts again in the next run"
    ),
    StopReason.ARCHIVE_STORAGE_LIMIT.value: "the archive reached storage.max_total_bytes",
    StopReason.TIME_LIMIT.value: (
        "exploring took all of run.exploring_minutes, and the next run continues"
    ),
}
_SUCCESS = frozenset({OutcomeStatus.COLLECTED, OutcomeStatus.UNCHANGED})
_KEPT = frozenset({"archived", *(item.value for item in _SUCCESS)})  # Of a link.


@dataclass(frozen=True)
class Dependencies:
    """Everything with side effects, injected so tests never touch a network."""

    fetcher: Fetcher
    model: RunModel
    scanner: Scanner
    extractor: Extractor
    sleep: Sleep = asyncio.sleep


@dataclass(frozen=True)
class JobContext:
    configuration: Configuration
    dependencies: Dependencies
    mode: Mode
    run_id: str
    archive_root: Path
    run_dir: Path
    index: ArchiveIndex
    quarantine: Quarantine
    storage: ByteBudget
    no_limits: bool = False
    categories: tuple[Category, ...] = tuple(Category)
    assignments: Mapping[str, Assignment] = field(default_factory=dict)

    @cached_property
    def rules(self) -> dict[str, SiteRules]:
        return self.configuration.site_rules()


@dataclass(frozen=True)
class JobReport:
    result: DepartmentResult
    handoff: str | None  # Archive-relative path, or None when not eligible or not written.
    handoff_error: str | None = None


async def run_department(
    context: JobContext, department: Department, place: Place | None = None
) -> JobReport:
    started = iso()
    limits = context.configuration.limits_for(department)
    if context.no_limits:
        ceiling = context.configuration.settings.run.token_ceiling
        limits = without_work_limits(limits, ceiling)
    log = EventLog(context.run_dir / "logs" / f"{department.id}.jsonl")
    dependencies = context.dependencies
    default = dependencies.model.config
    assignment = context.assignments.get(department.id) or Assignment(default)
    if assignment.llm.setting in dependencies.model.dropped:
        assignment = Assignment(default)  # It no longer is what chance chose.
    model = dependencies.model.for_department(assignment.llm)
    log.write("job_started", status=context.mode.value, model=assignment.llm.model,
              effort=assignment.llm.effort, drawn=assignment.drawn or None)
    archive = DepartmentArchive(context.archive_root, department, context.index)
    acquirer = Acquirer(
        department=department,
        limits=limits,
        run_id=context.run_id,
        fetcher=dependencies.fetcher,
        scanner=dependencies.scanner,
        extractor=dependencies.extractor,
        archive=archive,
        quarantine=context.quarantine,
        budget=ByteBudget(limits.max_department_bytes, parent=context.storage),
        log=log,
        sleep=dependencies.sleep,
    )
    run = context.configuration.settings.run
    kinds = frozenset(
        kind for kind in Classification
        if kind.category in context.categories and kind not in run.leave_out
    )
    rules = context.rules[department.id]
    memory = Memory(archive.directory, run.second_looks, kinds, date.today())
    queue = DownloadQueue(archive.directory, archive.sources.documents)
    if memory.damaged:
        log.write("memory_unreadable")
    if queue.damaged:
        log.write("queue_unreadable")
    state = AgentState(
        department, limits, context.mode, context.categories,
        kinds=kinds, rules=rules, linked_from={
            waiting.host: waiting.found_on
            for waiting in archive.sources.pending_domains.values()
            if waiting.found_on and rules.service_of(waiting.host)
            and rules.opens(waiting.host, waiting.found_on)
        },
        memory=memory, queue=queue, addresses=AddressList(archive.directory),
        address_only=kinds & frozenset(run.address_only),
        agendas_after_days=run.agendas_without_minutes_after_days,
        seconds=run.exploring_minutes * 60 if run.exploring_minutes else None,
    )
    error: str | None = None
    try:
        async with asyncio.timeout(limits.agent_timeout_seconds) as timeout:
            state.on_pause = lambda seconds: timeout.reschedule((timeout.when() or 0) + seconds)
            stop = await DepartmentWorkflow(state, acquirer, model, place).run()
        reason = stop.value
        if stop is StopReason.NO_ACCESSIBLE_SOURCE:
            error = "no starting page or dataset could be opened"
    except TimeoutError:
        reason, error = "timeout", "department time limit reached"
    except LlmError as exc:
        reason, error = "llm_error", exc.label
    except Exception as exc:  # One department must never take down the others.
        reason, error = "internal_error", type(exc).__name__
    for link in state.links.values():
        if link.status in (LEFT_OUT, HAS_MINUTES):
            page = state.pages.get(link.page_id or "")
            state.addresses.note(
                link.url, link.status, link.kind, link.link,
                next(iter(state.days_of(link)), None), page.url if page else None)
        elif link.status in _KEPT:
            state.addresses.discard(link.url)
    state.addresses.save()
    log.write("left_out", count=len(state.addresses))
    if error:
        log.write("job_error", reason=reason, code=error)

    result = _build_result(
        context, archive, acquirer, state, started, reason, error, _use(assignment, model))
    return _finalize(context, archive, result, log)


def _use(assignment: Assignment, model: DepartmentModel) -> ModelUse:
    cost = model.estimated_cost
    return ModelUse(
        model=assignment.llm.model, effort=assignment.llm.effort, drawn=assignment.drawn,
        answers=dict(model.answers), actual_models=dict(model.actual),
        api_equivalent_estimate_usd=None if cost is None else round(cost, 6))


def _build_result(
    context: JobContext,
    archive: DepartmentArchive,
    acquirer: Acquirer,
    state: AgentState,
    started: str,
    reason: str,
    error: str | None,
    llm: ModelUse,
) -> DepartmentResult:
    outcomes = list(acquirer.outcomes.values())
    counts = Counter(outcome.status.value for outcome in outcomes)
    missed = state.likely_missed()
    reported = state.tokens_in + state.tokens_out > 0 or state.turns_without_usage == 0
    gaps = [
        f"{outcome.status.value} ({outcome.code}): {outcome.label or 'unlabelled'} "
        f"<{outcome.source_url}>"
        for outcome in outcomes
        if outcome.status not in _SUCCESS
    ]
    if missed:
        gaps.append(f"{len(missed)} link(s) that look like wanted records were seen, not collected")
    unread = [item for item in state.memory.gaps() if item[1] not in acquirer.outcomes] \
        if state.memory else []
    gaps += [f"{why} (seen in an earlier run): <{url}>" for why, url in unread]
    if waiting := state.queue.waiting(state.kinds).total():
        gaps.append(f"{waiting} file(s) wait in the download queue for the next run")
    pending_domains = sorted(
        (
            pending
            for pending in archive.sources.pending_domains.values()
            if not context.rules[archive.department.id].opens(pending.host, pending.found_on)
        ),
        key=lambda pending: pending.host,
    )
    if reason not in (StopReason.FINISHED.value,):
        gaps.append(f"collection stopped early: {_LIMITS.get(reason, reason)}")
    periods = archive.observed_periods()
    gaps += [
        f"no archived call record is dated within {span.start} to {span.end}; "
        "cause not established"
        for span in uncovered_between(periods)
    ]
    gaps += [
        f"no archived record of {category.value} is dated within {span.start} to {span.end}; "
        "cause not established"
        for category, span in archive.long_silences()
        if any(kind.category is category for kind in state.kinds - state.address_only)
    ]
    by_category = archive.coverage_by_category()
    if error:
        status = JobStatus.FAILED
    elif (
        reason != StopReason.FINISHED.value or missed or unread or waiting
        or pending_domains
        or counts.keys() - {item.value for item in _SUCCESS}
    ):
        status = JobStatus.COMPLETED_WITH_GAPS
    else:
        status = JobStatus.COMPLETED
    return DepartmentResult(
        run_id=context.run_id,
        department_id=archive.department.id,
        mode=context.mode.value,
        status=status,
        started_at=started,
        finished_at=iso(),
        stop_reason=reason,
        error=error,
        counts={"relevant_discovered": len(outcomes) + len(missed)}
        | {item.value: counts.get(item.value, 0) for item in OutcomeStatus}
        | {"addresses_noted": state.addresses.added},
        observed_periods=periods,
        coverage_by_category=by_category,
        coverage_status=(
            "partial" if any(item.first for item in by_category.values()) else "unknown"
        ),
        known_gaps=gaps,
        resources=outcomes,
        pending_domains=pending_domains,
        usage={
            "pages": state.pages_used,
            "files": state.files_used,
            "agent_turns": state.steps_used,
            # Null when no response reported usage. Unreported is not zero.
            "input_tokens": state.tokens_in if reported else None,
            "output_tokens": state.tokens_out if reported else None,
            "agent_turns_without_token_usage": state.turns_without_usage,
        },
        llm=llm,
    )


def _finalize(
    context: JobContext, archive: DepartmentArchive, result: DepartmentResult, log: EventLog
) -> JobReport:
    """Metadata first, then the immutable run files, and the handoff marker strictly last."""
    archive.write_metadata()
    results_dir = context.run_dir / "department-results"
    result_path = results_dir / f"{result.department_id}.json"
    manifest_path = results_dir / f"{result.department_id}.manifest.jsonl"
    done = previously_handed_off_or_empty(context.archive_root, result.department_id)
    pending = [entry for entry in archive.entries if entry.original_path not in done]
    atomic_write_text(
        manifest_path, "".join(entry.model_dump_json() + "\n" for entry in pending)
    )
    atomic_write_json(result_path, result.model_dump(mode="json"))
    context.index.add_result(result)

    handoff = failure = None
    if result.status in ELIGIBLE:
        try:
            path = write_handoff(
                context.archive_root,
                archive.relative,
                result,
                archive.entries,
                [
                    item.relative_to(context.archive_root).as_posix()
                    for item in (result_path, manifest_path)
                ],
            )
            handoff = path.relative_to(context.archive_root).as_posix()
        except HandoffError as exc:
            failure = str(exc)
            log.write("handoff_refused", code="verification_failed")
    log.write("job_finished", status=result.status.value, reason=result.stop_reason)
    return JobReport(result, handoff, failure)


def previously_handed_off_or_empty(root: Path, department_id: str) -> set[str]:
    try:
        return previously_handed_off(root, department_id)
    except HandoffError:
        return set()  # write_handoff reports the unreadable file as an error.
