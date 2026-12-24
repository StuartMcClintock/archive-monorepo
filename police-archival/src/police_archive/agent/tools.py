"""The complete tool surface offered to the model.

Tools take opaque ids of links and pages the collector has already seen. There is deliberately no
way for the model to supply a URL, hostname, path, header or command.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError

from police_archive.models import Strict

LinkId = Annotated[str, Field(pattern=r"^L\d{1,6}$", description="A link id such as L12.")]
PageId = Annotated[str, Field(pattern=r"^P\d{1,5}$", description="A page id such as P3.")]


class FetchPage(Strict):
    """Open a link as a webpage to look for call logs, archives or datasets."""

    link_id: LinkId


class ListLinks(Strict):
    """Show more links from a page that was already fetched."""

    page_id: PageId
    offset: int = Field(0, ge=0, le=10_000)


class CheckArchive(Strict):
    """Report whether a link's URL has already been archived, and which versions exist."""

    link_id: LinkId


class DownloadDocument(Strict):
    """Download a relevant record file, or a page that is itself a call log.

    Suggest the period that the file covers whenever there are clues: the link text, filename, row
    or heading, or the pages that led here ("2026", then "Quarter 1"). Say in coverage_basis which
    clues you used. The application compares this with the dates inside the file and decides how
    certain it is. Give a publication date only when it is written in the link's own words.
    """

    link_id: LinkId
    classification: Literal[
        "calls_for_service_log",
        "dispatch_log",
        "cad_records",
        "calls_for_service_dataset",
        "combined_incident_call_log",
    ]
    coverage_start: date | None = None
    coverage_end: date | None = None
    coverage_basis: str | None = Field(default=None, max_length=200)
    publication_date: date | None = None


class RegisterSource(Strict):
    """Remember a page that lists call records, so later incremental runs revisit it."""

    link_id: LinkId


class RequestDomainApproval(Strict):
    """Ask a person to review an unapproved external site that appears to host call records."""

    link_id: LinkId
    reason: str = Field(max_length=300)


class ReportUnsupported(Strict):
    """Record a relevant source that these tools cannot collect, such as a search form."""

    link_id: LinkId
    reason: str = Field(max_length=300)


class FinishCollection(Strict):
    """End the collection when no relevant links remain or no progress is possible."""

    summary: str = Field(max_length=500)


TOOLS: dict[str, type[BaseModel]] = {
    "fetch_page": FetchPage,
    "list_links": ListLinks,
    "check_archive": CheckArchive,
    "download_document": DownloadDocument,
    "register_source": RegisterSource,
    "request_domain_approval": RequestDomainApproval,
    "report_unsupported": ReportUnsupported,
    "finish_collection": FinishCollection,
}


class InvalidToolCall(Exception):
    pass


def parse_call(
    name: str, arguments: Any, tools: Mapping[str, type[BaseModel]] = TOOLS
) -> BaseModel:
    model = tools.get(name)
    if model is None:
        raise InvalidToolCall("unknown tool")
    try:
        return model.model_validate(arguments)
    except ValidationError as exc:
        fields = {".".join(map(str, error["loc"])) or "arguments" for error in exc.errors()}
        raise InvalidToolCall(f"invalid arguments: {', '.join(sorted(fields))}") from exc


def tool_definitions(tools: Mapping[str, type[BaseModel]] = TOOLS) -> list[dict[str, Any]]:
    """Provider-neutral definitions, in a fixed order."""
    definitions = []
    for name, model in tools.items():
        schema = model.model_json_schema()
        description = " ".join(schema.pop("description", "").split())
        definitions.append({"name": name, "description": description, "schema": schema})
    return definitions
