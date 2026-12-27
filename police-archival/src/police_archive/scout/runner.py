"""Surveys departments and leaves one map for each. Nothing here changes what may be collected."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

from police_archive.agent.turns import Turns
from police_archive.config import Configuration, Department
from police_archive.eventlog import EventLog
from police_archive.fetch.client import Fetcher
from police_archive.fetch.retry import Sleep
from police_archive.llm.base import LlmError
from police_archive.llm.session import RunModel
from police_archive.orchestration.runner import run_lock
from police_archive.scout.models import DepartmentMap
from police_archive.scout.session import ScoutSession
from police_archive.util import atomic_write_json, iso, new_run_id

MAPS = "maps"  # Below the archive directory, beside US/ and runs/.


def map_path(archive: Path, department_id: str) -> Path:
    return archive / MAPS / f"{department_id}.json"


def already_mapped(archive: Path, department_id: str) -> bool:
    try:
        text = map_path(archive, department_id).read_text(encoding="utf-8")
        return json.loads(text)["status"] in ("mapped", "nothing_found")
    except (OSError, ValueError, KeyError, TypeError):
        return False


async def run_scout(
    configuration: Configuration,
    departments: list[Department],
    fetcher: Fetcher,
    model: RunModel,
    *,
    workers: int | None = None,
    again: bool = False,
    limit: int | None = None,
    sleep: Sleep = asyncio.sleep,
    report: Callable[[DepartmentMap], None] = lambda _: None,
) -> list[DepartmentMap]:
    """Departments that already have a map are skipped, so an interrupted batch can go on."""
    settings = configuration.settings
    archive = settings.storage.archive_dir
    run_id = new_run_id()
    slots = asyncio.Semaphore(min(workers or settings.run.workers, settings.run.max_workers))

    async def one(department: Department) -> DepartmentMap | None:
        async with slots:
            if model.halted:
                return None  # Not looked at. The next run picks it up.
            found = await _survey(configuration, department, fetcher, model, run_id, sleep)
            # A bad day of the website or the model must not replace an earlier useful map.
            if found.status in ("mapped", "nothing_found") or not already_mapped(
                archive, department.id
            ):
                atomic_write_json(map_path(archive, department.id), found.model_dump(mode="json"))
            report(found)
            return found

    with run_lock(settings.storage.staging_dir):
        wanted = [d for d in departments if again or not already_mapped(archive, d.id)][:limit]
        return [found for found in await asyncio.gather(*map(one, wanted)) if found]


async def _survey(
    configuration: Configuration,
    department: Department,
    fetcher: Fetcher,
    model: RunModel,
    run_id: str,
    sleep: Sleep,
) -> DepartmentMap:
    settings = configuration.settings
    budget, limits = settings.scout, configuration.limits_for(department)
    log = EventLog(settings.storage.archive_dir / MAPS / "logs" / f"{department.id}.jsonl")
    log.write("phase", phase="scout", target=run_id)
    session = ScoutSession(
        department, limits, min(budget.max_pages, limits.max_pages), fetcher, sleep
    )
    turns = Turns(session, model, log, budget.max_turns, budget.token_budget)
    status, reason = "failed", "no_accessible_page"
    try:
        model.ensure_available()
        async with asyncio.timeout(budget.timeout_seconds):
            if await session.open_seeds():
                reason = (await turns.run()).value
                status = "finished"
            else:
                status = "no_access"
    except LlmError as exc:
        reason = exc.label
    except TimeoutError:
        reason = "timeout"
    useful = bool(session.findings or session.police_page)
    if status == "finished":
        status = "mapped" if useful or session.outside else "nothing_found"
    elif status == "failed" and useful:
        status = "partial"
    log.write("stop", reason=reason, status=status)
    page = session.police_page
    return DepartmentMap(
        department_id=department.id,
        name=department.name,
        state=department.state,
        run_id=run_id,
        scouted_at=iso(),
        model=model.config.model,
        status=status,
        stop_reason=reason,
        police_page=page.url if page else None,
        police_page_title=page.page.title if page else None,
        documents=list(session.findings.values()),
        outside_hosts=list(session.outside.values()),
        problems=session.problems,
        summary=session.summary,
        pages_opened=len(session.state.pages),
        turns=turns.used,
        tokens=turns.tokens,
    )
