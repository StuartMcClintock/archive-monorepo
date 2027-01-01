"""Provider-neutral requests, decisions and errors."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import Field

from police_archive.llm.contract import EffortName, LlmConfig, ModelId, PositiveInt
from police_archive.llm.roles import AgentName
from police_archive.models import Strict

MAX_OBSERVATION_CHARS = 80_000
MAX_CALLS_PER_DECISION = 25


class ErrorCategory(StrEnum):
    INVALID_CONFIGURATION = "invalid_configuration"
    UNSUPPORTED_MODEL_OR_EFFORT = "unsupported_model_or_effort"
    MISSING_EXECUTABLE = "missing_executable"
    MISSING_AUTHENTICATION = "missing_authentication"
    INCOMPATIBLE_AUTHENTICATION = "incompatible_authentication"
    AUTHENTICATION_FAILURE = "authentication_failure"
    SUBSCRIPTION_EXHAUSTED = "subscription_exhausted"
    API_QUOTA_EXHAUSTED = "api_quota_exhausted"
    LOCAL_BUDGET_EXHAUSTED = "local_budget_exhausted"  # This application's own token ceiling.
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    TRANSIENT_FAILURE = "transient_failure"
    INVALID_RESPONSE = "invalid_response"
    SECURITY_VIOLATION = "security_violation"
    CLI_FAILURE = "cli_failure"


_RETRYABLE = frozenset(
    {
        ErrorCategory.RATE_LIMITED,
        ErrorCategory.TIMEOUT,
        ErrorCategory.TRANSIENT_FAILURE,
        ErrorCategory.INVALID_RESPONSE,
    }
)
QUOTA_CATEGORIES = frozenset(
    {
        ErrorCategory.SUBSCRIPTION_EXHAUSTED,
        ErrorCategory.API_QUOTA_EXHAUSTED,
        ErrorCategory.LOCAL_BUDGET_EXHAUSTED,
    }
)
# Repeating the request for another department cannot help, so these stop the whole run.
RUN_FATAL = frozenset(
    {
        ErrorCategory.INVALID_CONFIGURATION,
        ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT,
        ErrorCategory.MISSING_EXECUTABLE,
        ErrorCategory.MISSING_AUTHENTICATION,
        ErrorCategory.INCOMPATIBLE_AUTHENTICATION,
        ErrorCategory.AUTHENTICATION_FAILURE,
        ErrorCategory.SECURITY_VIOLATION,
    }
) | QUOTA_CATEGORIES


class LlmError(Exception):
    """A normalized failure. `code` and `detail` are written by us, never copied from a provider."""

    def __init__(
        self,
        category: ErrorCategory,
        code: str = "",
        detail: str = "",
        *,
        retryable: bool | None = None,
        retry_after: float | None = None,
        tokens: int = 0,
    ) -> None:
        self.category = category
        self.code = code or category.value
        self.detail = detail
        self.retryable = category in _RETRYABLE if retryable is None else retryable
        self.retry_after = retry_after
        self.tokens = tokens  # Reported usage of a failed response, which can still be billed.
        super().__init__(f"{self.label}: {detail}" if detail else self.label)

    @property
    def label(self) -> str:
        if self.code == self.category.value:
            return self.code
        return f"{self.category.value}:{self.code}"


class ToolCall(Strict):
    name: str = Field(max_length=64)
    arguments: dict[str, Any]


class Decision(Strict):
    """One validated model response. None means the backend did not report the value."""

    calls: list[ToolCall] = Field(max_length=MAX_CALLS_PER_DECISION)
    model: str | None = Field(None, max_length=200)
    input_tokens: int | None = Field(None, ge=0)  # Includes cached input.
    output_tokens: int | None = Field(None, ge=0)  # Includes reasoning.
    cached_input_tokens: int | None = Field(None, ge=0)
    reasoning_tokens: int | None = Field(None, ge=0)
    finish_status: str | None = Field(None, max_length=60)
    request_id: str | None = Field(None, max_length=200)
    # What the CLI estimates the same tokens would cost at API prices. Not a charge.
    api_equivalent_cost_usd: float | None = Field(None, ge=0)
    usage_credits_enabled: bool | None = None


class ModelSelection(Strict):
    model: ModelId
    effort: EffortName | None = None
    timeout_seconds: PositiveInt


class ModelRequest(ModelSelection):
    agent: AgentName = "collector"  # Selects the broker's own prompt and tools.
    observation: str = Field(min_length=1, max_length=MAX_OBSERVATION_CHARS)


class Backend(Protocol):
    """One provider reached one way. Implementations live in api.py and cli.py."""

    async def check(self, selection: ModelSelection) -> str:
        """Verify authentication and the model without generating text.

        Returns the authentication category, or raises LlmError.
        """

    async def decide(self, request: ModelRequest) -> Decision: ...


class DecisionModel(Protocol):
    async def decide(self, observation: str, other: LlmConfig | None = None) -> Decision:
        """Choose tool calls for one observation, or raise LlmError. `other` replaces the model
        and effort that the client was made with, for this request."""


def count(value: Any) -> int | None:
    """A reported token count, or None if it is absent or not a plain non-negative integer."""
    return value if type(value) is int and value >= 0 else None


def short(value: Any) -> str | None:
    return value[:200] if isinstance(value, str) and value else None
