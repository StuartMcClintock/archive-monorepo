"""Gives a random share of the departments another model or effort, within an ordinary run.

Only departments that no model worked on before take part, because what an earlier run found makes
the next one shorter. Chance decides which setting one gets, from its id alone, so a run that is
continued gives the same answer. Once begun, a department keeps its setting, also if the shares
change. `drawn` marks those that took part, and only they may be compared with each other.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from police_archive.llm.contract import LlmConfig, LlmConfigError, check_combination
from police_archive.orchestration.unfinished import RUN


@dataclass(frozen=True)
class Experiment:
    baseline: LlmConfig
    others: tuple[tuple[LlmConfig, float], ...]  # And the share of each.

    def describe(self) -> dict[str, Any]:
        return {"baseline": self.baseline.setting,
                "shares": {llm.setting: share for llm, share in self.others}}

    def draw(self, department: str) -> LlmConfig:
        digest = hashlib.sha256(f"model experiment {department}".encode()).digest()
        left = int.from_bytes(digest[:8], "big") / 2**64
        for llm, share in self.others:
            if left < share:
                return llm
            left -= share
        return self.baseline


@dataclass(frozen=True)
class Assignment:
    llm: LlmConfig
    drawn: bool = False


def parse_setting(text: str, base: LlmConfig) -> LlmConfig:
    """MODEL:EFFORT. Everything else is as in `base`."""
    model, _, effort = text.rpartition(":")
    try:
        llm = LlmConfig.model_validate(base.model_dump() | {"model": model, "effort": effort})
    except ValueError as exc:
        raise LlmConfigError("must be a model ID, a colon and an effort") from exc
    check_combination(llm)
    return llm


def begun(runs: Path) -> dict[str, dict[str, Any]]:
    """How each department that a model ever worked on began the latest time it did.

    Logs are written at once, so this also covers runs that were cut off.
    """
    found: dict[str, dict[str, Any]] = {}
    for run in sorted((path for path in runs.glob("*") if RUN.fullmatch(path.name)), reverse=True):
        for path in (run / "logs").glob("*.jsonl"):
            if path.stem not in found and (start := _start(path)) is not None:
                found[path.stem] = start
    return found


def _start(log: Path) -> dict[str, Any] | None:
    """Its first event, or None if no model answered."""
    first: dict[str, Any] | None = None
    with log.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if first is not None and '"decision"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue  # Cut off while it was written.
            if not isinstance(event, dict):
                continue
            first = event if first is None else first
            if event.get("event") == "decision":
                return first
    return None


def assign(
    experiment: Experiment | None, default: LlmConfig, departments: Iterable[str], runs: Path
) -> dict[str, Assignment]:
    if experiment is None:
        return {item: Assignment(default) for item in departments}
    before = begun(runs)
    known = {llm.setting: llm for llm in (default, *(llm for llm, _ in experiment.others))}

    def one(department: str) -> Assignment:
        start = before.get(department)
        if start is None:
            return Assignment(experiment.draw(department), drawn=True)
        setting = known.get(f"{start.get('model')}:{start.get('effort')}")
        if start.get("drawn") is not True or setting is None:
            return Assignment(default)
        return Assignment(setting, drawn=True)

    return {item: one(item) for item in departments}
