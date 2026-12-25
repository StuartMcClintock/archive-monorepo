"""Works through a list of agencies and writes proposals. It can approve nothing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from police_archive.agent.turns import Turns
from police_archive.config import ConfigError, Settings
from police_archive.eventlog import EventLog
from police_archive.fetch.retry import Sleep
from police_archive.finder.models import Agency, AgencyList, FinderResults, NotFound, Proposal
from police_archive.finder.session import FinderSession, Lookup, LookupStopped
from police_archive.llm.base import RUN_FATAL, LlmError
from police_archive.llm.session import RunModel
from police_archive.util import atomic_write_json, iso, new_run_id, read_regular

MAX_LIST_BYTES = 5_000_000


def load_agencies(path: Path) -> list[Agency]:
    try:
        text = read_regular(path, MAX_LIST_BYTES)
        return AgencyList.model_validate_json(text).agencies
    except ValidationError as exc:
        problem = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(map(str, problem["loc"]))
        raise ConfigError(f"{path}: {where}: {problem['msg']}") from exc
    except ValueError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc


def tried_before(folder: Path) -> set[str]:
    """ORIs that an earlier run in this folder settled, so that a batch can go on."""
    settled: set[str] = set()
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            settled |= {str(item["ori"]) for item in data["proposals"] + data["not_found"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return settled


async def run_finder(
    settings: Settings,
    agencies: list[Agency],
    lookup: Lookup,
    model: RunModel,
    folder: Path,
    *,
    workers: int = 1,
    sleep: Sleep = asyncio.sleep,
    report: Callable[[Proposal | NotFound], None] = lambda _: None,
) -> tuple[Path, FinderResults]:
    """Up to `workers` agencies at a time. The file is rewritten after each, so nothing is lost."""
    results = FinderResults(run_id=new_run_id(), started_at=iso(), model=model.config.model)
    path = folder / f"{results.run_id}.json"
    log = EventLog(folder / "logs" / f"{results.run_id}.jsonl")
    waiting = iter(agencies)  # Shared, so each agency goes to one worker.

    async def one(agency: Agency) -> None:
        own = log.bind(agency=agency.ori)
        own.write("phase", phase="find", target=agency.ori)
        stopped = None
        try:
            outcome = await _find(settings, agency, lookup, model, own, sleep, results)
        except LookupStopped as exc:
            stopped = str(exc)
        except LlmError as exc:
            if exc.category not in RUN_FATAL and not model.halted:
                own.write("stop", reason=exc.label)
                return  # Not settled, so the next run tries this agency again.
            stopped = (model.halted or exc).label
        else:
            if isinstance(outcome, Proposal):
                results.proposals.append(outcome)
            elif outcome:
                results.not_found.append(outcome)
            if outcome:
                report(outcome)
        if stopped:
            own.write("stop", reason=stopped)
            results.stopped_by = results.stopped_by or stopped
        results.searches = dict(lookup.searches)
        atomic_write_json(path, results.model_dump(mode="json"))

    async def worker() -> None:
        for agency in waiting:
            if results.stopped_by:
                return  # The others finish the agency they are at, as far as they still can.
            await one(agency)

    await asyncio.gather(*(worker() for _ in range(workers)))
    return path, results


async def _find(
    settings: Settings,
    agency: Agency,
    lookup: Lookup,
    model: RunModel,
    log: EventLog,
    sleep: Sleep,
    results: FinderResults,
) -> Proposal | NotFound | None:
    """None if the services failed, which says nothing about the agency."""
    budget = settings.finder
    session = FinderSession(agency, budget, settings.limits, lookup, sleep)
    turns = Turns(session, model, log, budget.max_turns, budget.token_budget)
    try:
        async with asyncio.timeout(budget.timeout_seconds):
            reason = (await turns.run()).value
    except TimeoutError:
        reason = "timeout"
    finally:
        results.tokens += turns.tokens
    log.write("stop", target=agency.ori, reason=reason)
    if session.proposal:
        return session.proposal
    if reason == "timeout" or (session.search_failed and not session.results):
        return None
    return NotFound(ori=agency.ori, reason=session.reason or reason)
