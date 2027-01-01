"""Typed configuration. Files are operator-controlled; nothing here is agent-writable."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import AfterValidator, BaseModel, Field, ValidationError, model_validator

from police_archive.llm.contract import LlmFileSettings
from police_archive.models import Category, Classification, Strict
from police_archive.network.site_rules import SiteRules, domains_of
from police_archive.network.url_policy import PolicyError, host_of, normalize_host, normalize_url

US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR GU VI AS MP".split()
)


_SETTING = r"^[^\s:]+:(low|medium|high|xhigh|max)$"  # MODEL:EFFORT


class ConfigError(Exception):
    """Configuration is missing, malformed or violates a hard limit."""


def _host(value: str) -> str:
    try:
        return normalize_host(value)
    except PolicyError as exc:
        raise ValueError(str(exc)) from exc


def _url(value: str) -> str:
    try:
        return normalize_url(value)
    except PolicyError as exc:
        raise ValueError(str(exc)) from exc


Host = Annotated[str, AfterValidator(_host)]
HttpsUrl = Annotated[str, AfterValidator(_url)]


class Mode(StrEnum):
    BACKFILL = "backfill"
    INCREMENTAL = "incremental"


class Limits(Strict):
    """Per-department budgets. Conservative defaults; every field has a hard ceiling."""

    max_pages: int = Field(40, ge=1)
    max_files: int = Field(100, ge=1)
    max_revisits: int = Field(200, ge=0)
    max_agent_steps: int = Field(60, ge=1)
    max_page_bytes: int = Field(3_000_000, ge=1_000)
    max_download_bytes: int = Field(50_000_000, ge=1_000)
    # Larger files wait until the end of the department, and are taken up to this size.
    max_large_file_bytes: int = Field(250_000_000, ge=1_000)
    max_department_bytes: int = Field(1_000_000_000, ge=1_000)
    token_budget: int = Field(300_000, ge=1_000)
    agent_timeout_seconds: float = Field(1800, gt=0)
    request_timeout_seconds: float = Field(60, gt=0)
    download_timeout_seconds: float = Field(300, gt=0)
    max_retries: int = Field(2, ge=0)
    max_redirects: int = Field(5, ge=0)
    max_retry_after_seconds: float = Field(120, ge=0)
    min_request_interval_seconds: float = Field(2.0, ge=0)

    @property
    def has_large_files(self) -> bool:
        return self.max_large_file_bytes > self.max_download_bytes

    def for_large_files(self) -> Limits:
        return self.model_copy(update={"max_download_bytes": self.max_large_file_bytes})


UNLIMITED = sys.maxsize
_WORK_LIMITS = (
    "max_pages", "max_files", "max_revisits", "max_agent_steps", "token_budget",
    "agent_timeout_seconds",
)


def without_work_limits(limits: Limits, token_ceiling: int | None) -> Limits:
    """The agent may work as long as it wants, up to run.token_ceiling. Sizes and pacing stay."""
    lifted: dict[str, float] = dict.fromkeys(_WORK_LIMITS, UNLIMITED)
    if token_ceiling is not None:
        lifted["token_budget"] = token_ceiling
    return limits.model_copy(update=lifted)


# For this field a larger value is the more conservative one.
_FLOOR_FIELDS = frozenset({"min_request_interval_seconds"})


class LimitOverrides(Strict):
    max_pages: int | None = Field(None, ge=1)
    max_files: int | None = Field(None, ge=1)
    max_revisits: int | None = Field(None, ge=0)
    max_agent_steps: int | None = Field(None, ge=1)
    max_page_bytes: int | None = Field(None, ge=1_000)
    max_download_bytes: int | None = Field(None, ge=1_000)
    max_large_file_bytes: int | None = Field(None, ge=1_000)
    max_department_bytes: int | None = Field(None, ge=1_000)
    token_budget: int | None = Field(None, ge=1_000)
    agent_timeout_seconds: float | None = Field(None, gt=0)
    request_timeout_seconds: float | None = Field(None, gt=0)
    download_timeout_seconds: float | None = Field(None, gt=0)
    max_retries: int | None = Field(None, ge=0)
    max_redirects: int | None = Field(None, ge=0)
    max_retry_after_seconds: float | None = Field(None, ge=0)
    min_request_interval_seconds: float | None = Field(None, ge=0)


def _check_within(limits: Limits, hard: Limits, context: str) -> None:
    for name in Limits.model_fields:
        value, bound = getattr(limits, name), getattr(hard, name)
        exceeded = value < bound if name in _FLOOR_FIELDS else value > bound
        if exceeded:
            raise ConfigError(f"{context}: {name}={value} violates the hard limit {bound}")


class ThirdPartyHost(Strict):
    """A non-agency host an operator approved after seeing it linked from an official page."""

    host: Host
    linked_from: HttpsUrl


class Department(Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    state: str
    agency_type: str | None = Field(None, max_length=60)
    time_zone: str | None = Field(None, max_length=60)
    seed_urls: list[HttpsUrl] = Field(min_length=1)
    dataset_urls: list[HttpsUrl] = Field(default_factory=list)
    approved_hosts: list[Host] = Field(min_length=1)
    third_party_hosts: list[ThirdPartyHost] = Field(default_factory=list)
    collect_from: date | None = None
    collect_to: date | None = None
    limits: LimitOverrides = Field(default_factory=LimitOverrides)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.state not in US_STATES:
            raise ValueError(f"unknown US state or territory code: {self.state}")
        official = set(self.approved_hosts)
        for url in self.seed_urls:
            if host_of(url) not in official:
                raise ValueError(f"seed URL host is not in approved_hosts: {host_of(url)}")
        for entry in self.third_party_hosts:
            if host_of(entry.linked_from) not in official:
                raise ValueError(f"linked_from must be on an approved official host: {entry.host}")
        for url in self.dataset_urls:
            if host_of(url) not in self.allowed_hosts:
                raise ValueError(f"dataset URL host is not approved: {host_of(url)}")
        if self.collect_from and self.collect_to and self.collect_from > self.collect_to:
            raise ValueError("collect_from is after collect_to")
        return self

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(self.approved_hosts) | {entry.host for entry in self.third_party_hosts}


class DepartmentsFile(Strict):
    schema_version: Literal[1]
    departments: list[Department] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        ids = [department.id for department in self.departments]
        if len(ids) != len(set(ids)):
            raise ValueError("department ids must be unique")
        return self


class SecondLooks(Strict):
    """When a later run looks again at what an earlier one decided against."""

    # A backfill does not open a page with records again so soon. An incremental run always does.
    record_page_days: int = Field(0, ge=0)
    page_days: int = Field(30, ge=1)  # Doubles each time a page has nothing new,
    page_max_days: int = Field(365, ge=1)  # up to this.
    link_days: int = Field(180, ge=1)
    share: float = Field(0.2, gt=0, le=1)  # Of exploring_minutes, after everything that is new.


class ModelExperiment(Strict):
    """Which share of the departments gets another setting. See orchestration/experiment.py."""

    baseline: str = Field(pattern=_SETTING)  # Only a run with this setting takes part.
    shares: dict[Annotated[str, Field(pattern=_SETTING)], Annotated[float, Field(ge=0, le=1)]]

    @model_validator(mode="after")
    def _possible(self) -> Self:
        if self.baseline in self.shares:
            raise ValueError("the baseline gets what the shares leave, and has none of its own")
        if sum(self.shares.values()) > 0.9:
            raise ValueError("the shares leave less than a tenth for the baseline")
        return self


class RunSettings(Strict):
    workers: int = Field(2, ge=1)
    max_workers: int = Field(8, ge=1, le=64)
    no_limits: bool = False
    categories: list[Category] = Field(default_factory=lambda: list(Category), min_length=1)
    leave_out: list[Classification] = Field(default_factory=list)  # Within the categories.
    # Only note the address of these, for wayback/submit.py, instead of downloading the file.
    address_only: list[Classification] = Field(default_factory=list)
    # Take the agenda of a meeting only if it has no minutes, and none came within this many days.
    agendas_without_minutes_after_days: int | None = Field(None, ge=0)
    # For each department in one run, also with no_limits. The next run continues. None: no limit.
    # Working through the download queue and waiting for a plan limit do not count.
    exploring_minutes: int | None = Field(None, ge=1)
    # When a subscription reaches its limit, wait up to this long for the reset. 0: end the run.
    max_pause_minutes: int = Field(0, ge=0)
    second_looks: SecondLooks = Field(default_factory=SecondLooks)
    model_experiment: ModelExperiment | None = None
    # For each department in one run, when no_limits lifts its token_budget. None: no ceiling.
    token_ceiling: int | None = Field(3_000_000, ge=1_000)
    user_agent: str = Field("police-archive/0.1", pattern=r"^[\x20-\x7e]{3,200}$")

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.workers > self.max_workers:
            raise ValueError("workers exceeds max_workers")
        return self


class StorageSettings(Strict):
    archive_dir: Path = Path("data/archive")
    quarantine_dir: Path = Path("data/quarantine")
    staging_dir: Path = Path("data/staging")
    reviews_dir: Path = Path("data/reviews")  # Verdicts about call logs.
    max_total_bytes: int = Field(20_000_000_000, ge=1_000)

    @model_validator(mode="after")
    def _separate(self) -> Self:
        roots = [self.archive_dir, self.quarantine_dir, self.staging_dir, self.reviews_dir]
        resolved = [root.absolute() for root in roots]
        for index, first in enumerate(resolved):
            for second in resolved[index + 1 :]:
                if first.is_relative_to(second) or second.is_relative_to(first):
                    raise ValueError("archive, quarantine, staging and reviews must not overlap")
        return self


class ServiceSettings(Strict):
    """Internal service locations. These are private Docker network names, not web URLs."""

    gateway_url: str = Field("http://gateway:8080", pattern=r"^http://[a-z0-9.-]+:\d+$")
    # One broker per provider and backend. The placeholders are filled from the LLM selection.
    llm_broker_url: str = Field(
        "http://llm-{provider}-{backend}:8081", pattern=r"^http://[a-z0-9.{}-]+:\d+$"
    )
    lookup_url: str = Field("http://lookup:8084", pattern=r"^http://[a-z0-9.-]+:\d+$")
    clamd_socket: Path = Path("/run/clamd/clamd.sock")
    max_definition_age_hours: float = Field(72, gt=0)
    processor_timeout_seconds: float = Field(1200, gt=0)


class ScoutSettings(Strict):
    """Budgets for looking at one department. run.no_limits does not lift them."""

    max_pages: int = Field(20, ge=1, le=60)
    max_files: int = Field(10, ge=0, le=50)  # Only the start is read, and nothing is kept.
    max_file_bytes: int = Field(20_000_000, ge=1_000)
    max_turns: int = Field(30, ge=1, le=100)
    token_budget: int = Field(250_000, ge=1_000, le=1_000_000)
    timeout_seconds: float = Field(900, gt=0, le=7200)


SearchProvider = Literal["brave", "tavily", "exa", "youcom", "serper"]


class FinderSettings(Strict):
    """Budgets for finding one agency's website. run.no_limits does not lift them."""

    folder: Path = Path("data/finder")  # Holds agencies.json and results/.

    # For one run: --search. "auto" takes one that has a key, and stays with it. "free" goes
    # through free_searches, and on to the next one when a free allowance is used up.
    search: SearchProvider | Literal["auto", "free"] = "auto"
    # Only services that stop when nothing is left. Those that renew monthly come first.
    free_searches: list[SearchProvider] = Field(
        ["tavily", "exa", "youcom", "serper"], min_length=1
    )
    max_searches: int = Field(4, ge=1, le=20)
    max_pages: int = Field(6, ge=1, le=30)
    max_turns: int = Field(10, ge=1, le=50)
    token_budget: int = Field(60_000, ge=1_000, le=500_000)
    timeout_seconds: float = Field(600, gt=0, le=3600)
    # Enforced by the lookup service until it restarts, because each search can cost money.
    search_ceiling: int | None = Field(1_000, ge=1)  # None: no ceiling.


