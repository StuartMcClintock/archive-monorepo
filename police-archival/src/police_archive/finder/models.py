"""What the registry hands to the finder, and what the finder hands back."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from police_archive.config import US_STATES
from police_archive.models import Strict


class Agency(Strict):
    ori: str = Field(pattern=r"^[A-Z0-9]{7,9}$")
    name: str = Field(min_length=1, max_length=200)
    type: str = Field(max_length=60)
    place: str = Field(max_length=200)
    counties: str | None = Field(None, max_length=300)
    state: str = Field(pattern="^(" + "|".join(sorted(US_STATES)) + ")$")
    rejected_hosts: list[str] = Field(default_factory=list, max_length=200)


class AgencyList(Strict):
    schema_version: Literal[1]
    agencies: list[Agency] = Field(min_length=1, max_length=5_000)


class Proposal(Strict):
    ori: str
    url: str  # The website's front page.
    evidence_url: str  # The page that was opened.
    title: str
    basis: str  # The model's words. Shown to the reviewer, never acted on.
    search: str | None = None  # The search provider that found it.
    # Read from the page by ordinary code. The registry checks the website again by itself.
    names_place: bool
    names_state: bool


class NotFound(Strict):
    ori: str
    reason: str


class FinderResults(Strict):
    schema_version: Literal[1] = 1
    run_id: str
    started_at: str
    model: str
    searches: dict[str, int] = Field(default_factory=dict)  # Answered, of each search provider.
    tokens: int = 0
    stopped_by: str | None = None  # Why the rest of the list was not tried.
    proposals: list[Proposal] = Field(default_factory=list)
    not_found: list[NotFound] = Field(default_factory=list)
