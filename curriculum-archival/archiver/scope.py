"""Which sites count as official for a school, and what the agent may therefore view or archive.

These rules are enforced here, in code. Text on a web page can persuade a model, but it cannot change them.
"""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import tldextract

from .netguard import canonical

# Uses the suffix list shipped with the package, so nothing is downloaded at run time.
_suffixes = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)


@dataclass(frozen=True)
class Site:
    url: str
    role: str        # school | district | governing_organization
    source: str      # registry | confirmed | redirect
    evidence: str
    host: str        # the host itself or a parent domain
    path: str        # required path prefix on shared hosts, else ""


def registered_domain(host) -> str:
    """austinisd.org for www.austinisd.org; district.k12.tx.us for school.district.k12.tx.us."""
    parts = _suffixes(host)
    return f"{parts.domain}.{parts.suffix}" if parts.domain and parts.suffix else host


def host_matches(host, names) -> bool:
    return any(host == name or host.endswith("." + name) for name in names)


class Scope:
    def __init__(self, network):
        self.platforms, self.shared = network.hosting_platforms, network.shared_hosts
        self.sites = []
        self.seen = set()      # URLs shown by a page or a search; the model may view these
        self.trusted = {}      # URL -> official page that links to it

    def add_site(self, url, role, source, evidence) -> Site:
        url = canonical(url)
        parts = urlsplit(url)
        host = parts.hostname
        if host_matches(host, self.shared):
            segments = [s for s in parts.path.split("/") if s][:2]
            if len(segments) < 2:
                raise ValueError("this host serves many organizations; give the address of the school's own site on it")
            site = Site(url, role, source, evidence, host, "/" + "/".join(segments))
        else:
            site = Site(url, role, source, evidence, registered_domain(host), "")
        if not any((s.host, s.path, s.role) == (site.host, site.path, site.role) for s in self.sites):
            self.sites.append(site)
        return site

    def is_official(self, url) -> bool:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return any(host_matches(host, [s.host]) and (not s.path or parts.path == s.path or parts.path.startswith(s.path + "/"))
                   for s in self.sites)

    def is_platform(self, url) -> bool:
        return host_matches(urlsplit(url).hostname or "", self.platforms)

    def may_archive(self, url) -> bool:
        """Official pages, and files on known hosting platforms that an official page links to."""
        return self.is_official(url) or (self.is_platform(url) and canonical(url) in self.trusted)

    def may_view(self, url) -> bool:
        """The model cannot make up addresses on other sites, which also stops it from being used to send data out."""
        return self.is_official(url) or canonical(url) in self.seen

    def may_redirect(self, url) -> bool:
        return self.is_official(url) or self.is_platform(url)

    def note_links(self, page_url, urls, trusted):
        for url in urls:
            self.seen.add(url)
            if trusted:
                self.trusted.setdefault(url, page_url)


# ------------------------------------------------------------------ checking that a site belongs to an institution
GENERIC = {"school", "schools", "high", "middle", "junior", "senior", "elementary", "primary", "intermediate", "academy", "district",
           "public", "charter", "the", "of", "and", "at", "for", "unified", "independent", "isd", "usd", "county", "city", "sch", "el"}


def identity_evidence(institution, text):
    """Return (matches, what was found) by looking for the institution's name and place in a page's text."""
    text = " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    words = set(text.split())
    name = re.findall(r"[a-z0-9]+", (institution["name"] or "").lower())
    distinctive = [w for w in name if len(w) > 2 and w not in GENERIC] or [w for w in name if len(w) > 2]
    named = [w for w in distinctive if w in words]
    digits = re.sub(r"\D", "", institution.get("phone") or "")
    place = {
        "city": f" {' '.join(re.findall(r'[a-z0-9]+', (institution.get('city') or '').lower()))} " in f" {text} " and bool(institution.get("city")),
        "zip": bool(institution.get("zip")) and institution["zip"] in words,
        "phone": len(digits) == 10 and digits in text.replace(" ", ""),
    }
    found = [k for k, v in place.items() if v]
    matches = bool(distinctive) and len(named) >= 0.6 * len(distinctive) and bool(found)
    return matches, f"name words found: {', '.join(named) or 'none'}; place found: {', '.join(found) or 'none'}"
