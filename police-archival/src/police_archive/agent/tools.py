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
# Written out, because a reference to an enum makes the schemas harder for some providers.
Kind = Literal[
    "calls_for_service_log",
    "dispatch_log",
    "cad_records",
    "calls_for_service_dataset",
    "combined_incident_call_log",
    "incident_log",
    "citation_log",
    "meeting_minutes",
    "meeting_transcript",
    "meeting_agenda",
    "meeting_packet",
    "resident_survey",
    "community_input",
    "service_requests",
    "news_release",
    "crime_alert",
    "unsolved_case",
    "use_of_force_record",
    "complaint_record",
    "stop_data",
    "critical_incident_review",
    "oversight_report",
    "surveillance_record",
    "newsletter",
    "manager_report",
    "property_sale_notice",
    "found_property_notice",
    "code_enforcement_record",
]
PagesAreRecords = Annotated[
    bool,
    Field(
        description="True only when each link leads to a web page that is itself one record, such "
        "as one news release. Never for a page that lists records."
    ),
]
MAX_SERIES = 100
_ID_OR_RANGE = r"L\d{1,6}(?:-L\d{1,6})?"
# One string, because the CLI backends accept only plain values.
LinkList = Annotated[
    str,
    Field(
        pattern=rf"^{_ID_OR_RANGE}(?:, ?{_ID_OR_RANGE})*$",
        max_length=1_000,
        description=f"Link ids and ranges, such as L12-L40, L44. At most {MAX_SERIES} links. Use a "
        "range only if the call is right for every link in it.",
    ),
]


class FetchPage(Strict):
    """Open a link as a webpage to look for records, archives or datasets."""

    link_id: LinkId


class ListLinks(Strict):
    """Show the next links of an open page, or go back to a page. One page per turn."""

    page_id: PageId


class CheckArchive(Strict):
    """Report whether a link's URL has already been archived, and which versions exist."""

    link_id: LinkId


class DownloadDocument(Strict):
    """Download one record: a file, or a page that is itself a record or a log.

    Suggest the period that the file covers whenever there are clues: the link text, filename, row
    or heading, or the pages that led here ("2026", then "Quarter 1"). Say in coverage_basis which
    clues you used. The application compares this with the dates inside the file and decides how
    certain it is. Give a publication date only when it is written in the link's own words.
    """

    link_id: LinkId
    classification: Kind
    pages_are_records: PagesAreRecords = False
    coverage_start: date | None = None
    coverage_end: date | None = None
    coverage_basis: str | None = Field(default=None, max_length=200)
    publication_date: date | None = None


class DownloadSeries(Strict):
    """Download many records of the same kind, such as the minutes of a year.

    The application reads the date of each one from the link's own words and from the file. Use
    download_document instead for a file whose period you have to suggest.
    """

    links: LinkList
    classification: Kind
    pages_are_records: PagesAreRecords = False


class SkipLinks(Strict):
    """Note that links are not wanted, so that they are not offered again."""

    links: LinkList
    # Not "reason": the CLI backends know one meaning for each field name.
    why: Literal[
        "not_a_record", "excluded_kind_of_record", "same_record_as_another_link",
        "category_not_wanted", "of_another_place", "other",
    ]


def expand_links(links: str) -> list[str]:
    """The ids in "L12-L14, L20", each once. Raises ValueError when there are too many."""
    found: dict[str, None] = {}
    for part in links.split(","):
        first, _, last = part.strip().partition("-")
        start = int(first[1:])
        end = int(last[1:]) if last else start
        if end - start >= MAX_SERIES:
            raise ValueError("too many links")
        found |= dict.fromkeys(f"L{number}" for number in range(start, end + 1))
    if not found or len(found) > MAX_SERIES:
        raise ValueError("no links, or too many")
    return list(found)


class RegisterSource(Strict):
    """Remember a page that lists records, so later incremental runs revisit it."""

    link_id: LinkId


class RequestDomainApproval(Strict):
    """Ask a person to review an unapproved external site that appears to host wanted records."""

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
    "download_series": DownloadSeries,
    "skip_links": SkipLinks,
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
