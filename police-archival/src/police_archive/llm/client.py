"""Collector-side client for the LLM broker."""

from __future__ import annotations

import httpx
from pydantic import ValidationError

from police_archive.llm.base import Decision, ErrorCategory, LlmError
from police_archive.llm.contract import LlmConfig
from police_archive.llm.roles import AgentName


class BrokerClient:
    def __init__(
        self, client: httpx.AsyncClient, config: LlmConfig, agent: AgentName = "collector"
    ) -> None:
        self._agent = agent
        self._client = client
        self._config = config

    @classmethod
    def connect(
        cls, url_template: str, config: LlmConfig, agent: AgentName = "collector"
    ) -> BrokerClient:
        """Each provider and backend pair has its own broker, named in the template."""
        url = url_template.replace("{provider}", config.provider).replace(
            "{backend}", config.backend
        )
        client = httpx.AsyncClient(base_url=url, trust_env=False, follow_redirects=False)
        return cls(client, config, agent)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _selection(self, other: LlmConfig | None) -> dict[str, object]:
        return (other or self._config).model_dump(include={"model", "effort", "timeout_seconds"})

    async def check(self, other: LlmConfig | None = None) -> str:
        """Confirm the broker is the selected one and is authenticated. Returns how."""
        data = await self._post("/v1/check", self._selection(other), 120)
        if (data.get("provider"), data.get("backend")) != (
            self._config.provider, self._config.backend,
        ):
            raise LlmError(ErrorCategory.INVALID_CONFIGURATION, "wrong_broker")
        return str(data.get("authentication"))

    async def decide(self, observation: str, other: LlmConfig | None = None) -> Decision:
        body = self._selection(other) | {"observation": observation, "agent": self._agent}
        data = await self._post("/v1/decide", body, self._config.timeout_seconds + 30)
        try:
            return Decision.model_validate(data)
        except ValidationError as exc:
            raise LlmError(ErrorCategory.INVALID_RESPONSE, "malformed_broker_response") from exc

    async def _post(self, path: str, body: dict[str, object], timeout: float) -> dict[str, object]:
        try:
            response = await self._client.post(path, json=body, timeout=timeout)
            data = response.json()
            if response.status_code != 200:
                raise LlmError(
                    ErrorCategory(data["category"]),
                    str(data["code"]),
                    str(data["detail"]),
                    retryable=bool(data["retryable"]),
                    retry_after=data["retry_after"],
                    tokens=int(data["tokens"]),
                )
            return dict(data)
        except httpx.TimeoutException as exc:
            raise LlmError(ErrorCategory.TIMEOUT, "broker_timeout") from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                ErrorCategory.TRANSIENT_FAILURE,
                "broker_unavailable",
                "is the broker for this provider and backend running?",
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise LlmError(ErrorCategory.INVALID_RESPONSE, "malformed_broker_response") from exc
