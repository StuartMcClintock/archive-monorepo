"""Compares the settings that chance gave to departments, from what the runs left on disk.

It only reads the archive, and writes a new folder in model-reports/. So it can also be used while
a collection is running, and then covers the departments that have ended.
"""

from __future__ import annotations

import csv
import io
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from police_archive.config import ConfigError
from police_archive.models import Category, Classification
from police_archive.orchestration.compare import table
from police_archive.orchestration.experiment import begun
from police_archive.orchestration.unfinished import RUN
from police_archive.storage.memory import stable_url
from police_archive.storage.queue import ADDRESS_ONLY, FILE_NAME, LEFT_OUT_NAME
from police_archive.util import atomic_write_json, atomic_write_text, new_run_id

REPORTS = "model-reports"  # Below the archive directory, beside US/ and runs/.
FEW = 30  # Departments. Below this, an interval says little.
_CATEGORY = {kind.value: kind.category.value for kind in Classification}


@dataclass
class Worked:
    """All that one department's setting did, in one run or in several that went on with it."""

    department: str
    setting: str
    model: str
    mixed: bool = False  # Another setting answered some of its questions.
    reason: str = ""  # Why it ended, the latest time.
    usage: Counter[str] = field(default_factory=Counter)
    cost: float | None = None
    records: dict[str, dict[str, Any]] = field(default_factory=dict)


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _results(runs: Path) -> Iterator[dict[str, Any]]:
    """Of the runs with an experiment, oldest first."""
    for run in sorted(path for path in runs.glob("*") if RUN.fullmatch(path.name)):
        summary = _json(run / "summary.json")
        if isinstance(summary, dict) and summary.get("experiment"):
            for path in sorted((run / "department-results").glob("*.json")):
                if isinstance(result := _json(path), dict):
                    yield result


def _add(worked: Worked, url: str, kind: str | None, label: str | None) -> None:
    if kind in _CATEGORY:
        worked.records[stable_url(url)] = {"url": url, "kind": kind, "label": label}


def gather(archive: Path) -> tuple[list[Worked], int]:
    """The departments that can be compared, and how many that took part cannot."""
    found: dict[str, Worked] = {}
    for result in _results(archive / "runs"):
        llm, name = result.get("llm") or {}, result["department_id"]
        if not llm.get("drawn") or not llm["answers"]:
            continue
        setting = f"{llm['model']}:{llm['effort']}"
        worked = found.setdefault(name, Worked(name, setting, llm["model"]))
        worked.mixed |= worked.setting != setting or set(llm["answers"]) != {setting}
        worked.reason = result["stop_reason"]
        worked.usage.update({key: value or 0 for key, value in result["usage"].items()})
        cost = llm.get("api_equivalent_estimate_usd")
        worked.cost = worked.cost if cost is None else (worked.cost or 0) + cost
        for item in result["resources"]:
            _add(worked, item["source_url"], item["classification"], item["label"])
    latest = begun(archive / "runs")
    good = [
        worked for worked in found.values()
        if not worked.mixed and latest.get(worked.department, {}).get("drawn") is True]
    for worked in good:
        for folder in archive.glob(f"US/*/{worked.department}"):
            noted = (_json(folder / LEFT_OUT_NAME) or {}).get("files", {})
            for item in noted.values():
                if item["why"] == ADDRESS_ONLY:
                    _add(worked, item["url"], item["classification"], item["label"])
            for item in (_json(folder / FILE_NAME) or {}).get("files", []):
                _add(worked, item["url"], item["classification"], item.get("label"))
    return good, len(found) - len(good)


def against(own: list[int], baseline: list[int]) -> tuple[float, float, float] | None:
    """How many times as many records a typical department has, and the 95% interval.

    A few departments have thousands, so the averages themselves would mostly compare chance.
    Hence the logarithm, with 1 added because many have none.
    """
    if len(own) < 2 or len(baseline) < 2:
        return None
    a, b = ([math.log1p(value) for value in values] for values in (own, baseline))
    middle = statistics.fmean(a) - statistics.fmean(b)
    error = math.sqrt(statistics.variance(a) / len(a) + statistics.variance(b) / len(b))
    return (math.exp(middle), math.exp(middle - 1.96 * error), math.exp(middle + 1.96 * error))


def _groups(worked: list[Worked], baseline: str) -> dict[str, list[Worked]]:
    groups: dict[str, list[Worked]] = defaultdict(list)
    for item in worked:
        groups[item.setting].append(item)
    order = sorted(groups, key=lambda name: (name != baseline, name))
    return {name: groups[name] for name in order}


