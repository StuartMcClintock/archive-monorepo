"""Run-wide model access: one concurrency limit, one retry policy, one set of totals."""

from __future__ import annotations

import asyncio
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from police_archive.llm.base import (
    QUOTA_CATEGORIES,
    RUN_FATAL,
    Decision,
    DecisionModel,
    LlmError,
)
from police_archive.llm.contract import CONTRACT_VERSION, LlmConfig

MAX_BACKOFF_SECONDS = 60.0
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


class RunModel:
    """Shared by every department worker in a run. Create a new one for each run."""

    def __init__(
        self,
        client: DecisionModel,
        config: LlmConfig,
        *,
        authentication: str | None = None,
        max_retry_after: float = 120,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.config = config
        self.halted: LlmError | None = None
        self._client = client
        self._authentication = authentication
        self._max_retry_after = max_retry_after
        self._sleep = sleep
        self._jitter = jitter
        self._slots = asyncio.Semaphore(config.max_concurrency)
        self._counts: Counter[str] = Counter()
        self._tokens: Counter[str] = Counter()
        self._models: Counter[str] = Counter()
        self._seconds = 0.0
        self._estimated_cost: float | None = None
        self._credits_enabled: bool | None = None

    def ensure_available(self) -> None:
        """Raise if an earlier failure already ruled out every further request in this run."""
        if self.halted:
            raise LlmError(self.halted.category, "run_halted", "model access stopped earlier")

    async def decide(
        self, observation: str, on_failure: Callable[[LlmError, int], None] = lambda *_: None
    ) -> Decision:
        """`on_failure` is called for every failed attempt, including the last."""
        attempt = 0
        while True:
            try:
                return await self._attempt(observation)
            except LlmError as exc:
                on_failure(exc, attempt)
                if not exc.retryable or attempt >= self.config.max_retries:
                    raise
                delay = self._delay(exc, attempt)
                if delay > self._max_retry_after:
                    raise
            attempt += 1
            self._counts["retries"] += 1
            await self._sleep(delay)  # Outside the slot, so other departments can proceed.

    def _delay(self, error: LlmError, attempt: int) -> float:
        if error.retry_after is not None:
            return error.retry_after + self._jitter()
        return min(MAX_BACKOFF_SECONDS, 2.0**attempt) * (0.5 + self._jitter() / 2)

    async def _attempt(self, observation: str) -> Decision:
        async with self._slots:
            self.ensure_available()  # Another request may have failed for good while this waited.
            self._counts["requests"] += 1
            started = time.monotonic()
            try:
                decision = await self._client.decide(observation)
            except BaseException as exc:
                self._counts["failed"] += 1
                if isinstance(exc, LlmError) and exc.category in RUN_FATAL:
                    self.halted = self.halted or exc
                raise
            finally:
                self._seconds += time.monotonic() - started
        self._record(decision)
        return decision

    def _record(self, decision: Decision) -> None:
        self._counts["successful"] += 1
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
