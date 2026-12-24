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

    def call(self, query: str, key: str) -> SearchCall: ...

    def items(self, answer: Any) -> list[dict[str, object]]:
        """Results with url, title and description, still unchecked."""


class Brave:
    """https://api-dashboard.search.brave.com/documentation"""

    refused = frozenset({401, 403})
    used_up = frozenset({402})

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
        return SearchCall(
            "POST",
            "https://api.tavily.com/search",
            {
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json.dumps(body).encode(),
        )

    def items(self, answer: Any) -> list[dict[str, object]]:
        return [
            {"url": item["url"], "title": item.get("title"), "description": item.get("content")}
            for item in answer["results"]
        ]


# In the order of preference when both have a key and nobody chose.
PROVIDERS: Mapping[SearchProvider, Provider] = {"brave": Brave(), "tavily": Tavily()}


def secret_name(provider: SearchProvider) -> str:
    return f"{provider}_api_key"
