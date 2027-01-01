"""Run-wide model access: one concurrency limit, one retry policy, one set of totals."""

from __future__ import annotations

import asyncio
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from police_archive.llm.base import (
    QUOTA_CATEGORIES,
    RUN_FATAL,
    Decision,
    DecisionModel,
    ErrorCategory,
    LlmError,
)
from police_archive.llm.contract import CONTRACT_VERSION, LlmConfig

MAX_BACKOFF_SECONDS = 60.0
# These can be about one model only, such as a limit that a plan has for Opus alone.
_OF_ONE_MODEL = frozenset({
    ErrorCategory.SUBSCRIPTION_EXHAUSTED,
    ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT,
    ErrorCategory.INVALID_CONFIGURATION,
})
PAUSE_MARGIN_SECONDS = 60.0  # The clocks may differ a little.
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


class ModelPaused(Exception):
    """The plan limit was reached, and the caller has work that needs no model until it resets."""


class DepartmentModel:
    """The run's model as one department uses it: with its own setting, and a count of who
    answered. Nobody else counts per department, and a run that is cut off keeps this."""

    def __init__(self, run: RunModel, llm: LlmConfig) -> None:
        self._run = run
        self._llm = llm
        self.answers: Counter[str] = Counter()  # By the setting that was asked for.
        self.actual: Counter[str] = Counter()  # By the model that the provider reported.
        self.estimated_cost: float | None = None

    def ensure_available(self) -> None:
        self._run.ensure_available()

    async def decide(
        self,
        observation: str,
        on_failure: Callable[[LlmError, int], None] = lambda *_: None,
        *,
        busy: Callable[[], bool] = lambda: False,
        on_wait: Callable[[float], None] = lambda _: None,
    ) -> Decision:
        def answered(llm: LlmConfig, decision: Decision) -> None:
            self.answers[llm.setting] += 1
            self.actual[decision.model or "not reported"] += 1
            if decision.api_equivalent_cost_usd is not None:
                self.estimated_cost = (
                    self.estimated_cost or 0) + decision.api_equivalent_cost_usd

        return await self._run.decide(
            observation, on_failure, busy=busy, on_wait=on_wait, llm=self._llm, answered=answered)


