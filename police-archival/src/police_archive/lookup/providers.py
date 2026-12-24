"""The web search services that the finder can choose from. Each has one fixed address and one key.

To add one: a class here, its name in SearchProvider, and its secret in both Compose files, the
preflight, and infrastructure/host. The tests name every place that is missing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode

from police_archive.config import SearchProvider

RESULTS_PER_SEARCH = 10


@dataclass(frozen=True)
class SearchCall:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None = None


class Provider(Protocol):
    refused: frozenset[int]  # The key is wrong.
    used_up: frozenset[int]  # The plan or a spending limit is reached.
    used_up_words: bytes  # The same, where the status alone does not say it. Lower case.

    def call(self, query: str, key: str) -> SearchCall: ...

    def items(self, answer: Any) -> list[dict[str, object]]:
        """Results with url, title and description, still unchecked."""


class Brave:
    """https://api-dashboard.search.brave.com/documentation"""

    refused = frozenset({401, 403})
    used_up = frozenset({402})
    used_up_words = b""

    def call(self, query: str, key: str) -> SearchCall:
        words = urlencode({"q": query, "count": RESULTS_PER_SEARCH, "country": "us"})
        return SearchCall(
            "GET",
            f"https://api.search.brave.com/res/v1/web/search?{words}",
            {
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "X-Subscription-Token": key,
            },
        )

    def items(self, answer: Any) -> list[dict[str, object]]:
        return (answer.get("web") or {}).get("results") or []


class Tavily:
    """https://docs.tavily.com/documentation/api-reference/endpoint/search"""

    refused = frozenset({401, 403})
    used_up = frozenset({432, 433})
    used_up_words = b""

    def call(self, query: str, key: str) -> SearchCall:
        body = {
            "query": query,
            "search_depth": "basic",  # One credit. "advanced" costs two.
            "auto_parameters": False,  # Could choose "advanced" by itself.
            "topic": "general",
            "country": "united states",
            "max_results": RESULTS_PER_SEARCH,
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        }
        return _post("https://api.tavily.com/search", {"Authorization": f"Bearer {key}"}, body)

    def items(self, answer: Any) -> list[dict[str, object]]:
        return [
            {"url": item["url"], "title": item.get("title"), "description": item.get("content")}
            for item in answer["results"]
        ]


class Exa:
    """https://exa.ai/docs/reference/search"""

    refused = frozenset({401, 403})
    used_up = frozenset({402})
    used_up_words = b""

    def call(self, query: str, key: str) -> SearchCall:
        body = {
            "query": query,
            "type": "lite",  # The cheapest. It rejects most other parameters.
            "numResults": RESULTS_PER_SEARCH,
            "userLocation": "US",
            "contents": {"highlights": True},  # Without it, a result has no description.
        }
        return _post("https://api.exa.ai/search", {"x-api-key": key}, body)

    def items(self, answer: Any) -> list[dict[str, object]]:
        return [
            {
                "url": item["url"],
                "title": item.get("title"),
                "description": " ... ".join(item.get("highlights") or []),
            }
            for item in answer["results"]
        ]


class YouCom:
    """https://you.com/docs/api-reference/search/v1-search"""

    refused = frozenset({401, 403})
    used_up = frozenset({402})
    used_up_words = b"spend_cap_exceeded"  # With 429, which otherwise means "too fast".

    def call(self, query: str, key: str) -> SearchCall:
        # Without "extraction", which can cost extra.
        body = {"query": query, "count": RESULTS_PER_SEARCH, "country": "US"}
        return _post("https://ydc-index.io/v1/search", {"X-API-Key": key}, body)

    def items(self, answer: Any) -> list[dict[str, object]]:
        return [
            {
                "url": item["url"],
                "title": item.get("title"),
                "description": item.get("description") or " ... ".join(item.get("snippets") or []),
            }
            for item in answer["results"].get("web") or []
        ]


class Serper:
    """Results of Google. It publishes no reference: this follows what open source clients send
    and the errors that their users report."""

    refused = frozenset({401, 403})
    used_up = frozenset({402})
    used_up_words = b"not enough credits"  # Reported with 400.

    def call(self, query: str, key: str) -> SearchCall:
        body = {"q": query, "num": RESULTS_PER_SEARCH, "gl": "us", "hl": "en"}
        return _post("https://google.serper.dev/search", {"X-API-KEY": key}, body)

    def items(self, answer: Any) -> list[dict[str, object]]:
        return [
            {"url": item["link"], "title": item.get("title"), "description": item.get("snippet")}
            for item in answer.get("organic") or []
        ]


def _post(url: str, credential: dict[str, str], body: dict[str, object]) -> SearchCall:
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
    }
    return SearchCall("POST", url, headers | credential, json.dumps(body).encode())


# In the order of preference for "auto". finder.free_searches has its own order.
PROVIDERS: Mapping[SearchProvider, Provider] = {
    "brave": Brave(),
    "tavily": Tavily(),
    "exa": Exa(),
    "youcom": YouCom(),
    "serper": Serper(),
}


def secret_name(provider: SearchProvider) -> str:
    return f"{provider}_api_key"
