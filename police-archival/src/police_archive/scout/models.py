"""The map that a scout leaves behind. The registry reads it, after which a person reviews it."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import Field

from police_archive.models import Strict
from police_archive.scout.tools import Access, ArchiveGap, DocumentKind, Updates


class FileReading(Strict):
    """What reading the start of a file led to. The file and its text are not kept."""

    read: bool
    by_ocr: bool = False
    problem: str | None = None  # Why it could not be read.
    format: str | None = None
    size: int | None = None
    detail: str | None = None  # Such as "pages:12". From the processor.


class Example(Strict):
    url: str
    label: str
    # Any of typical, oldest and newest. Empty: an example of no particular kind.
    roles: list[str] = Field(default_factory=list)
    chosen_by: Literal["model", "dates"] = "model"  # "dates": code compared the link labels.
    heading: str | None = None
    found_on: str | None = None  # The page with the link, which can be another than page_url.
    file: FileReading | None = None  # None: the scout did not try to open it.


# What a description rests on, the weakest first.
Basis = Literal["link", "page", "scanned_file", "file"]


class FoundDocuments(Strict):
    kind: DocumentKind
    # The model's words, for a person who classifies the records later. Never acted on.
    name: str
    description: str | None = None
    historical_interest: str | None = None
    archive_gap: ArchiveGap = "unknown"  # An estimate. Nobody looked in an archive.
    archive_gap_reason: str | None = None
    described_from: Basis = "link"
    # Whatever did not fit elsewhere, and what other calls said about the same series.
    notes: str | None = None
    other_descriptions: list[str] = Field(default_factory=list)
    page_url: str
    page_title: str
    examples: list[Example] = Field(default_factory=list)
    access: Access = "unknown"
    updates: Updates = "unknown"
    keeps_only_recent: bool = False
    # Read by ordinary code from the labels of similar links on the page, never from the model.
    oldest: date | None = None
    newest: date | None = None


class OutsideHost(Strict):
    host: str
    example_url: str
    linked_from: str
    label: str
    kind: DocumentKind | None = None  # None: a page of the department redirects there.
    name: str | None = None


class PageProblem(Strict):
    url: str
    code: str


class DepartmentMap(Strict):
    schema_version: Literal[1] = 1
    department_id: str
    name: str
    state: str
    run_id: str
    scouted_at: str
    model: str
    # "nothing_found" and "no_access" mean "look again later", not "does not exist". "partial" was
    # interrupted: what it holds is true, but there may be more.
    status: Literal["mapped", "nothing_found", "partial", "no_access", "failed"]
    stop_reason: str
    police_page: str | None = None
    police_page_title: str | None = None
    documents: list[FoundDocuments] = Field(default_factory=list)
    outside_hosts: list[OutsideHost] = Field(default_factory=list)
    problems: list[PageProblem] = Field(default_factory=list)
    files_opened: list[Example] = Field(default_factory=list)  # Also those of no finding.
    summary: str | None = None  # The model's words. Shown, never acted on.
    pages_opened: int = 0
    turns: int = 0
    tokens: int = 0
