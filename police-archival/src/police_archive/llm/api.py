"""Direct API backends: OpenAI Responses and Anthropic Messages.

These call the HTTP APIs directly instead of using vendor SDKs. The broker must connect through
the same pinned connector as the gateway, with destinations fixed in code, and must stay auditable
as "one provider, one credential". Wire formats have not been exercised against live services.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import quote

from police_archive.llm.base import (
    MAX_CALLS_PER_DECISION,
    Decision,
    ErrorCategory,
    LlmError,
    ModelRequest,
    ModelSelection,
    ToolCall,
    count,
    short,
)
from police_archive.llm.roles import ROLES
from police_archive.network.connector import Upstream, UpstreamError
from police_archive.network.throttle import parse_retry_after
from police_archive.network.url_policy import PolicyError

MAX_RESPONSE_BYTES = 4_000_000


class _ApiBackend(ABC):
    url: str
    models_url: str
    billing_codes: frozenset[str]

    def __init__(self, api_key: str, upstream: Upstream, max_output_tokens: int) -> None:
        self._api_key = api_key
        self._upstream = upstream
        self._max_output_tokens = max_output_tokens

    @abstractmethod
    def headers(self) -> dict[str, str]: ...

    @abstractmethod
    def body(self, request: ModelRequest) -> dict[str, Any]: ...

    @abstractmethod
    def parse(self, data: dict[str, Any]) -> Decision: ...

    def check_capabilities(self, data: dict[str, Any], selection: ModelSelection) -> None:
        """Compare the requested effort with what the provider publishes, if anything."""

    async def check(self, selection: ModelSelection) -> str:
        """Look the model up. This proves the key works and generates nothing."""
        url = self.models_url + quote(selection.model, safe="")
        data, _ = await self._exchange("GET", url, None, min(selection.timeout_seconds, 30))
        self.check_capabilities(data, selection)
        return "api_key"

    async def decide(self, request: ModelRequest) -> Decision:
        body = json.dumps(self.body(request)).encode()
        data, headers = await self._exchange("POST", self.url, body, request.timeout_seconds)
        try:
            decision = self.parse(data)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LlmError(
                ErrorCategory.INVALID_RESPONSE, "malformed_response", type(exc).__name__
            ) from exc
        decision.request_id = short(headers.get("request-id") or headers.get("x-request-id"))
        return decision

    async def _exchange(
        self, method: str, url: str, body: bytes | None, timeout: float
    ) -> tuple[dict[str, Any], dict[str, str]]:
        headers = self.headers() | {"accept-encoding": "identity", "connection": "close"}
        if body is not None:
            headers["content-type"] = "application/json"
        raw = bytearray()
        try:
            async with (
                asyncio.timeout(timeout),
                self._upstream.open(method, url, headers, timeout, body) as response,
            ):
                async for chunk in response.body:
                    raw += chunk
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise LlmError(ErrorCategory.INVALID_RESPONSE, "response_too_large")
        except TimeoutError as exc:
            raise LlmError(ErrorCategory.TIMEOUT) from exc
        except UpstreamError as exc:
            timed_out = exc.code == "timeout"
            category = ErrorCategory.TIMEOUT if timed_out else ErrorCategory.TRANSIENT_FAILURE
            raise LlmError(category, exc.code) from exc
        except PolicyError as exc:
            raise LlmError(ErrorCategory.SECURITY_VIOLATION, exc.code) from exc
        if response.status != 200:
            raise self._http_error(response.status, response.headers, bytes(raw))
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise LlmError(ErrorCategory.INVALID_RESPONSE, "malformed_response") from exc
        if not isinstance(data, dict):
            raise LlmError(ErrorCategory.INVALID_RESPONSE, "malformed_response")
        return data, response.headers

    def _http_error(self, status: int, headers: dict[str, str], raw: bytes) -> LlmError:
        """Classify by status and documented codes. Provider text is never repeated."""
        try:
            error = json.loads(raw)["error"]
            details = error.get("details") or {}
            codes = {error.get("type"), error.get("code"), details.get("error_code")}
            parameter = str(error.get("param"))
        except (ValueError, KeyError, TypeError, AttributeError):
            codes, parameter = set(), ""
        code = f"http_{status}"
        if status == 402 or codes & self.billing_codes:
            return LlmError(
                ErrorCategory.API_QUOTA_EXHAUSTED, code, "check billing and spend limits"
            )
        if status in (401, 403):
            return LlmError(
                ErrorCategory.AUTHENTICATION_FAILURE, code, "the provider rejected the API key"
            )
        if status == 404 or (
            codes & {"model_not_found", "unsupported_value", "unsupported_parameter"}
            and (parameter in ("None", "model") or "reasoning" in parameter)
        ):
            return LlmError(
                ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT, code, "check the model and effort"
            )
        if status == 429:
            retry_after = parse_retry_after(headers.get("retry-after"))
            return LlmError(ErrorCategory.RATE_LIMITED, code, retry_after=retry_after)
        if status in (408, 504):
            return LlmError(ErrorCategory.TIMEOUT, code)
        if status == 409 or status >= 500:
            retry_after = parse_retry_after(headers.get("retry-after"))
            return LlmError(ErrorCategory.TRANSIENT_FAILURE, code, retry_after=retry_after)
        return LlmError(ErrorCategory.INVALID_CONFIGURATION, code, "the provider refused it")


class AnthropicAPIBackend(_ApiBackend):
    """Messages API."""

    url = "https://api.anthropic.com/v1/messages"
    models_url = "https://api.anthropic.com/v1/models/"
    billing_codes = frozenset({"billing_error", "enforced_spend_limit_reached"})

    def headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key, "anthropic-version": "2026-10-21"}

    def check_capabilities(self, data: dict[str, Any], selection: ModelSelection) -> None:
        if selection.effort is None:
            return
        try:
            supported = data["capabilities"]["effort"][selection.effort]["supported"]
        except (KeyError, TypeError):
            return  # Not published for this model. The Messages API rejects a bad level itself.
        if supported is not True:
            raise LlmError(
                ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT,
                "unsupported_effort",
                "the Models API reports that this model does not support the requested effort",
            )

    def body(self, request: ModelRequest) -> dict[str, Any]:
        role = ROLES[request.agent]
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": self._max_output_tokens,
            # Tools and system are identical on every turn, so mark them as a cacheable prefix.
            "system": [
                {"type": "text", "text": role.prompt, "cache_control": {"type": "ephemeral"}}
            ],
            "tools": [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool["schema"],
                }
                for tool in role.definitions()
            ],
            # Several current models reject forced tool use, so the prompt asks for tool calls.
            "tool_choice": {"type": "auto"},
            "messages": [{"role": "user", "content": request.observation}],
        }
        if request.effort:
            body["output_config"] = {"effort": request.effort}
        return body

    def parse(self, data: dict[str, Any]) -> Decision:
        usage = data.get("usage") or {}
        uncached = count(usage.get("input_tokens"))
        cached = count(usage.get("cache_read_input_tokens"))
        input_tokens = None
        if uncached is not None:
            written = count(usage.get("cache_creation_input_tokens"))
            input_tokens = uncached + (cached or 0) + (written or 0)
        output_tokens = count(usage.get("output_tokens"))
        stop = data.get("stop_reason")
        # Tool calls may be truncated or invalid under any other stop reason, so never run them.
        if stop not in ("tool_use", "end_turn"):
            raise LlmError(
                ErrorCategory.INVALID_RESPONSE,
                f"stop_{str(stop)[:40]}",
                retryable=stop in ("schema_enforcement_failed", "max_tokens"),
                tokens=(input_tokens or 0) + (output_tokens or 0),
            )
        calls = [
            ToolCall(name=block["name"], arguments=block["input"])
            for block in data["content"]
            if block.get("type") == "tool_use" and stop == "tool_use"
        ]
        return Decision(
            calls=calls[:MAX_CALLS_PER_DECISION],
            model=short(data.get("model")),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached,
            reasoning_tokens=count(
                (usage.get("output_tokens_details") or {}).get("thinking_tokens")
            ),
            finish_status=stop,
        )


class OpenAIAPIBackend(_ApiBackend):
    """Responses API."""

    url = "https://api.openai.com/v1/responses"
    models_url = "https://api.openai.com/v1/models/"
    billing_codes = frozenset(
        {
            "insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded",
            "project_spend_limit_exceeded", "api_key_spend_limit_exceeded",
            "organization_usage_limit_exceeded", "billing_not_active",
        }
    )

    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self._api_key}"}

    def body(self, request: ModelRequest) -> dict[str, Any]:
        role = ROLES[request.agent]
        body: dict[str, Any] = {
            "model": request.model,
            "max_output_tokens": self._max_output_tokens,
            "instructions": role.prompt,
            "input": [{"role": "user", "content": request.observation}],
            "tools": [
                {
                    "type": "function",
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["schema"],
                    "strict": False,  # Optional fields are not expressible in strict mode.
                }
                for tool in role.definitions()
            ],
            "tool_choice": "auto",
            "store": False,
        }
        if request.effort:
            body["reasoning"] = {"effort": request.effort}
        return body

    def parse(self, data: dict[str, Any]) -> Decision:
        usage = data.get("usage") or {}
        input_tokens = count(usage.get("input_tokens"))
        output_tokens = count(usage.get("output_tokens"))
        status = data.get("status")
        if status != "completed":
            raise LlmError(
                ErrorCategory.INVALID_RESPONSE,
                f"status_{str(status)[:40]}",
                retryable=status == "incomplete",
                tokens=(input_tokens or 0) + (output_tokens or 0),
            )
        calls = [
            ToolCall(name=item["name"], arguments=json.loads(item["arguments"]))
            for item in data["output"]
            if item.get("type") == "function_call"
        ]
        return Decision(
            calls=calls[:MAX_CALLS_PER_DECISION],
            model=short(data.get("model")),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=count(
                (usage.get("input_tokens_details") or {}).get("cached_tokens")
            ),
            reasoning_tokens=count(
                (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
            ),
            finish_status=status,
        )