def render(groups: dict[str, list[Worked]], baseline: str, left_out: int) -> str:
    """Only numbers and names from the settings, so a terminal can show it."""
    def each(make: Any) -> list[object]:
        return [make(items) for items in groups.values()]

    def mean(key: str) -> list[object]:
        return each(lambda items: f"{statistics.fmean(i.usage[key] for i in items):,.1f}")

    def cost(items: list[Worked]) -> float | None:
        known = [item.cost for item in items if item.cost is not None]
        return statistics.fmean(known) if known else None

    def dollars(items: list[Worked]) -> str:
        value = cost(items)
        return "not reported" if value is None else f"${value:.3f}"

    def per_hundred(items: list[Worked]) -> str:
        value, records = cost(items), statistics.fmean(len(item.records) for item in items)
        return "-" if value is None or not records else f"${100 * value / records:.3f}"

    def compared(items: list[Worked]) -> str:
        if items[0].setting == baseline:
            return "1"
        result = against([len(item.records) for item in items],
                         [len(item.records) for item in groups.get(baseline, [])])
        return "-" if result is None else "{:.2f} ({:.2f} to {:.2f})".format(*result)

    def share(of: Any) -> list[object]:
        return each(lambda items: f"{100 * sum(map(of, items)) / len(items):.0f}%")

    names = list(groups)
    lines = [
        "# Model experiment", "",
        "Departments that had never been worked on, each with a setting that chance chose. A "
        "record counts if the model chose it, right or wrong: judge that with sample.csv.", "",
        f"Left out, because another setting also worked on them: {left_out}. Departments that "
        "are still being worked on are missing, and those tend to be the large ones."]
    small = [name for name, items in groups.items() if len(items) < FEW]
    if small:
        lines += ["", f"Too few departments to conclude anything: {', '.join(small)}"]
    lines += table(["", *names], [
        ["Departments", *each(len)],
        [f"Records, times {baseline} (95% interval)", *each(compared)],
        ["Records, median", *each(lambda items: round(
            statistics.median(len(item.records) for item in items)))],
        ["Records, average", *each(
            lambda items: f"{statistics.fmean(len(item.records) for item in items):,.1f}")],
        ["Without any record", *share(lambda item: not item.records)],
        ["Finished", *share(lambda item: item.reason == "finished")],
        ["Stalled", *share(lambda item: item.reason == "stalled")],
        ["Model turns, average", *mean("agent_turns")],
        ["Pages opened, average", *mean("pages")],
        ["Tokens in, average", *mean("input_tokens")],
        ["Tokens out, average", *mean("output_tokens")],
        ["Cost at API prices, average", *each(dollars)],
        ["Cost at API prices per 100 records", *each(per_hundred)]])
    lines += ["", "An interval that includes 1.00 can be chance. \"Times\" is for a typical "
              "department, and the average is mostly about the few largest."]
    lines += ["", "## Departments with at least one record of a category"]
    lines += table(["Category", *names], [
        [category.value, *share(lambda item, wanted=category.value: any(
            _CATEGORY[found["kind"]] == wanted for found in item.records.values()))]
        for category in Category])
    return "\n".join(lines) + "\n"


def _cell(text: object) -> str:
    """Labels come from websites. A spreadsheet must not take one for a formula."""
    value = " ".join(str(text or "").split())
    return f"'{value}" if value[:1] in "=+-@" and value else value


def csv_text(rows: list[list[object]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows([[_cell(cell) for cell in row] for row in rows])
    return out.getvalue()


def sample(
    groups: dict[str, list[Worked]], size: int, choose: random.Random
) -> tuple[list[list[object]], list[list[object]]]:
    """One record each of `size` departments per setting, mixed. And which number is whose."""
    picked = []
    for name, items in groups.items():
        able = [item for item in items if item.records]
        for item in choose.sample(able, min(size, len(able))):
            picked.append((name, item, item.records[choose.choice(sorted(item.records))]))
    choose.shuffle(picked)
    rows: list[list[object]] = [["number", "department", "kind", "label", "url", "right (y/n)"]]
    key: list[list[object]] = [["number", "setting"]]
    for number, (name, item, record) in enumerate(picked, 1):
        rows.append([number, item.department, record["kind"], record["label"], record["url"], ""])
        key.append([number, name])
    return rows, key


def write_report(
    archive: Path, baseline: str, size: int, choose: random.Random | None = None
) -> tuple[Path, str]:
    worked, left_out = gather(archive)
    if not worked:
        raise ConfigError("no department of a model experiment has ended yet")
    groups = _groups(worked, baseline)
    text = render(groups, baseline, left_out)
    rows, key = sample(groups, size, choose or random.Random())
    folder = archive / REPORTS / new_run_id()
    atomic_write_text(folder / "report.md", text)
    atomic_write_text(folder / "sample.csv", csv_text(rows))
    atomic_write_text(folder / "sample-key.csv", csv_text(key))
    atomic_write_json(folder / "departments.json", [
        {"department": item.department, "setting": item.setting, "reason": item.reason,
         "records": len(item.records), "usage": dict(item.usage), "cost": item.cost}
        for item in worked])
    return folder, text