class RunModel:
    """Shared by every department worker in a run. Create a new one for each run."""

    def __init__(
        self,
        client: DecisionModel,
        config: LlmConfig,
        *,
        authentication: str | None = None,
        max_retry_after: float = 120,
        max_pause: float = 0,
        say: Callable[[str], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.config = config
        self.halted: LlmError | None = None
        self._client = client
        self._authentication = authentication
        self._max_retry_after = max_retry_after
        self._max_pause = max_pause
        self._say = say
        self._clock = clock
        self._resume_at: float | None = None
        self._paused_in_a_row = 0.0  # Seconds, since the last answer.
        self._paused = 0.0
        self._sleep = sleep
        self._jitter = jitter
        self._slots = asyncio.Semaphore(config.max_concurrency)
        self._counts: Counter[str] = Counter()
        self._tokens: Counter[str] = Counter()
        self._models: Counter[str] = Counter()
        self._seconds = 0.0
        self._estimated_cost: float | None = None
        self._credits_enabled: bool | None = None
        self._by_setting: dict[str, Counter[str]] = {}
        self.dropped: dict[str, str] = {}  # Settings that only failed themselves, and why.

    def for_department(self, llm: LlmConfig) -> DepartmentModel:
        return DepartmentModel(self, llm)

    def ensure_available(self) -> None:
        """Raise if an earlier failure already ruled out every further request in this run."""
        if self.halted:
            raise LlmError(self.halted.category, "run_halted", "model access stopped earlier")

    async def decide(
        self,
        observation: str,
        on_failure: Callable[[LlmError, int], None] = lambda *_: None,
        *,
        busy: Callable[[], bool] = lambda: False,
        on_wait: Callable[[float], None] = lambda _: None,
        llm: LlmConfig | None = None,
        answered: Callable[[LlmConfig, Decision], None] = lambda *_: None,
    ) -> Decision:
        """`on_failure` is called for every failed attempt, including the last.

        When the plan limit is reached, this waits until it resets. `on_wait` gets the seconds
        before each wait. If the caller is `busy`, ModelPaused is raised instead of waiting.

        `llm` is another setting than that of the run. If it fails for a reason that can be its
        own, the run's setting gets the same question. If that one answers, it also gets all later
        ones, so an extra setting never ends or pauses a run.
        """
        attempt = 0
        doubt: LlmError | None = None
        while True:
            while (left := self._pause_left()) > 0:
                if busy():
                    raise ModelPaused
                on_wait(left)
                await self._sleep(left)
                doubt = None  # The limit was for every model.
            used = llm or self.config
            if doubt is not None or used.setting in self.dropped:
                used = self.config
            try:
                decision = await self._attempt(observation, used)
                if decision is None:
                    continue
                if doubt is not None and llm is not None:
                    self._drop(llm, doubt)
                answered(used, decision)
                return decision
            except LlmError as exc:
                on_failure(exc, attempt)
                if used != self.config and exc.category in _OF_ONE_MODEL:
                    doubt = exc
                    continue
                if self._pause_left() > 0 and exc.category is ErrorCategory.SUBSCRIPTION_EXHAUSTED:
                    continue
                if not exc.retryable or attempt >= self.config.max_retries:
                    raise
                delay = self._delay(exc, attempt)
                if delay > self._max_retry_after:
                    raise
            attempt += 1
            self._counts["retries"] += 1
            await self._sleep(delay)  # Outside the slot, so other departments can proceed.

    def _drop(self, llm: LlmConfig, error: LlmError) -> None:
        if llm.setting not in self.dropped:
            self.dropped[llm.setting] = error.label
            self._say(f"{llm.setting} is not used any more in this run ({error.label}). "
                      f"{self.config.setting} goes on with its departments")

    def _delay(self, error: LlmError, attempt: int) -> float:
        if error.retry_after is not None:
            return error.retry_after + self._jitter()
        return min(MAX_BACKOFF_SECONDS, 2.0**attempt) * (0.5 + self._jitter() / 2)

    def _pause_left(self) -> float:
        return max(0.0, self._resume_at - self._clock()) if self._resume_at is not None else 0.0

    def _pause(self, error: LlmError) -> bool:
        """Whether to wait for the plan limit to reset, instead of ending the run."""
        if error.category is not ErrorCategory.SUBSCRIPTION_EXHAUSTED or error.retry_after is None:
            return False
        left = self._pause_left()  # Requests that ran at the same time fail one after another.
        added = error.retry_after + PAUSE_MARGIN_SECONDS - left
        if added <= 0:
            return True
        if self._paused_in_a_row + added > self._max_pause:
            return left > 0
        self._paused_in_a_row += added
        self._paused += added
        self._resume_at = self._clock() + left + added
        if not left:
            self._counts["pauses"] += 1
        until = datetime.now(UTC) + timedelta(seconds=left + added)
        self._say(f"the plan limit was reached. Waiting for it to reset, until {until:%H:%M} UTC")
        return True

    async def _attempt(self, observation: str, llm: LlmConfig) -> Decision | None:
        """None if the limit was reached while this waited for its turn."""
        async with self._slots:
            self.ensure_available()  # Another request may have failed for good while this waited.
            if self._pause_left() > 0:
                return None
            self._counts["requests"] += 1
            started = time.monotonic()
            try:
                decision = await (
                    self._client.decide(observation) if llm == self.config
                    else self._client.decide(observation, llm))
            except BaseException as exc:
                self._counts["failed"] += 1
                if (
                    isinstance(exc, LlmError)
                    and exc.category in RUN_FATAL
                    and (llm == self.config or exc.category not in _OF_ONE_MODEL)
                    and not self._pause(exc)
                ):
                    self.halted = self.halted or exc
                raise
            finally:
                self._seconds += time.monotonic() - started
        self._record(decision, llm, time.monotonic() - started)
        return decision

    def _record(self, decision: Decision, llm: LlmConfig, seconds: float) -> None:
        own = self._by_setting.setdefault(llm.setting, Counter())
        own.update(answers=1, input_tokens=decision.input_tokens or 0,
                   output_tokens=decision.output_tokens or 0, seconds=round(seconds))
        self._counts["successful"] += 1
        self._paused_in_a_row = 0.0
        self._models[decision.model or "not reported"] += 1
        for name in _TOKEN_FIELDS:
            value = getattr(decision, name)
            if value is None:
                self._counts[f"without_{name}"] += 1
            else:
                self._tokens[name] += value
        if decision.api_equivalent_cost_usd is not None:
            self._estimated_cost = (self._estimated_cost or 0) + decision.api_equivalent_cost_usd
        if decision.usage_credits_enabled is not None:
            self._credits_enabled = decision.usage_credits_enabled

    def report(self) -> dict[str, Any]:
        """Run metadata. A null value means that nothing was reported, never zero."""
        config, successful = self.config, self._counts["successful"]
        halted = self.halted
        return {
            "contract_version": CONTRACT_VERSION,
            "provider": config.provider,
            "backend": config.backend,
            "requested_model": config.model,
            "actual_models": dict(self._models),
            "effort": config.effort or "provider default",
            "timeout_seconds": config.timeout_seconds,
            "max_retries": config.max_retries,
            "max_concurrency": config.max_concurrency,
            "authentication": self._authentication,
            "requests": self._counts["requests"],
            "successful_requests": successful,
            "failed_requests": self._counts["failed"],
            "retries": self._counts["retries"],
            "request_seconds": round(self._seconds, 3),
            "pauses": self._counts["pauses"],  # Until a plan limit had reset.
            "paused_seconds": round(self._paused),
            "by_setting": {name: dict(own) for name, own in self._by_setting.items()},
            "dropped_settings": dict(self.dropped),
            "usage": {
                name: {
                    "reported_total": self._tokens[name]
                    if self._counts[f"without_{name}"] < successful
                    else None,
                    "requests_not_reporting": self._counts[f"without_{name}"],
                }
                for name in _TOKEN_FIELDS
            },
            "cost": {
                "billing": "direct_api" if config.backend == "api" else "subscription",
                "provider_reported_charge_usd": None,  # No backend reports an actual charge.
                "api_equivalent_estimate_usd": None
                if self._estimated_cost is None
                else round(self._estimated_cost, 6),
                "usage_credits_enabled": self._credits_enabled,
            },
            "halted_by": halted.label if halted else None,
            "quota_termination": halted.category.value
            if halted and halted.category in QUOTA_CATEGORIES
            else None,
        }
