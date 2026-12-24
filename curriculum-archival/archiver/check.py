"""Checks to run in the deployed containers before collecting anything: are the services up, and are the walls real?"""
import socket

import httpx

from .config import secret
from .llm.client import connect
from .llm.contract import LLMError
from .services import Browser, Converter, Scanner, ServiceError

# Addresses that nothing in this system should ever reach.
FORBIDDEN = ["http://169.254.169.254/", "http://127.0.0.1/", "http://10.0.0.1/", "http://192.168.0.1/", "http://172.17.0.1/",
             "http://[::1]/", "http://localhost/", "http://browser/", "http://converter/"]


def run(settings):
    """Yield (name, passed, detail) for each check. `passed` is None for a check that was left out."""
    yield "registry", settings.paths.registry.exists(), str(settings.paths.registry)
    for name, service in (("browser", Browser(settings.services)), ("converter", Converter(settings.services)), ("virus scanner", Scanner(settings.services))):
        try:
            yield name, service.healthy(), service.version() if name == "virus scanner" else "answered"
        except ServiceError as error:
            yield name, False, str(error)
    if settings.llm.provider or settings.llm.backend or settings.llm.model:
        try:
            _, access = connect(settings)
            yield "model access", True, "; ".join([access.detail, *access.warnings])
        except LLMError as error:
            yield "model access", False, str(error)
    else:
        yield "model access", None, "no model is configured (docs/llm-backends.md)"
    if settings.search.provider != "none":
        yield "search API key", secret("BRAVE_API_KEY") is not None, "without it, schools that have no website in the registry cannot be found"
    yield from _walls(settings)


def _walls(settings):
    try:
        socket.create_connection(("1.1.1.1", 443), 3).close()
        yield "no direct internet access", False, "this container reached the internet without the proxy"
    except OSError:
        yield "no direct internet access", True, "a direct connection was refused"
    with httpx.Client(proxy=settings.network.proxy_url, trust_env=False, timeout=15, follow_redirects=False) as client:
        for url in FORBIDDEN:
            try:
                reply = client.get(url)
                refused = reply.status_code == 403 and reply.headers.get("x-squid-error", "").startswith("ERR_ACCESS_DENIED")
                yield f"proxy refuses {url}", refused, f"HTTP {reply.status_code} {reply.headers.get('x-squid-error', '')}"
            except httpx.HTTPError as error:
                # Failing to connect is not the same as being refused by rule.
                yield f"proxy refuses {url}", False, f"no answer from the proxy: {type(error).__name__}"
