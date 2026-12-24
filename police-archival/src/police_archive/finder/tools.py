"""The finder's complete tool surface. It has no way to name an address, only to pick a result."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

from police_archive.models import Strict

ResultId = Annotated[str, Field(pattern=r"^R\d{1,9}$", description="A result id such as R3.")]


class SearchWeb(Strict):
    """Search the web. New results are added to the observation."""

    query: str = Field(min_length=3, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")


class OpenResult(Strict):
    """Open one search result to see its title, an excerpt and which places it names."""

    result_id: ResultId


class ProposeWebsite(Strict):
    """Propose the website of an opened result as the official one. Ends the search."""

    result_id: ResultId
    basis: str = Field(min_length=3, max_length=300)


class GiveUp(Strict):
    """End the search without a proposal."""

    reason: str = Field(max_length=300)


TOOLS: dict[str, type[BaseModel]] = {
    "search_web": SearchWeb,
    "open_result": OpenResult,
    "propose_website": ProposeWebsite,
    "give_up": GiveUp,
}