class WaybackSettings(Strict):
    """For submitting public addresses to the Wayback Machine. See wayback/submit.py."""

    # Records that tie private people to an address, a call or a debt are better chosen on purpose:
    # a copy there is public for good, also if the town removes its own.
    categories: list[Category] = Field(
        default_factory=lambda: [Category.MEETINGS, Category.RESIDENTS, Category.NEWS,
                                 Category.ACCOUNTABILITY, Category.NEWSLETTERS],
        min_length=1,
    )
    leave_out: list[Classification] = Field(  # Within the categories.
        default_factory=lambda: [Classification.UNSOLVED_CASE])
    # What comes first. The list is longer than what one account can submit in weeks, so the order
    # decides what gets there. Kinds that are not named come last.
    order: list[Classification] = Field(default_factory=lambda: [
        Classification.CRITICAL_INCIDENT_REVIEW, Classification.USE_OF_FORCE_RECORD,
        Classification.COMPLAINT_RECORD, Classification.OVERSIGHT_REPORT,
        Classification.STOP_DATA, Classification.SURVEILLANCE_RECORD,
        Classification.COMMUNITY_INPUT, Classification.RESIDENT_SURVEY,
        Classification.SERVICE_REQUESTS, Classification.CRIME_ALERT,
        Classification.MEETING_MINUTES, Classification.MEETING_TRANSCRIPT,
        Classification.NEWSLETTER, Classification.MANAGER_REPORT,
        Classification.NEWS_RELEASE, Classification.MEETING_AGENDA,
        Classification.MEETING_PACKET])
    # Each department gets so many before any gets more, because a few have thousands.
    department_round: int = Field(100, ge=1)
    # The documented limits for one account are 7 captures a minute and 5 GB a day.
    captures_per_minute: float = Field(3, gt=0, le=7)
    max_active: int = Field(2, ge=1, le=12)
    max_daily_bytes: int = Field(4_500_000_000, ge=1_000_000, le=5_000_000_000)
    keep_days: int = Field(3650, ge=1)  # A copy that is newer than this is enough.


