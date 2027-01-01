"""LLM configuration contract, version 1.0. See docs/llm-contract.md.

Flag names, variable names, accepted values and defaults are shared with other repositories that
implement the same contract. Do not change them here alone.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from police_archive.models import Strict

CONTRACT_VERSION = "1.0"

ProviderName = Literal["openai", "anthropic"]
BackendName = Literal["api", "cli"]
EffortName = Literal["low", "medium", "high", "xhigh", "max"]
# The first character rules out values that a command line could read as an option.
MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}$"
ModelId = Annotated[str, Field(pattern=MODEL_PATTERN)]
PositiveInt = Annotated[int, Field(strict=True, ge=1)]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]


class LlmConfigError(ValueError):
    """The requested LLM configuration is missing, malformed or unsupported."""


@dataclass(frozen=True)
class Option:
    field: str
    flag: str
    variable: str
    help: str
    choices: tuple[str, ...] = ()
    minimum: int | None = None  # Set for integers.
    default: int | None = None

    def parse(self, text: str) -> str | int:
        if self.minimum is not None:
            if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) < self.minimum:
                raise LlmConfigError(f"must be an integer of at least {self.minimum}")
            return int(text)
        if self.choices and text not in self.choices:
            raise LlmConfigError(f"must be one of: {', '.join(self.choices)}")
        if not self.choices and not re.fullmatch(MODEL_PATTERN, text):
            raise LlmConfigError("is not a well-formed model identifier")
        return text


OPTIONS = (
    Option("provider", "--llm-provider", "ARCHIVE_LLM_PROVIDER",
           "Model provider.", choices=("openai", "anthropic")),
    Option("backend", "--llm-backend", "ARCHIVE_LLM_BACKEND",
           "Direct API (API billing) or official CLI (subscription login).",
           choices=("api", "cli")),
    Option("model", "--llm-model", "ARCHIVE_LLM_MODEL",
           "Model identifier, as the selected provider and backend name it."),
    Option("effort", "--llm-effort", "ARCHIVE_LLM_EFFORT",
           "Reasoning effort. Omit it to use the provider or model default.",
           choices=("low", "medium", "high", "xhigh", "max")),
    Option("timeout_seconds", "--llm-timeout-seconds", "ARCHIVE_LLM_TIMEOUT_SECONDS",
           "Time limit for one model request.", minimum=1, default=180),
    Option("max_retries", "--llm-max-retries", "ARCHIVE_LLM_MAX_RETRIES",
           "Retries after a transient model failure.", minimum=0, default=2),
    Option("max_concurrency", "--llm-max-concurrency", "ARCHIVE_LLM_MAX_CONCURRENCY",
           "Simultaneous model requests in the whole run, whatever the number of workers.",
           minimum=1, default=1),
)
_REQUIRED = ("provider", "backend", "model")


class LlmFileSettings(Strict):
    """The `llm` section of the settings file. The contract fields are all optional here."""

    provider: ProviderName | None = None
    backend: BackendName | None = None
    model: ModelId | None = None
    effort: EffortName | None = None
    timeout_seconds: PositiveInt | None = None
    max_retries: NonNegativeInt | None = None
    max_concurrency: PositiveInt | None = None

    # Specific to this repository; enforced by the broker and not part of the contract.
    max_output_tokens: int = Field(16_000, ge=256, le=64_000)  # API backends only.
    broker_token_ceiling: int | None = Field(5_000_000, ge=1_000)  # None: no ceiling.
    allowed_models: list[ModelId] | None = None


class LlmConfig(Strict):
    """One resolved configuration, used unchanged for a whole run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: ProviderName
    backend: BackendName
    model: ModelId
    effort: EffortName | None = None
    timeout_seconds: PositiveInt = 180
    max_retries: NonNegativeInt = 2
    max_concurrency: PositiveInt = 1

    @property
    def setting(self) -> str:
        return f"{self.model}:{self.effort or 'default'}"


def add_llm_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("LLM configuration (contract 1.0)")
    for option in OPTIONS:

        def convert(text: str, option: Option = option) -> str | int:
            try:
                return option.parse(text)
            except LlmConfigError as exc:
                raise argparse.ArgumentTypeError(str(exc)) from exc

        default = f" Default: {option.default}." if option.default is not None else ""
        group.add_argument(
            option.flag,
            dest=f"llm_{option.field}",
            type=convert,
            help=option.help + default,
            metavar="{" + ",".join(option.choices) + "}"
            if option.choices
            else ("MODEL_ID" if option.minimum is None else "INTEGER"),
        )


