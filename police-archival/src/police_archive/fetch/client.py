"""Collector-side client. The collector has no route to the internet except this gateway."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx

from police_archive.config import Limits

# Waiting for a pacing slot happens inside the gateway, so allow for it on top of the deadline.
_QUEUE_ALLOWANCE_SECONDS = 600.0


class FetchError(Exception):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        url: str | None = None,
        upstream_status: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.url = url
        self.upstream_status = upstream_status
        self.retry_after = retry_after
        self.retryable = retryable


@dataclass
class Fetched:
    final_url: str
    redirects: list[str] = field(default_factory=list)
    not_modified: bool = False
    content_type: str | None = None
    content_disposition: str | None = None
    content_length: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    waited: float = 0.0  # Seconds until the browser had a free tab.


class Fetcher(Protocol):
    def stream(
        self,
        department_id: str,
        url: str,
        kind: Literal["page", "document"],
        limits: Limits,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> Any:
        """Async context manager yielding (Fetched, async byte iterator)."""


class GatewayClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @classmethod
    def connect(cls, base_url: str) -> GatewayClient:
        # trust_env=False: proxy variables must not be able to redirect gateway traffic.
        return cls(httpx.AsyncClient(base_url=base_url, trust_env=False, follow_redirects=False))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def policy_fingerprint(self) -> str:
        try:
            response = await self._client.get("/healthz", timeout=10)
            response.raise_for_status()
            return str(response.json()["policy"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise FetchError("gateway_unavailable", type(exc).__name__) from exc

    @asynccontextmanager
    async def stream(
        self,
        department_id: str,
        url: str,
        kind: Literal["page", "document"],
        limits: Limits,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> AsyncIterator[tuple[Fetched, AsyncIterator[bytes]]]:
        page = kind == "page"
        size_limit = limits.max_page_bytes if page else limits.max_download_bytes
        deadline = limits.request_timeout_seconds if page else limits.download_timeout_seconds
        payload = {
            "department_id": department_id,
            "url": url,
            "kind": kind,
            "etag": etag,
            "last_modified": last_modified,
        }
        try:
            async with self._client.stream(
                "POST",
                "/v1/fetch",
                json=payload,
                timeout=httpx.Timeout(deadline, read=deadline + _QUEUE_ALLOWANCE_SECONDS),
            ) as response:
                if response.status_code != 200:
                    raise _error_from(await response.aread())
                fetched = _decode_meta(response.headers.get("x-archive-meta", ""))
                if fetched.content_length is not None and fetched.content_length > size_limit:
                    raise FetchError(
                        "response_too_large", f"declared size exceeds {size_limit} bytes", url=url
                    )
                yield fetched, _checked(
                    response.aiter_raw(), size_limit, fetched.content_length, url
                )
        except httpx.HTTPError as exc:
            # Includes truncated chunked bodies: an interrupted download is never a short file.
            raise FetchError(
                "interrupted", type(exc).__name__, url=url, retryable=True
            ) from exc


async def _checked(
    chunks: AsyncIterator[bytes], limit: int, declared: int | None, url: str
) -> AsyncIterator[bytes]:
    """Enforce the size limit again here, and compare against the origin's declared length."""
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise FetchError("response_too_large", f"body exceeds {limit} bytes", url=url)
        yield chunk
    if declared is not None and total != declared:
        raise FetchError(
            "interrupted", f"received {total} of {declared} bytes", url=url, retryable=True
        )


def _decode_meta(encoded: str) -> Fetched:
    try:
        return Fetched(**json.loads(base64.b64decode(encoded, validate=True)))
    except (ValueError, TypeError) as exc:
        raise FetchError("bad_gateway_response", "missing or invalid metadata") from exc


def _error_from(body: bytes) -> FetchError:
    try:
        data = json.loads(body)
        return FetchError(
            str(data["code"]),
            str(data["detail"]),
            url=data.get("url"),
            upstream_status=data.get("upstream_status"),
            retry_after=data.get("retry_after"),
            retryable=bool(data.get("retryable")),
        )
    except (ValueError, KeyError, TypeError):
        return FetchError("bad_gateway_response", "unreadable gateway error", retryable=True)
