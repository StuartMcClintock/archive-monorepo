"""LLM broker: one process per provider and backend, holding only that login or key.

Provider and backend are fixed when the broker starts. A caller can send an observation, a model
id, an effort level, a timeout and which of the known agents is asking, and nothing else. The broker
supplies the prompt, tool list, executable, arguments and destination, so a compromised caller
cannot use the credential for anything but choosing the actions of these agents.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import uvicorn
from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from police_archive.config import ConfigError, load_settings
from police_archive.llm.api import AnthropicAPIBackend, OpenAIAPIBackend
from police_archive.llm.base import (
    MAX_OBSERVATION_CHARS,
    Backend,
    Decision,
    ErrorCategory,
    LlmError,
    ModelRequest,
    ModelSelection,
)
from police_archive.llm.cli import AnthropicCLIBackend, OpenAICLIBackend
from police_archive.llm.contract import LlmFileSettings
from police_archive.network.connector import HttpsUpstream
from police_archive.security.preflight import (
    SecurityConfigurationError,
    container_problems,
    direct_route_problems,
    forbidden_credentials,
    require_live_opt_in,
)
from police_archive.util import read_regular

MAX_REQUEST_BYTES = MAX_OBSERVATION_CHARS * 6 + 2_000  # Worst-case JSON escaping, plus fields.
SECRETS_DIR = Path("/run/secrets")
LOGIN_DIR = Path("/auth")  # Matches CODEX_HOME and CLAUDE_CONFIG_DIR in compose.yaml.


class Broker:
    """Policy that applies to every backend: permitted models and an optional token ceiling."""

    def __init__(
        self, provider: str, backend_name: str, settings: LlmFileSettings, backend: Backend
    ) -> None:
        self.provider = provider
        self.backend_name = backend_name
        self._settings = settings
        self._backend = backend
        self._spent = 0

    def _permit(self, selection: ModelSelection) -> None:
        allowed = self._settings.allowed_models
        if allowed is not None and selection.model not in allowed:
            raise LlmError(
                ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT,
                "model_not_allowed",
                "the model is not in llm.allowed_models",
            )

    async def check(self, selection: ModelSelection) -> str:
        self._permit(selection)
        return await self._backend.check(selection)

    async def decide(self, request: ModelRequest) -> Decision:
        self._permit(request)
        ceiling = self._settings.broker_token_ceiling
        if ceiling is not None and self._spent >= ceiling:
            raise LlmError(
                ErrorCategory.LOCAL_BUDGET_EXHAUSTED,
                "broker_token_ceiling",
                "restart the broker to reset llm.broker_token_ceiling",
            )
        try:
            decision = await self._backend.decide(request)
        except LlmError as exc:
            self._spent += exc.tokens
            raise
        if decision.input_tokens is None or decision.output_tokens is None:
            self._spent += len(request.observation) // 4  # Only for this ceiling; never reported.
        else:
            self._spent += decision.input_tokens + decision.output_tokens
        return decision


def create_app(broker: Broker) -> Starlette:
    identity = {"provider": broker.provider, "backend": broker.backend_name}

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"} | identity)

    async def check(request: Request) -> Response:
        try:
            selection = await _read(request, ModelSelection)
            return JSONResponse(identity | {"authentication": await broker.check(selection)})
        except LlmError as exc:
            return _error(exc)

    async def decide(request: Request) -> Response:
        try:
            body = await _read(request, ModelRequest)
            decision = await _until_disconnect(request, broker.decide(body))
        except LlmError as exc:
            return _error(exc)
        return JSONResponse(decision.model_dump(mode="json"))

    return Starlette(
        routes=[
            Route("/healthz", health, methods=["GET"]),
            Route("/v1/check", check, methods=["POST"]),
            Route("/v1/decide", decide, methods=["POST"]),
        ]
    )


async def _read[T: BaseModel](request: Request, model: type[T]) -> T:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise LlmError(ErrorCategory.INVALID_CONFIGURATION, "bad_request")
    try:
        return model.model_validate_json(bytes(body))
    except ValidationError as exc:
        raise LlmError(ErrorCategory.INVALID_CONFIGURATION, "bad_request") from exc


async def _until_disconnect(request: Request, work: object) -> Decision:
    """Cancel the model request when the collector gives up, so it cannot run on uncounted."""

    async def gone() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(work)  # type: ignore[arg-type]
    watcher = asyncio.create_task(gone())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise LlmError(ErrorCategory.TIMEOUT, "client_disconnected")
        return task.result()
    finally:
        for item in (task, watcher):
            item.cancel()
            with contextlib.suppress(asyncio.CancelledError, LlmError):
                await item


def _error(exc: LlmError) -> Response:
    return JSONResponse(
        {
            "category": exc.category.value,
            "code": exc.code,
            "detail": exc.detail,
            "retryable": exc.retryable,
            "retry_after": exc.retry_after,
            "tokens": exc.tokens,
        },
        status_code=502,
    )


def load_api_key(
    provider: str, environment: Mapping[str, str], secrets_dir: Path = SECRETS_DIR
) -> str:
    """From the provider's standard variable, or the secret file Compose mounts. Never both."""
    variable = f"{provider.upper()}_API_KEY"
    path = secrets_dir / variable.lower()
    key = environment.get(variable, "").strip()
    if key and path.exists():
        raise ConfigError(f"{variable} and {path} are both present; keep one")
    if not key:
        try:
            key = read_regular(path, 4096).decode("ascii").strip()
        except (ValueError, OSError) as exc:
            raise ConfigError(f"{variable} is not set and {path} is not readable") from exc
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ConfigError(f"the {variable} secret is empty or malformed")
    return key


