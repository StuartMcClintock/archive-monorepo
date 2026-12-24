"""The model-backend contract, version 1.0: option names, accepted values, precedence and error categories.

docs/llm-contract.md describes it. The names and values here are shared with other projects, so changing one breaks them.
"""
import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

CONTRACT_VERSION = "1.0"
PROVIDERS = ("openai", "anthropic")
BACKENDS = ("api", "cli")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# setting: (flag, environment variable, help)
OPTIONS = {
    "provider": ("--llm-provider", "ARCHIVE_LLM_PROVIDER", "who runs the model"),
    "backend": ("--llm-backend", "ARCHIVE_LLM_BACKEND", "api: billed to an API key. cli: the provider's own CLI with a subscription sign-in"),
    "model": ("--llm-model", "ARCHIVE_LLM_MODEL", "the model's id"),
    "effort": ("--llm-effort", "ARCHIVE_LLM_EFFORT", "reasoning effort; leave it out for the default of the model and backend"),
    "timeout_seconds": ("--llm-timeout-seconds", "ARCHIVE_LLM_TIMEOUT_SECONDS", "time limit for one request (default 180)"),
    "max_retries": ("--llm-max-retries", "ARCHIVE_LLM_MAX_RETRIES", "extra attempts after a temporary failure (default 2)"),
    "max_concurrency": ("--llm-max-concurrency", "ARCHIVE_LLM_MAX_CONCURRENCY", "requests at the same time, across all workers (default 1)"),
}
CHOICES = {"provider": PROVIDERS, "backend": BACKENDS, "effort": EFFORTS}
NUMBERS = ("timeout_seconds", "max_retries", "max_concurrency")
REQUIRED = ("provider", "backend", "model")

# Must not start with a dash, or a CLI could read it as an option.
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}")

CATEGORIES = {
    "invalid_configuration": "The settings are wrong or incomplete, or the provider rejected the request as malformed",
    "unsupported_capability": "The model does not exist for this account, or does not support the requested effort",
    "missing_executable": "The provider's CLI is not installed",
    "missing_authentication": "There is no API key, or the CLI is not signed in",
    "incompatible_authentication": "The CLI is signed in, but not with a subscription",
    "authentication_failed": "The provider refused the credentials",
    "subscription_exhausted": "The subscription's allowance is used up",
    "api_quota": "The API account has no quota or credit left, or reached a spending limit",
    "rate_limited": "Too many requests for the moment",
    "timeout": "No answer within the time limit",
    "transient": "A temporary failure at the provider or on the way to it",
    "invalid_response": "The model's answer was incomplete, refused, or not in the required form",
    "security_policy": "The backend did something it must never do, so its answer was thrown away",
    "cli_failure": "The CLI, or the container that runs it, failed",
}
RETRYABLE = {"rate_limited", "timeout", "transient"}
EXHAUSTED = {"subscription_exhausted", "api_quota"}
# After one of these, every later request would fail in the same way, so no more are made.
HALTING = EXHAUSTED | {"invalid_configuration", "unsupported_capability", "missing_executable", "missing_authentication",
                       "incompatible_authentication", "authentication_failed", "security_policy"}


class LLMError(Exception):
    """`completion` holds the usage of an answer that was paid for but cannot be used."""

    def __init__(self, category, detail="", retry_after=None, completion=None, halts=None):
        if category not in CATEGORIES:
            raise ValueError(f"unknown error category {category}")
        super().__init__(f"{category}: {detail or CATEGORIES[category]}")
        self.category, self.detail = category, detail or CATEGORIES[category]
        self.retry_after, self.completion = retry_after, completion
        self.halts = category in HALTING if halts is None else halts


class LLMConfig(BaseModel):
    """Provider, backend and model have no defaults, because a default could cost money that nobody meant to spend."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    provider: Optional[Literal["openai", "anthropic"]] = None
    backend: Optional[Literal["api", "cli"]] = None
    model: Optional[str] = None
    effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = None
    timeout_seconds: int = Field(default=180, ge=1)
    max_retries: int = Field(default=2, ge=0)
    max_concurrency: int = Field(default=1, ge=1)

    def require_complete(self):
        missing = [name for name in REQUIRED if getattr(self, name) is None]
        if missing:
            ways = "; ".join(f"{OPTIONS[name][0]}, {OPTIONS[name][1]} or llm.{name}" for name in missing)
            raise LLMError("invalid_configuration", f"collection needs a model, and nothing is chosen by default. Set {ways}")
        return self


def add_arguments(parser):
    group = parser.add_argument_group("model")
    for name, (flag, variable, text) in OPTIONS.items():
        group.add_argument(flag, dest=f"llm_{name}", choices=CHOICES.get(name), type=int if name in NUMBERS else str,
                           metavar={"model": "MODEL_ID"}.get(name, "INTEGER" if name in NUMBERS else None), help=f"{text} [{variable}]")


def flags(args):
    """The options given on the command line."""
    return {name: getattr(args, f"llm_{name}") for name in OPTIONS if getattr(args, f"llm_{name}", None) is not None}


def resolve(file, environment, arguments) -> LLMConfig:
    """Command line over environment over file over defaults. An empty environment variable counts as unset."""
    values = dict(file)
    for name, (_, variable, _) in OPTIONS.items():
        text = environment.get(variable, "").strip()
        if text and name in NUMBERS:
            if not re.fullmatch(r"-?[0-9]{1,9}", text):
                raise LLMError("invalid_configuration", f"{variable} must be a whole number")
            values[name] = int(text)
        elif text:
            values[name] = text
    values.update(arguments)
    try:
        config = LLMConfig.model_validate(values)
    except ValidationError as error:
        problems = "; ".join(f"llm.{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        raise LLMError("invalid_configuration", problems) from None
    if config.model is not None and not MODEL_ID.fullmatch(config.model):
        raise LLMError("invalid_configuration", "llm.model is not a possible model id")
    return config
