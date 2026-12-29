"""The turn loop of the scout and the finder: observe, ask, act, until done or out of budget."""

from __future__ import annotations

import asyncio
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import Any, Protocol

from police_archive.agent.workflow import MAX_IDLE_TURNS, StopReason
from police_archive.eventlog import EventLog
from police_archive.llm.base import LlmError
from police_archive.llm.session import RunModel

_OVERHEAD_TOKENS = 2_000  # Prompt plus tool definitions, roughly.


class Session(Protocol):
    finished: bool

    def observation(self, turns_left: int, results: list[dict[str, Any]]) -> str: ...

    async def execute(self, name: str, arguments: Any) -> dict[str, Any]: ...

    def progress(self) -> Hashable:
        """Changes only when a turn achieved something new."""


@dataclass
class Turns:
    session: Session
    model: RunModel
    log: EventLog
    max_turns: int
    token_budget: int
    used: int = 0
    tokens: int = 0
    _results: list[dict[str, Any]] = field(default_factory=list)

    async def run(self) -> StopReason:
        """Raises LlmError when the model stays unavailable."""
        idle, before = 0, self.session.progress()
        while True:
            if self.used >= self.max_turns:
                return StopReason.STEP_BUDGET
            observation = self.session.observation(self.max_turns - self.used, self._results)
            # Four characters per token is rough, but this only decides whether to start a turn.
            estimate = len(observation) // 4 + _OVERHEAD_TOKENS
            if self.tokens + estimate > self.token_budget:
                return StopReason.TOKEN_BUDGET
            self.used += 1
            decision = await self.model.decide(observation, self._failed)
            if decision.input_tokens is None or decision.output_tokens is None:
                self.tokens += estimate
            else:
                self.tokens += decision.input_tokens + decision.output_tokens
            self.log.write(
                "decision",
                count=len(decision.calls),
                tokens_in=decision.input_tokens,
                tokens_out=decision.output_tokens,
            )
            self._results = []
            for call in decision.calls:
                result = await self.session.execute(call.name, call.arguments)
                self.log.write(
                    "tool", tool=call.name[:64], target=result.get("target"), code=result["result"]
                )
                self._results.append(result)
                if self.session.finished:
                    return StopReason.FINISHED
                await asyncio.sleep(0)
            if not decision.calls:
                self._results.append({"ok": False, "result": "no tool call received"})
            progress = self.session.progress()  # What this turn showed for the first time counts.
            idle, before = 0 if progress != before else idle + 1, progress
            if idle >= MAX_IDLE_TURNS:
                return StopReason.STALLED

    def _failed(self, error: LlmError, attempt: int) -> None:
        self.tokens += error.tokens
        self.log.write(
            "llm_error", category=error.category.value, code=error.code, attempt=attempt
        )