def build_backend(
    provider: str,
    backend: str,
    settings: LlmFileSettings,
    environment: Mapping[str, str],
    secrets_dir: Path = SECRETS_DIR,
) -> Backend:
    """Construct exactly the selected backend. There is no fallback to any other one."""
    if backend == "api":
        own_key = f"{provider.upper()}_API_KEY"
        if problems := forbidden_credentials(environment, allowed={own_key}):
            raise SecurityConfigurationError(problems)
        api = {"openai": OpenAIAPIBackend, "anthropic": AnthropicAPIBackend}[provider]
        key = load_api_key(provider, environment, secrets_dir)
        return api(key, HttpsUpstream(), settings.max_output_tokens)
    # Any of these could move a CLI from the plan login to API or cloud billing.
    problems = forbidden_credentials(environment, allowed={"CODEX_HOME"})
    if any((secrets_dir / f"{name}_api_key").exists() for name in ("openai", "anthropic")):
        problems.append("an API key secret is mounted into a CLI broker")
    proxy = environment.get("HTTPS_PROXY", "")
    if not proxy:
        problems.append("HTTPS_PROXY is not set; CLI backends run only behind the egress proxy")
    if problems:
        raise SecurityConfigurationError(problems)
    cli = {"openai": OpenAICLIBackend, "anthropic": AnthropicCLIBackend}[provider]
    return cli(LOGIN_DIR, proxy)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="llm-broker")
    parser.add_argument("--llm-provider", choices=("openai", "anthropic"), required=True)
    parser.add_argument("--llm-backend", choices=("api", "cli"), required=True)
    selected = parser.parse_args(argv)
    try:
        require_live_opt_in(os.environ)
        problems = container_problems()
        if selected.llm_backend == "cli" and not problems:
            problems = direct_route_problems()
        if problems:
            raise SecurityConfigurationError(problems)
        settings = load_settings(
            Path(os.environ.get("POLICE_ARCHIVE_SETTINGS", "/config/collection.yaml"))
        ).llm
        backend = build_backend(
            selected.llm_provider, selected.llm_backend, settings, os.environ
        )
    except (ConfigError, SecurityConfigurationError) as exc:
        sys.exit(f"llm-broker refused to start: {exc}")
    broker = Broker(selected.llm_provider, selected.llm_backend, settings, backend)
    uvicorn.run(
        create_app(broker), host="0.0.0.0", port=8081, access_log=False, server_header=False
    )


if __name__ == "__main__":
    main()