def _domain(value: str) -> str:
    try:
        return normalize_host(value)  # At least two labels, so never a whole ending such as "com".
    except PolicyError as exc:
        raise ValueError(exc.detail) from exc


def _is_state(domain: str) -> bool:
    """Such as in.gov and state.tx.us, where many towns have their websites."""
    name, _, ending = domain.removeprefix("state.").partition(".")
    return name.upper() in US_STATES and ending in ("gov", "us")


class Settings(Strict):
    schema_version: Literal[1]
    # Companies that keep the robots.txt of their customers' websites on their own hosts. Only for
    # that file, a redirect to a host below these domains is followed.
    robots_domains: list[Annotated[str, AfterValidator(_domain)]] = Field(default_factory=list)
    # Hosts that a department may use without being named one by one. See network/site_rules.py.
    own_subdomains: bool = False
    meeting_services: list[Annotated[str, AfterValidator(_domain)]] = Field(default_factory=list)
    llm: LlmFileSettings = Field(default_factory=LlmFileSettings)
    run: RunSettings = Field(default_factory=RunSettings)
    limits: Limits = Field(default_factory=Limits)
    hard_limits: Limits
    storage: StorageSettings = Field(default_factory=StorageSettings)
    services: ServiceSettings = Field(default_factory=ServiceSettings)
    scout: ScoutSettings = Field(default_factory=ScoutSettings)
    finder: FinderSettings = Field(default_factory=FinderSettings)
    wayback: WaybackSettings = Field(default_factory=WaybackSettings)


