"""Deterministic URL and hostname policy. No network access happens here."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from typing import Self
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_URL_LENGTH = 2048
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_FORBIDDEN_SUFFIXES = (
    ".localhost", ".local", ".internal", ".intranet", ".lan", ".home", ".corp", ".onion", ".arpa",
)


class PolicyError(Exception):
    """A request was refused by deterministic policy."""

    def __init__(self, code: str, detail: str, url: str | None = None) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.url = url


def normalize_host(host: str) -> str:
    """Return a lowercase ASCII DNS name, or raise. IP literals are always refused."""
    candidate = host.strip().lower()
    if not candidate or candidate.endswith("."):
        raise PolicyError("invalid_host", "empty host or trailing dot")
    try:
        ipaddress.ip_address(candidate.strip("[]"))
    except ValueError:
        pass
    else:
        raise PolicyError("ip_literal", "IP address hosts are not allowed")
    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise PolicyError("invalid_host", "host is not a valid DNS name") from exc
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or len(labels) < 2 or not all(_LABEL.match(x) for x in labels):
        raise PolicyError("invalid_host", "host is not a fully qualified DNS name")
    # Covers inet_aton spellings such as 127.1 and 0x7f.0.0.1.
    if re.fullmatch(r"\d+|0x[0-9a-f]*", labels[-1]):
        raise PolicyError("ip_literal", "numeric hosts are not allowed")
    if ascii_host.endswith(_FORBIDDEN_SUFFIXES):
        raise PolicyError("special_use_host", "special-use or local hostnames are not allowed")
    return ascii_host


def normalize_url(url: str) -> str:
    """Validate shape, scheme, port and host, and return a canonical HTTPS URL."""
    if len(url) > MAX_URL_LENGTH:
        raise PolicyError("url_too_long", f"URL exceeds {MAX_URL_LENGTH} characters")
    if "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise PolicyError("malformed_url", "whitespace, control character or backslash in URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise PolicyError("malformed_url", "URL could not be parsed") from exc
    if parts.scheme.lower() != "https":
        raise PolicyError("scheme_not_allowed", "only https URLs are allowed")
    if "@" in parts.netloc:
        raise PolicyError("userinfo_not_allowed", "credentials in URLs are not allowed")
    if port not in (None, 443):
        raise PolicyError("port_not_allowed", "only port 443 is allowed")
    host = normalize_host(parts.hostname or "")
    path = _quote_non_ascii(parts.path) or "/"
    return urlunsplit(("https", host, path, _quote_non_ascii(parts.query), ""))


def _quote_non_ascii(text: str) -> str:
    return "".join(
        char if char.isascii() else "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))
        for char in text
    )


class HostsAndDomains(frozenset[str]):
    """Exact hosts, and every host below some domains."""

    _below: tuple[str, ...]

    def __new__(cls, hosts: Iterable[str], domains: Iterable[str]) -> Self:
        made = super().__new__(cls, hosts)
        made._below = tuple(f".{domain}" for domain in domains)
        return made

    def __contains__(self, host: object) -> bool:
        return super().__contains__(host) or (
            isinstance(host, str) and host.endswith(self._below))

    def and_below(self, domains: Iterable[str]) -> Self:
        made = type(self)(self, domains)
        made._below += self._below
        return made


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


def resolve_reference(base: str, reference: str) -> str:
    """Resolve an untrusted href or Location value against a trusted base URL."""
    # Browsers trim surrounding whitespace and encode inner spaces; so do real CMS links.
    cleaned = reference.strip().replace(" ", "%20")
    try:
        return normalize_url(urljoin(base, cleaned))
    except ValueError as exc:
        raise PolicyError("malformed_url", "reference could not be resolved") from exc


def over_https(base: str, reference: str) -> str:
    """Agencies often link and redirect to themselves with http://. Only HTTPS is ever requested."""
    try:
        parts = urlsplit(urljoin(base, reference.strip()))
        if parts.scheme.lower() != "http":
            return reference
        # The port of HTTP, if it is named. Any other one is refused later.
        return urlunsplit(parts._replace(scheme="https", netloc=parts.netloc.removesuffix(":80")))
    except ValueError:
        return reference  # Refused later, as malformed.


def check_allowed(url: str, allowed_hosts: frozenset[str]) -> str:
    """Normalize a URL and require that its host is among the allowed ones."""
    normalized = normalize_url(url)
    host = host_of(normalized)
    if host not in allowed_hosts:
        raise PolicyError("host_not_approved", f"host not approved: {host}", normalized)
    return normalized
