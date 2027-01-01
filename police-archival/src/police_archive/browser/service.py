"""HTTP surface of the browser container. Only the gateway shares a network with it."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import sys
from collections.abc import AsyncIterator

import uvicorn
from pydantic import Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from police_archive.browser.cdp import BrowserError
from police_archive.browser.chromium import TABS, Chromium
from police_archive.models import Strict
from police_archive.security.preflight import container_problems, direct_route_problems

META_HEADER = "x-browser-meta"
PORT = 8083
MAX_TABS = 12  # As many as the limits in compose.yaml allow for.


class OpenRequest(Strict):
    url: str = Field(max_length=2048, pattern=r"^https://")
    name: str = Field(max_length=200, pattern=r"^[\x20-\x7e]+$")
    render: bool
    timeout: float = Field(gt=0, le=600)
    conditions: dict[str, str] = Field(default_factory=dict)


def _error(error: BrowserError) -> JSONResponse:
    return JSONResponse({"code": error.code, "detail": error.detail}, status_code=502)


class OpenResponse(Response):
    """Ends the visit as soon as the gateway hangs up, such as at its own deadline."""

    def __init__(self, chromium: Chromium, request: OpenRequest) -> None:
        super().__init__()
        self._chromium = chromium
        self._request = request

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        work = asyncio.create_task(self._visit(scope, receive, send))
        left = asyncio.create_task(_disconnected(receive))
        try:
            await asyncio.wait({work, left}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (work, left):
                task.cancel()
            results = await asyncio.gather(work, left, return_exceptions=True)
        if isinstance(results[0], Exception):
            raise results[0]

    async def _visit(self, scope: Scope, receive: Receive, send: Send) -> None:
        wanted, started = self._request, False
        try:
            async with self._chromium.open(
                wanted.url,
                name=wanted.name,
                render=wanted.render,
                timeout=wanted.timeout,
                conditions=wanted.conditions,
            ) as opened:
                meta = json.dumps(
                    {"status": opened.status, "headers": opened.headers, "waited": opened.waited}
                ).encode()
                headers = [(META_HEADER.encode(), base64.b64encode(meta))]
                await send({"type": "http.response.start", "status": 200, "headers": headers})
                started = True
                async for chunk in opened.body:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except BrowserError as exc:
            if started:
                raise  # Breaks the connection, so a partial file never looks complete.
            await _error(exc)(scope, receive, send)


async def _disconnected(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


def create_app(chromium: Chromium) -> Starlette:
    async def health(_: Request) -> Response:
        try:
            async with asyncio.timeout(20):
                return JSONResponse({"status": "ok", "browser": await chromium.check()})
        except BrowserError as exc:
            return _error(exc)
        except TimeoutError:
            return _error(BrowserError("timeout", "Chromium did not answer"))

    async def open_url(request: Request) -> Response:
        try:
            return OpenResponse(chromium, OpenRequest.model_validate_json(await request.body()))
        except ValidationError:
            return JSONResponse({"code": "bad_request", "detail": "invalid"}, status_code=400)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        yield
        await chromium.close()

    return Starlette(
        routes=[
            Route("/healthz", health, methods=["GET"]),
            Route("/v1/open", open_url, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def tabs_from(text: str) -> int:
    """BROWSER_TABS: how many addresses are open at once."""
    if not text:
        return TABS
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= MAX_TABS):
        raise ValueError(f"BROWSER_TABS must be a number from 1 to {MAX_TABS}")
    return int(text)


def main() -> None:
    if problems := container_problems() + direct_route_problems():
        sys.exit(f"browser refused to start: {'; '.join(problems)}")
    try:
        tabs = tabs_from(os.environ.get("BROWSER_TABS", ""))
    except ValueError as exc:
        sys.exit(f"browser refused to start: {exc}")
    chromium = Chromium(os.environ["CHROMIUM"], os.environ["SITE_PROXY"], tabs=tabs)
    uvicorn.run(
        create_app(chromium), host="0.0.0.0", port=PORT, access_log=False, server_header=False
    )


if __name__ == "__main__":
    main()
