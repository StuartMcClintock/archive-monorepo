"""Clients for the browser, converter, virus scanner and web search. Each is an isolated container or an outside API."""
import json
import socket
import struct

import httpx

MAX_RESPONSE = 80_000_000


class ServiceError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _exchange(client, method, url, **options):
    """Send a request to one of our containers and read a JSON answer of limited size."""
    try:
        with client.stream(method, url, **options) as response:
            body = bytearray()
            for chunk in response.iter_bytes(65536):
                body += chunk
                if len(body) > MAX_RESPONSE:
                    raise ServiceError("service_answer_too_large")
        answer = json.loads(body)
    except httpx.TimeoutException:
        raise ServiceError("service_timeout") from None
    except httpx.HTTPError as error:
        raise ServiceError("service_unavailable", type(error).__name__) from None
    except ValueError:
        raise ServiceError("service_bad_answer") from None
    if not isinstance(answer, dict):
        raise ServiceError("service_bad_answer")
    if response.status_code != 200:
        raise ServiceError(str(answer.get("code", "service_error"))[:60], str(answer.get("detail") or f"HTTP {response.status_code}")[:300])
    return answer


class Browser:
    def __init__(self, settings, transport=None):
        self.url = settings.browser_url
        self.client = httpx.Client(timeout=settings.browser_timeout_seconds, trust_env=False, transport=transport)

    def render(self, url, clicks=()):
        """Returns {final_url, status, title, html, downloads, notes}."""
        answer = _exchange(self.client, "POST", self.url + "/render", json={"url": url, "clicks": list(clicks)})
        if "code" in answer:  # the browser worked, but the page did not
            raise ServiceError(str(answer["code"])[:60], str(answer.get("detail", ""))[:300])
        if not isinstance(answer.get("html"), str) or not isinstance(answer.get("final_url"), str):
            raise ServiceError("service_bad_answer")
        # JSON can carry broken characters that cannot be stored; replace them here, once.
        answer["html"] = answer["html"].encode("utf-8", "replace").decode()
        return answer

    def healthy(self):
        return bool(_exchange(self.client, "GET", self.url + "/health"))


class Converter:
    def __init__(self, settings, transport=None):
        self.url = settings.converter_url
        self.client = httpx.Client(timeout=settings.converter_timeout_seconds, trust_env=False, transport=transport)

    def convert(self, path, kind):
        """Returns {status, tool, tool_version, markdown, document, limitations, pages}."""
        with open(path, "rb") as stream:
            return _exchange(self.client, "POST", f"{self.url}/convert", params={"type": kind}, content=stream)

    def healthy(self):
        return bool(_exchange(self.client, "GET", self.url + "/health"))


class Scanner:
    """ClamAV's clamd, over its INSTREAM protocol: the file is sent, so no folder is shared."""

    def __init__(self, settings):
        self.address = (settings.clamd_host, settings.clamd_port)
        self.timeout = settings.scan_timeout_seconds

    def scan(self, path):
        """Return None if clean, or the name of what was found."""
        with open(path, "rb") as stream:
            answer = self._ask(b"zINSTREAM\0", stream)
        if answer.endswith(" FOUND"):
            return answer.removeprefix("stream: ").removesuffix(" FOUND")[:200]
        if answer != "stream: OK":
            raise ServiceError("scan_failed", answer[:200])
        return None

    def healthy(self):
        return self._ask(b"zPING\0") == "PONG"

    def version(self):
        return self._ask(b"zVERSION\0")[:200]

    def _ask(self, command, stream=None):
        try:
            with socket.create_connection(self.address, self.timeout) as connection:
                connection.sendall(command)
                if stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        connection.sendall(struct.pack("!I", len(chunk)) + chunk)
                    connection.sendall(struct.pack("!I", 0))
                answer = b""
                while not answer.endswith(b"\0") and len(answer) < 4096:
                    part = connection.recv(4096)
                    if not part:
                        break
                    answer += part
        except OSError as error:
            raise ServiceError("scan_unavailable", type(error).__name__) from None
        return answer.rstrip(b"\0\n").decode("utf-8", "replace")


class BraveSearch:
    """Brave Search API. Requests leave through the egress proxy like all others."""
    URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, key, proxy_url, results, transport=None):
        self.results = results
        route = {"transport": transport} if transport else {"proxy": proxy_url}
        self.client = httpx.Client(timeout=30, trust_env=False, headers={"X-Subscription-Token": key, "Accept": "application/json"}, **route)

    def search(self, query):
        answer = _exchange(self.client, "GET", self.URL, params={"q": query[:380], "count": self.results, "country": "us"})
        web = answer.get("web")
        items = web.get("results") if isinstance(web, dict) else None
        found = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("url"), str):
                found.append({"url": item["url"], "title": str(item.get("title", ""))[:200], "description": str(item.get("description", ""))[:400]})
        return found[:self.results]


def build_search(settings, key):
    if settings.search.provider == "none" or not key:
        return None
    return BraveSearch(key, settings.network.proxy_url, settings.search.results)