class Configuration(BaseModel):
    """Both files, cross-validated."""

    settings: Settings
    departments: list[Department]

    def limits_for(self, department: Department) -> Limits:
        overrides = department.limits.model_dump(exclude_none=True)
        merged = Limits(**(self.settings.limits.model_dump() | overrides))
        _check_within(merged, self.settings.hard_limits, f"department {department.id}")
        return merged

    def department(self, department_id: str) -> Department | None:
        return next((d for d in self.departments if d.id == department_id), None)

    def site_rules(self) -> dict[str, SiteRules]:
        """For every department. Worked out together, because a domain that other departments have
        their websites below, such as that of a state, belongs to none of them alone."""
        below: set[str] = set()
        for department in self.departments:
            own = domains_of(department.approved_hosts)
            parents = {
                domain.split(".", count)[-1]
                for domain in own for count in range(1, domain.count("."))
            }
            below |= parents - own
        return {
            department.id: SiteRules(
                approved=frozenset(department.approved_hosts),
                third_party=frozenset(entry.host for entry in department.third_party_hosts),
                own_domains=frozenset(
                    domain for domain in domains_of(department.approved_hosts) - below
                    if not _is_state(domain)
                ) if self.settings.own_subdomains else frozenset(),
                services=frozenset(self.settings.meeting_services),
            )
            for department in self.departments
        }

    def policy_fingerprint(self) -> str:
        """Hash of everything the gateway enforces, to detect gateway/collector drift."""
        departments = {
            d.id: {
                "hosts": sorted(d.allowed_hosts),
                "limits": self.limits_for(d).model_dump(mode="json"),
            }
            for d in self.departments
        }
        policy = {
            "departments": departments, "robots_domains": sorted(self.settings.robots_domains),
            "own_subdomains": self.settings.own_subdomains,
            "meeting_services": sorted(self.settings.meeting_services),
        }
        encoded = json.dumps(policy, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


def _load_yaml(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read configuration {path}: {exc.strerror}") from exc
    try:
        return yaml.safe_load(text)  # JSON files are valid input too: YAML is a superset.
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc


def _parse[T: BaseModel](model: type[T], path: Path) -> T:
    try:
        return model.model_validate(_load_yaml(path))
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, error['loc'])) or '(root)'}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)
        )
        raise ConfigError(f"{path}: {problems}") from exc


def load_settings(path: Path) -> Settings:
    settings = _parse(Settings, path)
    _check_within(settings.limits, settings.hard_limits, "limits")
    return settings


def load_configuration(settings_path: Path, departments_path: Path) -> Configuration:
    configuration = Configuration(
        settings=load_settings(settings_path),
        departments=_parse(DepartmentsFile, departments_path).departments,
    )
    for department in configuration.departments:
        configuration.limits_for(department)
    return configuration
