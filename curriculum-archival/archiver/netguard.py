"""Decide whether a URL may be requested at all. Standard library only: the browser container uses this file too.

This checks the text of a URL. It cannot see which address a name resolves to, and a browser follows
redirects without asking, so the egress proxy and the VM firewall must also refuse private addresses.
"""
import ipaddress
import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

PORTS = {"http": 80, "https": 443}
MAX_LENGTH = 4096
LOCAL_NAMES = ("localhost", "local", "internal", "intranet", "lan", "home", "corp", "private", "home.arpa", "localdomain")
TRACKING = re.compile(r"utm_\w+|fbclid|gclid|mc_[ce]id|_ga", re.I)


class BlockedURL(ValueError):
    """The URL must not be requested."""


def check_url(url) -> str:
    """Return a normalized URL without its fragment, or raise BlockedURL."""
    if not isinstance(url, str) or not url.strip():
        raise BlockedURL("empty URL")
    url = url.strip()
    if len(url) > MAX_LENGTH:
        raise BlockedURL("URL is too long")
    if "\\" in url or re.search(r"[\x00-\x1f\x7f]", url):
        raise BlockedURL("URL contains a backslash or control character")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as error:
        raise BlockedURL(f"malformed URL: {error}") from None
    scheme = parts.scheme.lower()
    if scheme not in PORTS:
        raise BlockedURL(f"scheme {scheme or 'missing'!r} is not allowed")
    if "@" in parts.netloc:
        raise BlockedURL("URL contains credentials")
    if not host:
        raise BlockedURL("URL has no host")
    if port not in (None, 80, 443):
        raise BlockedURL(f"port {port} is not allowed")
    host = check_host(host)
    netloc = host if port in (None, PORTS[scheme]) else f"{host}:{port}"
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=~-._")
    query = quote(parts.query, safe="/%:@!$&'()*+,;=~-._?[]")
    return urlunsplit((scheme, netloc, path, query, ""))


def check_host(host) -> str:
    host = host.rstrip(".").lower()
    if ":" in host:
        raise BlockedURL("IP addresses are not allowed")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise BlockedURL("malformed host name") from None
    labels = host.split(".")
    # Browsers read 127.1, 0x7f000001 and 2130706433 as IP addresses, so any host ending in a number is refused.
    if re.fullmatch(r"\d+|0x[0-9a-f]*", labels[-1]):
        raise BlockedURL("IP addresses are not allowed")
    if len(labels) < 2 or not all(re.fullmatch(r"[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?", label) for label in labels):
        raise BlockedURL("not a public host name")
    if any(host == name or host.endswith("." + name) for name in LOCAL_NAMES):
        raise BlockedURL("host name is reserved for local use")
    return host


def is_public_address(text) -> bool:
    """True only for ordinary internet addresses. Formats that can carry an IPv4 address inside IPv6 are refused."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo
                                 or address in ipaddress.ip_network("64:ff9b::/96")
                                 or address in ipaddress.ip_network("64:ff9b:1::/48")):
        return False
    return address.is_global and not address.is_multicast


def canonical(url) -> str:
    """The form of a URL used to recognize the same document again: no fragment and no tracking parameters."""
    parts = urlsplit(check_url(url))
    if TRACKING.search(parts.query):
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.fullmatch(k)]
        parts = parts._replace(query=urlencode(kept))
    return urlunsplit(parts)
