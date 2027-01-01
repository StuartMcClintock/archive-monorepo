"""Runs departments through a bounded local worker pool and writes the run summary."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from collections import Counter
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from police_archive.config import Configuration, Department, Mode
from police_archive.models import Category, OutcomeStatus
from police_archive.orchestration.experiment import Experiment, assign
from police_archive.orchestration.job import Dependencies, JobContext, JobReport, run_department
from police_archive.orchestration.slots import Place, Slots
from police_archive.storage.index import ArchiveIndex
from police_archive.storage.quarantine import ByteBudget, Quarantine, directory_bytes
from police_archive.util import (
    COLLECTING_NAME,
    atomic_write_json,
    atomic_write_text,
    iso,
    new_run_id,
)

INDEX_NAME = "archive-index.sqlite"
MAX_GAPS = 100  # Of one department, in the summary.


class RunLockedError(Exception):
    """Another run is using this archive."""


@contextmanager
def run_lock(staging_dir: Path) -> Iterator[None]:
    """One run at a time per archive. The kernel releases the lock if the process dies.

    The lock lives in jobs/ because that is a collector-writable volume in the container layout;
    staging itself is part of the read-only root filesystem there.
    """
    directory = staging_dir / "jobs"
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RunLockedError("another collection run holds the archive lock") from exc
        yield
    finally:
        os.close(descriptor)


@contextmanager
def shown_as_collecting(root: Path) -> Iterator[None]:
    """Lets a job that can only read the archive see that a collection is running. Shared, so that
    its look can never refuse a run. The kernel releases this too if the process dies."""
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(root / COLLECTING_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


async def run_collection(
    configuration: Configuration,
    departments: list[Department],
    mode: Mode,
    dependencies: Dependencies,
    workers: int | None = None,
    run_id: str | None = None,
    no_limits: bool | None = None,
    categories: Collection[Category] | None = None,
    experiment: Experiment | None = None,
) -> dict[str, Any]:
    """Collect every department and return the run summary."""
    settings = configuration.settings
    no_limits = settings.run.no_limits if no_limits is None else no_limits
    chosen = set(settings.run.categories if categories is None else categories)
    wanted = tuple(category for category in Category if category in chosen)
    count = workers if workers is not None else settings.run.workers
    if not 1 <= count <= settings.run.max_workers:
        raise ValueError(f"workers must be between 1 and {settings.run.max_workers}")
    storage = settings.storage
    run_id = run_id or new_run_id()
    with run_lock(storage.staging_dir):
        quarantine = Quarantine(storage.quarantine_dir)
        quarantine.discard_interrupted()
        root = storage.archive_dir
        run_dir = root / "runs" / run_id
        run_dir.mkdir(parents=True)
        used = directory_bytes(root) + directory_bytes(storage.quarantine_dir)
        started = iso()
        default = dependencies.model.config
        assignments = assign(
            experiment, default, [department.id for department in departments], root / "runs")
        header = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": mode.value,
            "workers": count,
            "no_limits": no_limits,
            "exploring_minutes": settings.run.exploring_minutes,
            "categories": [category.value for category in wanted],
            "started_at": started,
            "requested_model": default.model,  # Here too, because a run can be cut off.
            "effort": default.effort,
            "experiment": experiment.describe() if experiment else None,
            "departments_requested": [department.id for department in departments],
        }
        # Stays in place if the process dies, so status can report an unfinished run.
        atomic_write_json(run_dir / "summary.json", header | {"status": "running"})
        index = ArchiveIndex(root / INDEX_NAME)
        try:
            context = JobContext(
                configuration=configuration,
                dependencies=dependencies,
                mode=mode,
                run_id=run_id,
                archive_root=root,
                run_dir=run_dir,
                index=index,
                quarantine=quarantine,
                storage=ByteBudget(storage.max_total_bytes, used),
                no_limits=no_limits,
                categories=wanted,
                assignments=assignments,
            )
            with shown_as_collecting(root):
                reports = await _run_pool(context, departments, count)
        finally:
            index.close()
        summary = header | _summarize(reports) | {
            "browser": _browser_waits(run_dir / "logs"), "llm": dependencies.model.report()
        }
        atomic_write_text(run_dir / "summary.md", render_markdown(summary))
        atomic_write_json(run_dir / "summary.json", summary)
        return summary


async def _run_pool(
    context: JobContext, departments: list[Department], workers: int
) -> dict[str, dict[str, Any]]:
    """What the summary says of each department. The whole result is in its own file, and would fill
    the memory when thousands of departments wait for the end of a run."""
    slots = Slots(workers)

    async def guarded(department: Department) -> tuple[str, dict[str, Any]]:
        # With work limits, the time limit of a department goes on while it waits to come back.
        async with Place(slots, may_leave=context.no_limits) as place:
            try:
                return department.id, _brief(await run_department(context, department, place))
            except Exception as exc:  # Setup or finalization failed, for example a bad manifest.
                return department.id, _brief(type(exc).__name__)

    return dict(await asyncio.gather(*(guarded(department) for department in departments)))


def _brief(report: JobReport | str) -> dict[str, Any]:
    if isinstance(report, str):
        return {
            "status": "failed",
            "stop_reason": "finalization_error",
            "error": report,
            "counts": {},
            "observed_periods": [],
            "coverage_by_category": {},
            "coverage_status": "unknown",
            "known_gaps": ["the department job did not finalize"],
            "pending_domains": [],
            "handoff": None,
        }
    found = report.result.model_dump(
        mode="json",
        include={
            "status", "stop_reason", "error", "counts", "observed_periods",
            "coverage_by_category",
            "coverage_status", "known_gaps", "pending_domains", "usage", "llm",
        },
    )
    # A few departments have hundreds of gaps, which are also in the result file.
    gaps = found["known_gaps"]
    if len(gaps) > MAX_GAPS:  # Single files come first, and what they add up to last.
        rest = f"and {len(gaps) - MAX_GAPS} more in the department result file"
        gaps[MAX_GAPS // 2 : -MAX_GAPS // 2] = [rest]
    return found | {"handoff": report.handoff, "handoff_error": report.handoff_error}


def _summarize(departments: dict[str, dict[str, Any]]) -> dict[str, Any]:
    totals: Counter[str] = Counter()
    for found in departments.values():
        totals.update(found["counts"])
    return {
        "status": "finished",
        "finished_at": iso(),
        "totals": {
            name: totals.get(name, 0)
            for name in ("relevant_discovered", *(item.value for item in OutcomeStatus),
                         "addresses_noted")
        },
        "departments": departments,
    }


def _browser_waits(logs: Path) -> dict[str, Any]:
    """Whether the browser kept up with the workers: how long pages waited for a free tab.

    A page that waited too long fails as a timeout, and then only counts there.
    """
    waits: list[float] = []
    timeouts = 0
    for path in logs.glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event["event"] == "page" and "waited" in event:
                waits.append(event["waited"])
            timeouts += event["event"] == "resource" and event.get("code") == "timeout"
    waits.sort()
    return {
        "pages": len(waits),
        "median_wait_seconds": waits[len(waits) // 2] if waits else None,
        "wait_seconds_of_19_in_20": waits[len(waits) * 19 // 20] if waits else None,
        "longest_wait_seconds": waits[-1] if waits else None,
        "timeouts": timeouts,
    }


def _escape(text: object) -> str:
    """Labels come from websites: keep them from forming links, images or HTML in a viewer."""
    escaped = str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for char in "\\`*_[]()!|":
        escaped = escaped.replace(char, "\\" + char)
    return escaped


def _render_llm(llm: dict[str, Any]) -> list[str]:
    def shown(value: object) -> str:
        return "not reported" if value is None else str(value)

    usage = {name: item["reported_total"] for name, item in llm["usage"].items()}
    actual = ", ".join(_escape(name) for name in llm["actual_models"]) or "none"
    estimate = llm["cost"]["api_equivalent_estimate_usd"]
    lines = [
        "",
        "## Model",
        "",
        f"- Provider and backend: {llm['provider']}, {llm['backend']}",
        f"- Requested model: {_escape(llm['requested_model'])}; actual: {actual}",
        f"- Reasoning effort: {llm['effort']}",
        f"- Requests: {llm['requests']} ({llm['successful_requests']} successful, "
        f"{llm['failed_requests']} failed, {llm['retries']} retries) in "
        f"{llm['request_seconds']} seconds",
        f"- Tokens: {shown(usage['input_tokens'])} input "
        f"({shown(usage['cached_input_tokens'])} cached), "
        f"{shown(usage['output_tokens'])} output "
        f"({shown(usage['reasoning_tokens'])} reasoning)",
        f"- Billing: {llm['cost']['billing'].replace('_', ' ')}; actual charge not reported",
    ]
    if estimate is not None:
        lines.append(f"- The same tokens at API prices, as estimated by the CLI: ${estimate}")
    if len(llm["by_setting"]) > 1:
        lines += [f"- Answers of {_escape(name)}: {own['answers']}"
                  for name, own in sorted(llm["by_setting"].items())]
    lines += [f"- Not used to the end, {_escape(name)}: {_escape(why)}"
              for name, why in llm["dropped_settings"].items()]
    if llm["halted_by"]:
        lines.append(f"- Model access stopped for the whole run: {llm['halted_by']}")
    return lines


def render_markdown(summary: dict[str, Any]) -> str:
    lines = [
        f"# Collection run {summary['run_id']}",
        "",
        f"- Mode: {summary['mode']}",
        f"- Categories: {', '.join(summary['categories'])}",
        f"- Work limits: {'off' if summary['no_limits'] else 'on'}",
        f"- Started: {summary['started_at']}",
        f"- Finished: {summary['finished_at']}",
        "",
        "Coverage is reported as observed. It is never a claim that an agency's records are "
        "complete.",
        "",
        "| Outcome | Count |",
        "| --- | ---: |",
    ]
    lines += [f"| {name.replace('_', ' ')} | {n} |" for name, n in summary["totals"].items()]
    browser = summary["browser"]
    if browser["pages"]:
        lines += [
            "",
            f"- Waiting for a free browser tab, {browser['pages']} pages: half at most "
            f"{browser['median_wait_seconds']} s, 19 of 20 at most "
            f"{browser['wait_seconds_of_19_in_20']} s, longest {browser['longest_wait_seconds']} s",
            f"- Pages and files that failed as a timeout: {browser['timeouts']}",
        ]
    lines += _render_llm(summary["llm"])
    for department_id, item in summary["departments"].items():
        lines += ["", f"## {department_id}", "", f"- Status: {item['status']}"]
        lines.append(f"- Stopped because: {item['stop_reason']}")
        if item.get("error"):
            lines.append(f"- Error: {_escape(item['error'])}")
        shown = [f"{n} {name.replace('_', ' ')}" for name, n in item["counts"].items() if n]
        lines.append(f"- Resources: {', '.join(shown) or 'none'}")
        periods = [f"{span['start']} to {span['end']}" for span in item["observed_periods"]]
        lines.append(f"- Observed coverage of calls: {'; '.join(periods) or 'unknown'}")
        for name, held in item["coverage_by_category"].items():
            dates = f"{held['first']} to {held['last']}" if held["first"] else "no known dates"
            undated = f", {held['undated']} without a date" if held["undated"] else ""
            lines.append(f"- In the archive, {name}: {held['files']} file(s), {dates}{undated}")
        lines.append(f"- Handoff: {item['handoff'] or 'not ready'}")
        for title, values in (
            ("Known gaps", [_escape(gap) for gap in item["known_gaps"]]),
            (
                "Domains awaiting manual approval",
                [
                    f"{pending['host']} (seen on {_escape(pending['found_on'])})"
                    for pending in item["pending_domains"]
                ],
            ),
        ):
            if values:
                lines += ["", f"{title}:", ""]
                lines += [f"- {value}" for value in values[:50]]
                if len(values) > 50:
                    lines.append(f"- and {len(values) - 50} more in the department result file")
    return "\n".join(lines) + "\n"
