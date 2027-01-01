"""Collects the same departments with several model settings, to see what a stronger one finds.

Each setting starts with an empty archive of its own, in comparisons/ below the real one. Nothing
else reads that folder, so a comparison never changes what is remembered, archived or submitted.
The settings run one after another. Naming one twice shows how much equal runs differ by chance.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from police_archive.config import ConfigError, Configuration, Department, Mode
from police_archive.llm.contract import LlmConfig, LlmConfigError, check_combination
from police_archive.models import Category, Classification, JobStatus
from police_archive.orchestration.job import Dependencies
from police_archive.orchestration.runner import run_collection
from police_archive.storage.memory import stable_url
from police_archive.storage.quarantine import directory_bytes
from police_archive.storage.queue import ADDRESS_ONLY, FILE_NAME, LEFT_OUT_NAME
from police_archive.util import atomic_write_json, atomic_write_text, new_run_id

COMPARISONS = "comparisons"  # Below the archive directory, beside US/ and runs/.
MIN_ROOM = 1_000_000_000
_CATEGORY = {kind.value: kind.category.value for kind in Classification}


@dataclass
class Trial:
    """One setting, and what it found: per department, the kind and label of each address."""

    name: str
    folder: Path
    summary: dict[str, Any] = field(default_factory=dict)
    found: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    def ended(self) -> set[str]:
        """Without those that failed, which says more about the website or the plan limit."""
        return {name for name, item in self.summary["departments"].items()
                if item["status"] != JobStatus.FAILED.value}


def parse_settings(texts: list[str], base: LlmConfig) -> list[LlmConfig]:
    """Each is MODEL:EFFORT. Everything else is as in `base`."""
    if len(texts) < 2:
        raise ConfigError("a comparison needs --compare at least twice")
    settings = []
    for text in texts:
        model, _, effort = text.rpartition(":")
        try:
            llm = LlmConfig.model_validate(base.model_dump() | {"model": model, "effort": effort})
            check_combination(llm)
        except LlmConfigError as exc:
            raise ConfigError(f"--compare {text}: {exc}") from exc
        except ValueError as exc:
            raise ConfigError(
                f"--compare {text}: must be a model ID, a colon and an effort") from exc
        settings.append(llm)
    return settings


def _list(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _found(archive: Path, run_id: str, department: Department) -> dict[str, dict[str, Any]]:
    """Every record the model chose, whether it was saved, noted, still waits or failed."""
    found: dict[str, dict[str, Any]] = {}

    def add(url: str, kind: str | None, label: str | None) -> None:
        if kind in _CATEGORY:
            found[stable_url(url)] = {"url": url, "kind": kind, "label": label}

    folder = archive / "US" / department.state / department.id
    noted = _list(folder / LEFT_OUT_NAME)
    for item in noted.values() if isinstance(noted, dict) else []:
        if item["why"] == ADDRESS_ONLY:
            add(item["url"], item["classification"], item["label"])
    for item in _list(folder / FILE_NAME):
        add(item["url"], item["classification"], item.get("label"))
    result = archive / "runs" / run_id / "department-results" / f"{department.id}.json"
    if result.is_file():
        for item in json.loads(result.read_text(encoding="utf-8"))["resources"]:
            add(item["source_url"], item["classification"], item["label"])
    return found


async def run_comparison(
    configuration: Configuration,
    departments: list[Department],
    mode: Mode,
    trials: list[tuple[LlmConfig, Dependencies]],
    workers: int,
    *,
    no_limits: bool | None = None,
    categories: Collection[Category] | None = None,
    say: Callable[[str], None] = lambda _: None,
) -> tuple[Path, str | None]:
    """The folder with the report, and why model access ended it early, if it did."""
    storage = configuration.settings.storage
    folder = storage.archive_dir / COMPARISONS / new_run_id()
    done: list[Trial] = []
    for number, (llm, dependencies) in enumerate(trials, 1):
        name = f"{number}-{re.sub(r'[^A-Za-z0-9.-]+', '-', llm.model)}-{llm.effort}"
        say(f"setting {number} of {len(trials)}: {llm.model}, effort {llm.effort}")
        # The limit is for everything together, and the new archive only counts itself.
        room = storage.max_total_bytes - directory_bytes(storage.archive_dir)
        if room < MIN_ROOM:
            raise ConfigError("too little of storage.max_total_bytes is left for a comparison")
        trial = Trial(name, folder / name)
        own = storage.model_copy(
            update={"archive_dir": trial.folder, "max_total_bytes": room})
        trial.summary = await run_collection(
            configuration.model_copy(update={
                "settings": configuration.settings.model_copy(update={"storage": own})}),
            departments, mode, dependencies, workers, no_limits=no_limits, categories=categories)
        trial.found = {
            item.id: _found(trial.folder, trial.summary["run_id"], item) for item in departments}
        done.append(trial)
        _write(folder, done, [item.id for item in departments])  # Each time, in case it is cut off.
        if halted := trial.summary["llm"]["halted_by"]:
            return folder, str(halted)
    return folder, None


def _write(folder: Path, trials: list[Trial], departments: list[str]) -> None:
    both = [item for item in departments if all(item in trial.ended() for trial in trials)]
    atomic_write_json(folder / "report.json", {
        "schema_version": 1, "departments": departments, "compared": both,
        "settings": [{"name": trial.name, "summary": trial.summary} for trial in trials]})
    atomic_write_text(folder / "report.md", render(trials, departments, both))
    # Labels come from websites, so they are only here and not in the report.
    atomic_write_text(folder / "differences.jsonl", "".join(
        json.dumps(line, ensure_ascii=True) + "\n" for line in differences(trials, both)))


def differences(trials: list[Trial], departments: list[str]) -> list[dict[str, Any]]:
    """Every address that not all settings chose, or not as the same kind. To be judged by eye."""
    lines = []
    for department in departments:
        for key in sorted({key for trial in trials for key in trial.found[department]}):
            items = {trial.name: trial.found[department].get(key) for trial in trials}
            kinds = {name: item["kind"] if item else None for name, item in items.items()}
            if len(set(kinds.values())) > 1:
                known = next(item for item in items.values() if item)
                lines.append({"department": department, "url": known["url"],
                              "label": known["label"], "kinds": kinds})
    return lines


def _table(head: list[str], rows: list[list[object]]) -> list[str]:
    lines = [head, ["---", *["---:"] * (len(head) - 1)], *rows]
    return ["", *("| " + " | ".join(str(cell) for cell in line) + " |" for line in lines)]


def render(trials: list[Trial], departments: list[str], both: list[str]) -> str:
    """Only numbers and names from the settings, so a terminal can show it."""
    names = [trial.name for trial in trials]
    chosen = [{(item, key): found["kind"] for item in both
               for key, found in trial.found[item].items()} for trial in trials]
    union = {item: {key for trial in trials for key in trial.found[item]} for item in both}

    def share(trial: Trial) -> str:
        parts = [len(trial.found[item]) / len(union[item]) for item in both if union[item]]
        return f"{100 * sum(parts) / len(parts):.0f}%" if parts else "-"

    def used(trial: Trial, name: str) -> int:
        return sum(trial.summary["departments"][item]["usage"].get(name) or 0 for item in both)

    def cost(trial: Trial) -> object:
        value = trial.summary["llm"]["cost"]["api_equivalent_estimate_usd"]
        return "not reported" if value is None else f"${value:.2f}"

    lines = ["# Comparison of model settings", "",
             f"{len(both)} of {len(departments)} departments ended with every setting and are "
             "compared. A record counts if the model chose it, right or wrong."]
    if left := [item for item in departments if item not in both]:
        lines += ["", f"Not compared, because they failed with at least one: {', '.join(left)}"]
    lines += _table(["", *names], [
        ["Records chosen", *map(len, chosen)],
        ["Average share of what any setting chose", *map(share, trials)],
        ["Pages opened", *(used(trial, "pages") for trial in trials)],
        ["Model turns", *(used(trial, "agent_turns") for trial in trials)],
        ["Tokens in", *(f"{used(trial, 'input_tokens'):,}" for trial in trials)],
        ["Tokens out", *(f"{used(trial, 'output_tokens'):,}" for trial in trials)],
        ["Whole run at API prices, estimated", *map(cost, trials)],
        ["Seconds waiting for the model, whole run",
         *(round(trial.summary["llm"]["request_seconds"]) for trial in trials)]])
    lines += ["", "## Records by category"]
    counts = [Counter(_CATEGORY[kind] for kind in item.values()) for item in chosen]
    lines += _table(["Category", *names], [
        [category.value, *(count[category.value] for count in counts)] for category in Category])
    lines += ["", "## Chosen by the setting of the row, not by that of the column",
              "", "Two equal settings also differ. Only a clearly larger number means something."]
    lines += _table(["", *names], [
        [name, *("-" if a is b else len(a.keys() - b.keys()) for b in chosen)]
        for name, a in zip(names, chosen, strict=True)])
    lines += ["", "## Same record, other kind"]
    lines += _table(["", *names], [
        [name, *("-" if a is b else sum(a[key] != b[key] for key in a.keys() & b.keys())
                 for b in chosen)]
        for name, a in zip(names, chosen, strict=True)])
    lines += ["", "## Records by department"]
    lines += _table(["Department", *names], [
        [item, *(f"{len(trial.found[item])} ({trial.summary['departments'][item]['stop_reason']})"
                 if item in trial.summary["departments"] else "-" for trial in trials)]
        for item in departments])
    return "\n".join(lines) + "\n"
