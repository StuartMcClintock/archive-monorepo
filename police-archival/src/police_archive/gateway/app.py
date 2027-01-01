"""HTTP surface of the gateway: one fetch route and a health check.

A second port, on the browser's private network only, is the browser's way out. It tunnels to
approved hosts at public addresses and refuses everything else.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from police_archive.config import ConfigError, Configuration, load_configuration
from police_archive.gateway.browser import BrowserUpstream
from police_archive.gateway.core import FetchRequest, GatewayCore, GatewayError, GatewayResponse
from police_archive.network.egress_proxy import MAX_HEADER_BYTES, EgressProxy
from police_archive.network.url_policy import HostsAndDomains
from police_archive.security.preflight import (
    SecurityConfigurationError,
    container_problems,
    require_live_opt_in,
)

META_HEADER = "x-archive-meta"
MAX_REQUEST_BYTES = 16_384
# This container's name on the browser's network only, so that the collector cannot use the proxy.
SITE_PROXY_HOST, SITE_PROXY_PORT = "site-proxy", 8082


def error_response(error: GatewayError) -> JSONResponse:
    return JSONResponse(
        {
            "code": error.code,
            "detail": error.detail,
            "url": error.url,
            "upstream_status": error.upstream_status,
            "retry_after": error.retry_after,
            "retryable": error.retryable,
        },
        status_code=502 if error.retryable else 403,
    )


def _encode_meta(result: GatewayResponse) -> bytes:
    meta = {
        "final_url": result.final_url,
        "redirects": result.redirects,
        "not_modified": result.not_modified,
        "content_type": result.content_type,
        "content_disposition": result.content_disposition,
        "content_length": result.content_length,
        "etag": result.etag,
        "last_modified": result.last_modified,
        "waited": round(result.waited, 2),
    }
    return base64.b64encode(json.dumps(meta).encode())


class FetchResponse(Response):
    """Runs the whole upstream exchange inside one ASGI call.

    Upstream connections and deadlines are bound to the task that opened them, so they must not
    be opened in the route handler and drained by a different streaming task.
    """

    def __init__(self, core: GatewayCore, request: FetchRequest) -> None:
        super().__init__()
        self._core = core
        self._request = request

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        try:
            async with self._core.fetch(self._request) as result:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"content-type", b"application/octet-stream"),
                            (META_HEADER.encode(), _encode_meta(result)),
                        ],
                    }
                )
                started = True
                async for chunk in result.body:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except GatewayError as exc:
            if started:
                # Raising aborts the chunked response, so the collector sees a truncated transfer
                # instead of a short file that looks complete.
                raise
            await error_response(exc)(scope, receive, send)


@asynccontextmanager
async def site_proxy(configuration: Configuration) -> AsyncIterator[None]:
    settings, rules = configuration.settings, configuration.site_rules().values()
    allowed = HostsAndDomains(
        frozenset[str]().union(*(d.allowed_hosts for d in configuration.departments)),
        frozenset[str](settings.robots_domains).union(
            settings.meeting_services, *(rule.own_domains for rule in rules)),
    )
    server = await asyncio.start_server(
        EgressProxy(allowed).handle, SITE_PROXY_HOST, SITE_PROXY_PORT, limit=MAX_HEADER_BYTES
    )
    try:
        yield
    finally:
        server.close()  # Without waiting: the browser may keep idle tunnels open.


def create_app(
    configuration: Configuration,
    core: GatewayCore,
    lifespan: Callable[[Starlette], AbstractAsyncContextManager[None]] | None = None,
) -> Starlette:
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok", "policy": configuration.policy_fingerprint()})

    async def fetch(request: Request) -> Response:
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REQUEST_BYTES:
                return error_response(GatewayError("bad_request", "request too large"))
        try:
            parsed = FetchRequest.model_validate_json(bytes(body))
        except ValidationError:
            return error_response(GatewayError("bad_request", "invalid fetch request"))
        return FetchResponse(core, parsed)

    return Starlette(
        routes=[
            Route("/healthz", health, methods=["GET"]),
            Route("/v1/fetch", fetch, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    try:
        require_live_opt_in(os.environ)
        problems = container_problems()
        if problems:
            raise SecurityConfigurationError(problems)
        configuration = load_configuration(
            Path(os.environ.get("POLICE_ARCHIVE_SETTINGS", "/config/collection.yaml")),
            Path(os.environ.get("POLICE_ARCHIVE_DEPARTMENTS", "/config/departments.yaml")),
        )
    except (ConfigError, SecurityConfigurationError) as exc:
        sys.exit(f"gateway refused to start: {exc}")
    core = GatewayCore(configuration, BrowserUpstream())
    # Binds inside the container only; Compose publishes no ports.
    uvicorn.run(
        create_app(configuration, core, lambda _: site_proxy(configuration)),
        host="0.0.0.0",
        port=8080,
        access_log=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
