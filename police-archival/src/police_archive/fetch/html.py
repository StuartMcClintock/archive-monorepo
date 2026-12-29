"""HTML parsing for navigation. The browser has run the page's scripts already; none is run here.

Output that may reach the LLM is bounded and masked here. Table bodies are never included, because
on many sites the table on the page is the call log itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.message import Message
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from police_archive.network.url_policy import PolicyError, resolve_reference
from police_archive.util import clean_metadata

MAX_LINKS = 5_000
EXCERPT_CHARS = 1_500
DOCUMENT_EXTENSIONS = frozenset({"pdf", "csv", "json", "txt", "xlsx", "docx"})
UNSUPPORTED_EXTENSIONS = frozenset(
    "zip gz tar 7z rar xls xlsm xlsb xltm doc docm ppt pptx rtf mdb accdb exe msi dmg pkg apk "
    "js vbs bat cmd ps1 sh jar scr iso mp3 wav m4a aac ogg mp4 mov avi wmv jpg jpeg png gif tif "
    "tiff xml kml kmz shp geojson".split()
)
# Common city website systems serve files at addresses without an extension.
_DOCUMENT_PATHS = re.compile(
    r"/(?:showpublisheddocument|documentcenter/view)/\d+"
    r"|/agendacenter/viewfile/(?:agenda|minutes|item)/"
    r"|/archive\.aspx\?(?:[^#]*&)?adid=\d+",
    re.IGNORECASE,
)
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6", "caption")
_SKIPPED_SCHEMES = ("mailto:", "tel:", "sms:", "fax:", "javascript:", "data:", "blob:")

_MASKS = (
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[number]"),
    (re.compile(r"(?:\+?1[ .-]?)?(?:\(\d{3}\)|\b\d{3})[ .-]?\d{3}[ .-]\d{4}\b"), "[phone]"),
    (
        re.compile(
            r"\b\d{1,6}(?:[- ]?block)?(?:\s+(?:of|[NSEW]\.?|[A-Z][\w.'-]*)){1,4}\s+"
            r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Dr|Drive|Ln|Lane|Ct|Court|Way|Pl|"
            r"Place|Pkwy|Parkway|Hwy|Highway|Cir|Circle|Ter|Terrace|Trl|Trail)\b\.?",
            re.IGNORECASE,
        ),
        "[address]",
    ),
)


@dataclass
class ParsedLink:
    url: str
    text: str
    heading: str | None = None
    row: str | None = None

    @property
    def extension(self) -> str:
        return url_extension(self.url)

    @property
    def kind(self) -> str:
        if self.extension in DOCUMENT_EXTENSIONS:
            return "document"
        if self.extension in UNSUPPORTED_EXTENSIONS:
            return "unsupported_file"
        parts = urlsplit(self.url)
        if _DOCUMENT_PATHS.search(f"{parts.path}?{parts.query}"):
            return "document"
        return "page_or_unknown"


@dataclass
class ParsedPage:
    title: str
    excerpt: str
    links: list[ParsedLink] = field(default_factory=list)
    requires_javascript: bool = False
    login_form: bool = False


def url_extension(url: str) -> str:
    return PurePosixPath(unquote(urlsplit(url).path)).suffix.lower().lstrip(".")


def url_filename(url: str) -> str:
    return unquote(PurePosixPath(urlsplit(url).path).name)


def mask_sensitive(text: str) -> str:
    """Best-effort masking of contact details and addresses. Names are not detectable here."""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def charset_of(content_type: str | None) -> str | None:
    if not content_type:
        return None
    message = Message()
    message["content-type"] = content_type
    charset = message.get_param("charset")
    return charset if isinstance(charset, str) else None


def _text(node: Tag, limit: int) -> str:
    return mask_sensitive(clean_metadata(node.get_text(" ", strip=True), limit) or "")


def _upgrade(base: str, href: str) -> str:
    """Agencies often link to themselves with http://. Only the HTTPS form is ever requested."""
    if urljoin(base, href.strip()).lower().startswith("http://"):
        return "https" + urljoin(base, href.strip())[4:]
    return href


def parse_page(data: bytes, url: str, content_type: str | None = None) -> ParsedPage:
    try:
        soup = BeautifulSoup(data, "html.parser", from_encoding=charset_of(content_type))
    except (LookupError, RecursionError, AssertionError, ValueError):
        return ParsedPage(title="", excerpt="[page could not be parsed]")

    has_script = soup.find("script") is not None
    login_form = soup.find("input", attrs={"type": re.compile("^password$", re.I)}) is not None
    title = _text(soup.title, 200) if soup.title else ""
    base = url
    base_tag = soup.find("base", href=True)
    if isinstance(base_tag, Tag):
        try:
            base = resolve_reference(url, str(base_tag["href"]))
        except (PolicyError, ValueError):
            base = url

    links: dict[str, ParsedLink] = {}
    heading: str | None = None
    for node in soup.find_all([*_HEADINGS, "a", "iframe", "embed"]):
        if len(links) >= MAX_LINKS:
            break
        if node.name not in ("a", "iframe", "embed"):
            heading = _text(node, 120) or heading
            continue
        reference = node.get("href") if node.name == "a" else node.get("src")
        if not isinstance(reference, str) or not reference.strip():
            continue
        if reference.strip().startswith("#") or reference.strip().lower().startswith(
            _SKIPPED_SCHEMES
        ):
            continue
        try:
            target = resolve_reference(base, _upgrade(base, reference))
        except (PolicyError, ValueError):
            continue
        label = _text(node, 160) or _attribute(node, "title") or _attribute(node, "aria-label")
        row = node.find_parent("tr")
        link = ParsedLink(
            url=target,
            text=label or ("[embedded document]" if node.name != "a" else "[no label]"),
            heading=heading,
            row=_text(row, 120) if row else None,
        )
        # The same target is often linked twice (icon and text); keep the better label.
        known = links.get(target)
        if known is None or known.text.startswith("["):
            links[target] = link

    for node in soup(["script", "style", "noscript", "template", "svg"]):
        node.decompose()
    for table in soup.find_all("table"):
        if table.decomposed or table.find_parent("table"):
            continue
        rows = len(table.find_all("tr"))
        headers = [_text(cell, 40) for cell in table.find_all("th")[:15]]
        table.replace_with(f" [table with {rows} rows; column headers: {', '.join(headers)}] ")
    body = soup.body or soup
    excerpt = _text(body, EXCERPT_CHARS)
    return ParsedPage(
        title=title,
        excerpt=excerpt,
        links=list(links.values()),
        requires_javascript=has_script and not links and len(excerpt) < 400,
        login_form=login_form,
    )


def _attribute(node: Tag, name: str) -> str:
    value = node.get(name)
    return mask_sensitive(clean_metadata(value, 160) or "") if isinstance(value, str) else ""
