"""How the gateway asks the browser container to open an address."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpcore

from police_archive.browser.service import META_HEADER, PORT
from police_archive.network.connector import MAX_HEADER_BYTES, UpstreamError, UpstreamResponse

_CONDITIONS = ("If-None-Match", "If-Modified-Since")
# More than ever ask at once, so that they wait for a tab, where the browser measures it.
_MAX_CONNECTIONS = 64
_MARGIN_SECONDS = 15.0  # The browser reports its own timeout first.


class BrowserUpstream:
    def __init__(
        self,
        base_url: str = f"http://browser:{PORT}",
        pool: httpcore.AsyncConnectionPool | None = None,
    ) -> None:
        self._url = f"{base_url}/v1/open"
        self._pool = pool or httpcore.AsyncConnectionPool(max_connections=_MAX_CONNECTIONS)

    @asynccontextmanager
    async def open(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        *,
        render: bool = False,
    ) -> AsyncIterator[UpstreamResponse]:
        if method != "GET":
            raise UpstreamError("bad_request", "the browser only opens addresses")
        wanted = {
            "url": url,
            "name": headers["User-Agent"],
            "render": render,
            "timeout": timeout,
            "conditions": {name: headers[name] for name in _CONDITIONS if name in headers},
        }
        limits = {"connect": 10.0, "write": 10.0, "pool": timeout}
        limits["read"] = timeout + _MARGIN_SECONDS
        try:
            async with self._pool.stream(
                "POST",
                self._url,
                content=json.dumps(wanted).encode(),
                extensions={"timeout": limits},
            ) as response:
                if response.status != 200:
                    raise _refusal(await response.aread())
                sent = {name.decode().lower(): value for name, value in response.headers}
                raw = base64.b64decode(sent[META_HEADER])
                if len(raw) > MAX_HEADER_BYTES:
                    raise UpstreamError("headers_too_large", "upstream headers exceed the limit")
                meta = json.loads(raw)
                yield UpstreamResponse(
                    meta["status"], meta["headers"], response.aiter_stream(), meta["waited"]
                )
        except httpcore.TimeoutException as exc:
            raise UpstreamError("timeout", "the browser did not answer in time") from exc
        except (httpcore.NetworkError, httpcore.ProtocolError, OSError) as exc:
            raise UpstreamError("transport_error", f"browser: {type(exc).__name__}") from exc


def _refusal(body: bytes) -> UpstreamError:
    try:
        answer = json.loads(body)
        return UpstreamError(str(answer["code"]), str(answer["detail"]))
    except (ValueError, KeyError, TypeError):
        return UpstreamError("browser_failed", "unexpected answer from the browser container")
