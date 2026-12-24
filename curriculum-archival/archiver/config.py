"""Settings from config/default.toml plus an optional override file. Unknown keys are errors."""
import os
import tomllib
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from .llm.contract import LLMConfig, resolve

DEFAULT = Path(__file__).resolve().parent.parent / "config" / "default.toml"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Paths(Strict):
    registry: Path
    archive: Path
    quarantine: Path
    state: Path
    reports: Path


class Workers(Strict):
    concurrency: int = Field(ge=1, le=32)


class Limits(Strict):
    seconds: float = Field(gt=0)
    tokens: int = Field(gt=0)
    tool_calls: int = Field(gt=0)
    pages: int = Field(gt=0)
    download_bytes: int = Field(gt=0)
    total_retries: int = Field(ge=0)
    retries_per_request: int = Field(ge=0, le=10)
    cost_usd: Optional[float] = Field(default=None, gt=0)
    context_chars: int = Field(ge=20_000)
    max_output_tokens: int = Field(ge=1000, le=20_000)
    survey_pages: int = Field(ge=1, le=100)


class Files(Strict):
    max_file_bytes: int = Field(gt=0)
    max_page_bytes: int = Field(gt=0)
    max_unpacked_bytes: int = Field(gt=0)
    max_zip_entries: int = Field(gt=0)
    max_compression_ratio: float = Field(gt=1)


class Network(Strict):
    proxy_url: str = Field(min_length=1)
    user_agent: str = Field(min_length=1)
    robots_agent: str = Field(min_length=1)
    respect_robots: bool
    robots_exempt_hosts: list[str]
    timeout_seconds: float = Field(gt=0)
    seconds_between_requests: float = Field(ge=0)
    hosting_platforms: list[str]
    shared_hosts: list[str]


class ServiceSettings(Strict):
    browser_url: str
    converter_url: str
    openai_cli_url: str
    anthropic_cli_url: str
    browser_timeout_seconds: float = Field(gt=0)
    converter_timeout_seconds: float = Field(gt=0)
    clamd_host: str
    clamd_port: int = Field(ge=1, le=65535)
    scan_timeout_seconds: float = Field(gt=0)
    scan_required: bool


class SearchSettings(Strict):
    provider: Literal["brave", "none"]
    results: int = Field(ge=1, le=20)


Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ModelFacts(Strict):
    """What is known about one model. A model that is not listed can still be used."""
    provider: Literal["openai", "anthropic"]
    api_efforts: Optional[list[Effort]] = None
    cli_efforts: Optional[list[Effort]] = None
    # Dollars per million tokens. They are used to estimate cost, never to choose a model.
    input_usd: Optional[float] = Field(default=None, ge=0)
    cached_input_usd: Optional[float] = Field(default=None, ge=0)
    cache_write_usd: Optional[float] = Field(default=None, ge=0)
    output_usd: Optional[float] = Field(default=None, ge=0)


class Settings(Strict):
    paths: Paths
    workers: Workers
    limits: Limits
    files: Files
    network: Network
    services: ServiceSettings
    search: SearchSettings
    llm: LLMConfig
    models: dict[str, ModelFacts]


def load(override=None, llm=None, concurrency=None) -> Settings:
    """`llm` holds the model options from the command line. Commands that use no model leave it out, and then no model setting is read."""
    with open(DEFAULT, "rb") as stream:
        values = tomllib.load(stream)
    if override:
        with open(override, "rb") as stream:
            values = _merge(values, tomllib.load(stream))
    if concurrency is not None:
        values["workers"]["concurrency"] = concurrency
    chosen = values.pop("llm", {})
    return Settings.model_validate({**values, "llm": LLMConfig() if llm is None else resolve(chosen, os.environ, llm)})


def _merge(base, changes):
    merged = dict(base)
    for key, value in changes.items():
        merged[key] = _merge(merged[key], value) if isinstance(value, dict) and isinstance(merged.get(key), dict) else value
    return merged


def secret(name) -> Optional[str]:
    """Read a credential from the file named by NAME_FILE, or else from NAME. Never logged or stored."""
    path = os.environ.get(name + "_FILE")
    value = Path(path).read_text().strip() if path and os.path.isfile(path) else os.environ.get(name, "").strip()
    if value:
        from .logs import REDACTOR
        REDACTOR.add(value)
    return value or None
