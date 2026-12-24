"""One search for one agency: what was found, what the model sees, and what each call may do."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any, Protocol

from bs4 import BeautifulSoup
from pydantic import BaseModel

from police_archive.agent.tools import InvalidToolCall, parse_call
from police_archive.config import FinderSettings, Limits
from police_archive.fetch.client import FetchError
from police_archive.fetch.html import charset_of, parse_page
from police_archive.fetch.retry import Sleep, with_retries
from police_archive.finder import tools
from police_archive.finder.models import Agency, Proposal
from police_archive.finder.places import names_place, names_state
from police_archive.llm.base import MAX_OBSERVATION_CHARS
from police_archive.network.url_policy import host_of
from police_archive.util import clean_metadata

# Another search cannot help until a person acts, so these end the whole batch.
FATAL = frozenset(
    {
        "search_ceiling", "search_key_refused", "search_quota", "no_search_key",
        "lookup_unavailable", "unknown_result",
    }
)
MAX_TEXT = 200_000


class Lookup(Protocol):
    searches: Counter[str]

    @property
    def provider(self) -> str | None: ...

    async def search(self, query: str) -> list[dict[str, str]]: ...

    async def open(self, result: str) -> tuple[str, str | None, bytes]: ...


@dataclass
class Result:
    id: str
    url: str
    title: str
    description: str
    search: str | None = None  # The provider that found it.
    status: str = "new"  # Then "opened", or the reason why it could not be opened.
    page: dict[str, Any] | None = None


class LookupStopped(Exception):
    """Searching is not possible for any agency at the moment."""


class FinderSession:
    def __init__(
        self,
        agency: Agency,
        budget: FinderSettings,
        limits: Limits,
        lookup: Lookup,
        sleep: Sleep,
    ) -> None:
        self.finished = False
        self.proposal: Proposal | None = None
        self.reason: str | None = None
        self.search_failed = False
        self.results: dict[str, Result] = {}
        self._agency = agency
        self._budget = budget
        self._limits = limits
        self._lookup = lookup
        self._sleep = sleep
        self._queries: list[str] = []
        self._opened = 0

    def progress(self) -> Hashable:
        return len(self.results), self._opened

    async def execute(self, name: str, arguments: Any) -> dict[str, Any]:
        try:
            call = parse_call(name, arguments, tools.TOOLS)
        except InvalidToolCall as exc:
            return {"tool": name[:64], "ok": False, "result": str(exc)}
        ok, result = await self._dispatch(call)
        target = getattr(call, "result_id", None)
        return {"tool": name, "target": target, "ok": ok, "result": result}

    async def _dispatch(self, call: BaseModel) -> tuple[bool, str]:
        if isinstance(call, tools.GiveUp):
            self.finished, self.reason = True, clean_metadata(call.reason)
            return True, "finished"
        if isinstance(call, tools.SearchWeb):
            return await self._search(call.query)
        result = self.results.get(getattr(call, "result_id", ""))
        if result is None:
            return False, "unknown_result_id"
        if isinstance(call, tools.OpenResult):
            return await self._open(result)
        if isinstance(call, tools.ProposeWebsite):
            return self._propose(result, call.basis)
        return False, "unknown_tool"

    async def _search(self, query: str) -> tuple[bool, str]:
        query = clean_metadata(query, 200) or ""
        if query.lower() in (earlier.lower() for earlier in self._queries):
            return False, "already_searched"
        if len(self._queries) >= self._budget.max_searches:
            return False, "search_budget_exhausted"
        self._queries.append(query)
        try:
            found = await with_retries(
                lambda: self._lookup.search(query), self._limits, self._sleep
            )
        except FetchError as exc:
            self.search_failed = True
            return False, self._failed(exc)
        known = {result.url for result in self.results.values()}
        fresh = [
            item
            for item in found
            if item["url"] not in known
            and _bare(host_of(item["url"])) not in map(_bare, self._agency.rejected_hosts)
        ]
        for item in fresh:
            self.results[item["id"]] = Result(
                item["id"],
                item["url"],
                clean_metadata(item["title"], 200) or "",
                clean_metadata(item["description"], 400) or "",
                self._lookup.provider,
            )
        return True, f"new_results:{len(fresh)}"

    async def _open(self, result: Result) -> tuple[bool, str]:
        if result.status != "new":
            return False, "already_tried"
        if self._opened >= self._budget.max_pages:
            return False, "page_budget_exhausted"
        self._opened += 1
        try:
            final_url, content_type, data = await with_retries(
                lambda: self._lookup.open(result.id), self._limits, self._sleep
            )
        except FetchError as exc:
            result.status = self._failed(exc)
            return False, result.status
        result.status, result.url = "opened", final_url
        parsed = parse_page(data, final_url, content_type)
        text = f"{parsed.title} {_text(data, content_type)}"
        result.page = {
            "title": parsed.title,
            "excerpt": parsed.excerpt,
            "names_the_place": names_place(text, self._agency.place),
            "names_the_state": names_state(text, self._agency.state),
        }
        return True, "opened"

    def _propose(self, result: Result, basis: str) -> tuple[bool, str]:
        if result.status == "new":
            return False, "open_the_result_first"
        host = host_of(result.url)
        if _bare(host) in map(_bare, self._agency.rejected_hosts):  # After a redirect.
            return False, "a_person_rejected_this_website"
        page = result.page or {}
        self.proposal = Proposal(
            ori=self._agency.ori,
            url=f"https://{host}/",
            evidence_url=result.url,
            title=page.get("title") or result.title,
            basis=clean_metadata(basis) or "",
            search=result.search,
            names_place=page.get("names_the_place", False),
            names_state=page.get("names_the_state", False),
        )
        self.finished = True
        return True, "proposed"

    @staticmethod
    def _failed(error: FetchError) -> str:
        if error.code in FATAL:
            raise LookupStopped(error.code) from error
        return error.code

    def observation(self, turns_left: int, results: list[dict[str, Any]]) -> str:
        agency = self._agency
        value = {
            "agency": {
                "name": agency.name,
                "type": agency.type,
                "place": agency.place,
                "counties": agency.counties,
                "state": agency.state,
            },
            "remaining": {
                "turns": turns_left,
                "searches": self._budget.max_searches - len(self._queries),
                "pages": self._budget.max_pages - self._opened,
            },
            "searches_so_far": self._queries,
            "results": [
                {
                    "id": item.id,
                    "url": item.url[:300],
                    "title": item.title,
                    "description": item.description,
                    "status": item.status,
                    "page": item.page,
                }
                for item in self.results.values()
            ],
            "results_of_last_turn": results,
        }
        while True:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if len(text) <= MAX_OBSERVATION_CHARS or not value["results"]:
                return text
            value["results"].pop()  # type: ignore[attr-defined]


def _bare(host: str) -> str:
    return host.lower().removeprefix("www.")


def _text(data: bytes, content_type: str | None) -> str:
    try:
        soup = BeautifulSoup(data, "html.parser", from_encoding=charset_of(content_type))
        for node in soup(["script", "style", "template"]):
            node.decompose()
        return soup.get_text(" ", strip=True)[:MAX_TEXT]
    except (LookupError, RecursionError, AssertionError, ValueError):
        return ""