def llm_arguments(arguments: argparse.Namespace) -> dict[str, Any]:
    return {option.field: getattr(arguments, f"llm_{option.field}") for option in OPTIONS}


def resolve_llm(
    arguments: Mapping[str, Any], environment: Mapping[str, str], file: LlmFileSettings
) -> LlmConfig:
    """Flags, then environment variables, then the settings file, then documented defaults."""
    values: dict[str, Any] = {}
    for option in OPTIONS:
        value = arguments.get(option.field)
        if value is None and (text := environment.get(option.variable, "").strip()):
            try:
                value = option.parse(text)
            except LlmConfigError as exc:
                raise LlmConfigError(f"{option.variable} {exc}") from exc
        if value is None:
            value = getattr(file, option.field)
        values[option.field] = option.default if value is None else value
    missing = [option for option in OPTIONS if values[option.field] is None]
    missing = [option for option in missing if option.field in _REQUIRED]
    if missing:
        names = "; ".join(
            f"{option.flag} (or {option.variable}, or llm.{option.field} in the settings file)"
            for option in missing
        )
        raise LlmConfigError(f"LLM configuration is incomplete; nothing is assumed. Set {names}")
    config = LlmConfig.model_validate(values)
    check_combination(config)
    return config


_CLAUDE = re.compile(r"claude-([a-z]+)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?(?:\[1m\])?")
_ALL = frozenset({"low", "medium", "high", "xhigh", "max"})


def claude_efforts(model: str, backend: str) -> frozenset[str] | None:
    """Documented effort levels for a Claude model, or None when they cannot be determined.

    Compares versions instead of listing models, so later releases need no change here.
    """
    match = _CLAUDE.fullmatch(model)
    if not match:
        return None
    family, version = match[1], (int(match[2]), int(match[3] or 0))
    if family in ("fable", "mythos"):
        return _ALL
    first_full = {"opus": (4, 7), "sonnet": (5, 0), "haiku": (5, 5)}.get(family)
    if first_full is None:
        return None
    if version >= first_full:
        return _ALL
    if version == (4, 6):
        return _ALL - {"xhigh"}
    if (family, version, backend) == ("opus", (4, 5), "api"):
        return frozenset({"low", "medium", "high"})
    return frozenset()


def check_combination(config: LlmConfig) -> None:
    """Reject what is known to be wrong before any request. Providers judge the rest."""
    if (config.provider == "openai" and config.model.startswith("claude-")) or (
        config.provider == "anthropic" and re.match(r"gpt-|o\d", config.model)
    ):
        raise LlmConfigError(f"model {config.model} does not belong to provider {config.provider}")
    if config.provider != "anthropic" or config.effort is None:
        return
    supported = claude_efforts(config.model, config.backend)
    if supported is None:
        if config.backend == "cli":
            # Claude Code lowers an unsupported level without reporting it, so an effort that
            # cannot be confirmed here might not be the effort that is used.
            raise LlmConfigError(
                f"effort support for {config.model} cannot be confirmed in CLI mode. "
                "Use a full model ID such as claude-<family>-<version>, or omit --llm-effort"
            )
        return  # The API backend asks the Models API during preflight.
    if config.effort not in supported:
        levels = ", ".join(name for name in EFFORT_ORDER if name in supported) or "none"
        raise LlmConfigError(
            f"model {config.model} does not support effort {config.effort} "
            f"(supported: {levels}). Choose another level or omit --llm-effort"
        )


EFFORT_ORDER = OPTIONS[3].choices


def billing_warnings(config: LlmConfig) -> list[str]:
    if config.backend == "api":
        return [f"requests are billed to the {config.provider} API account that owns the key"]
    warnings = [
        "a subscription login does not guarantee zero additional charges",
        {
            "openai": "ChatGPT plans can automatically spend credits on the account after included "
            "limits run out. This application cannot see or disable that; check "
            "https://chatgpt.com/settings/usage",
            "anthropic": "Claude plans can continue past included limits on paid usage credits, if "
            "those are on. This application cannot disable that; check Settings > Usage on "
            "claude.ai",
        }[config.provider],
    ]
    if config.provider == "openai" and config.max_concurrency > 1:
        warnings.append(
            "OpenAI advises against sharing one Codex login between concurrent jobs; "
            "--llm-max-concurrency 1 is safer"
        )
    return warnings
