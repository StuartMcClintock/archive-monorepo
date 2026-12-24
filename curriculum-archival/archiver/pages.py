"""Read links and text from HTML, rank links by how likely they lead to curriculum, and rewrite sharing links."""
import html
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from bs4.builder import ParserRejectedMarkup

from .netguard import BlockedURL, canonical

MAX_LINKS = 3000
STRONG = ["curriculum", "curricula", "course catalog", "course catalogue", "course guide", "course description", "course selection", "course offering",
          "program of stud", "programs of stud", "scope and sequence", "syllabus", "syllabi", "graduation requirement", "pacing guide",
          "curriculum map", "learning objective", "course handbook", "course planning", "academic planning", "career pathway", "academic pathway",
          "unit plan", "lesson plan"]
MEDIUM = ["academics", "academic", "courses", "instruction", "standards", "prerequisite", "graduation", "pathway", "electives", "advanced placement",
          "dual credit", "dual enrollment", "international baccalaureate", "career and technical", " cte ","teaching and learning", "departments",
          "guidance", "counseling", "grade level", "english language arts", "mathematics", "science", "social studies"]
WEAK = ["students", "families", "parents", "programs", "resources", "documents", "publications", "handbook", "about", "classes", "learning"]
UNLIKELY = ["calendar", "athletic", "lunch", "menu", "employment", "job", "staff directory", "news", "bond", "transportation", "bus ", "login",
            "sign in", "facebook", "twitter", "instagram", "youtube", "payment", "board meeting", "agenda", "minutes", "budget"]
DOCUMENT = re.compile(r"\.(pdf|docx?|pptx?|xlsx?|rtf|odt|csv)$", re.I)


@dataclass
class Link:
    url: str
    text: str
    section: str = ""
    found_on: str = ""
    score: float = 0

    def brief(self):
        return {k: v for k, v in (("url", self.url), ("text", self.text), ("section", self.section)) if v}


@dataclass
class Page:
    url: str
    title: str
    text: str
    links: list = field(default_factory=list)
    has_password: bool = False
    looks_dynamic: bool = False
    markup: str = ""
    notes: list = field(default_factory=list)


def score(url, text="", section="") -> float:
    words = re.sub(r"[-_/+.]|%20", " ", f"{text} {urlsplit(url).path} {urlsplit(url).query}").lower()
    section = section.lower()
    total = sum(5 for w in STRONG if w in words) + sum(2 for w in MEDIUM if w in words) + sum(0.5 for w in WEAK if w in words)
    total += sum(1.5 for w in STRONG if w in section) - sum(3 for w in UNLIKELY if w in words)
    if DOCUMENT.search(urlsplit(url).path) and total > 0:
        total += 1
    return total


def clean(text, limit=None) -> str:
    text = " ".join((text or "").split())
    return text[:limit] if limit else text


def parse(markup, url) -> Page:
    """Parse untrusted HTML. Nothing in it is executed."""
    try:
        soup = BeautifulSoup(markup, "html.parser")
        base_tag = soup.find("base", href=True)
        base = urljoin(url, base_tag["href"]) if base_tag else url
        links, section = {}, ""
        for tag in soup.find_all(["h1", "h2", "h3", "h4", "a", "iframe", "embed", "object", "area"]):
            if tag.name in ("h1", "h2", "h3", "h4"):
                section = clean(tag.get_text(" "), 100)
                continue
            target = tag.get("href") or tag.get("src") or tag.get("data")
            if not target or len(links) >= MAX_LINKS:
                continue
            try:
                address = canonical(urljoin(base, target))
            except (BlockedURL, ValueError):
                continue
            text = clean(tag.get_text(" ") or tag.get("title") or tag.get("aria-label") or tag.get("alt"), 160)
            if address not in links or (text and not links[address].text):
                links[address] = Link(address, text, section, url, score(address, text, section))
        title = clean(soup.title.get_text(" "), 300) if soup.title else ""
        has_password = soup.find("input", attrs={"type": re.compile("^password$", re.I)}) is not None
        scripts = len(soup.find_all("script"))
        for tag in soup(["script", "style", "noscript", "template", "svg"]):
            tag.decompose()
        text = re.sub(r"\n\s*\n+", "\n", "\n".join(clean(line) for line in soup.get_text("\n").splitlines())).strip()
    except (RecursionError, AssertionError, ParserRejectedMarkup) as error:  # hostile or badly broken markup
        raise ValueError(f"page could not be parsed: {type(error).__name__}") from None
    ranked = sorted(links.values(), key=lambda link: -link.score)
    return Page(url, title, text, ranked, has_password, looks_dynamic=scripts > 2 and (len(text) < 300 or len(links) < 5))


def sitemap_locations(text, limit=20_000):
    """Addresses in a sitemap. Uses a plain pattern rather than an XML parser, so entity tricks have no effect."""
    found = []
    for match in re.finditer(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", text, re.I):
        found.append(html.unescape(match.group(1)))
        if len(found) >= limit:
            break
    return found


# ------------------------------------------------------------------ sharing links
def download_address(url) -> str:
    """Turn a link to an online viewer into a link to the file itself. Other addresses are returned unchanged."""
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path
    match = re.match(r"/(?:a/[^/]+/)?(document|spreadsheets|presentation)/(?:u/\d+/)?d/([\w-]{20,})", path)
    if host == "docs.google.com" and match and not path.endswith("/pub"):
        kind, identifier = match.groups()
        ending = {"document": "export?format=docx", "spreadsheets": "export?format=xlsx", "presentation": "export/pptx"}[kind]
        return f"https://docs.google.com/{kind}/d/{identifier}/{ending}"
    if host == "drive.google.com":
        match = re.match(r"/(?:a/[^/]+/)?file/(?:u/\d+/)?d/([\w-]{20,})", path)
        identifier = match.group(1) if match else parse_qs(parts.query).get("id", [""])[0] if path in ("/open", "/uc") else ""
        if re.fullmatch(r"[\w-]{20,}", identifier):
            return f"https://drive.google.com/uc?export=download&id={identifier}"
    if host in ("dropbox.com", "www.dropbox.com") and path.startswith(("/s/", "/scl/fi/")):
        query = re.sub(r"(^|&)(dl|raw)=\d", "", parts.query).strip("&")
        return parts._replace(query=(query + "&" if query else "") + "dl=1").geturl()
    return url


def view_address(url) -> str:
    """Google Drive folders list their files only through scripts, except in this plain embedded view."""
    match = re.match(r"https://drive\.google\.com/(?:a/[^/]+/)?drive/(?:u/\d+/)?folders/([\w-]{15,})", url)
    return f"https://drive.google.com/embeddedfolderview?id={match.group(1)}" if match else url


# ------------------------------------------------------------------ school years
_YEARS = re.compile(r"(?<!\d)(20\d\d)\s*(?:-|–|—|/|_| to )\s*(20)?(\d\d)(?!\d)")


def school_years(text):
    """Consecutive-year ranges such as 2025-26, in the form 2025-2026, most frequent first."""
    counts = {}
    for match in _YEARS.finditer(text or ""):
        start, end = int(match[1]), int(match[1][:2] + match[3])
        if end == start + 1:
            counts[f"{start}-{end}"] = counts.get(f"{start}-{end}", 0) + 1
    return sorted(counts, key=lambda year: -counts[year])


def year_basis(value, sources):
    """Where a year or date can actually be seen. 'model_judgment' means nothing in the sources confirms it."""
    if not value:
        return None
    match = re.search(r"(?:19|20)\d\d", value)
    if match:
        for name, text in sources.items():
            if match.group() in (text or ""):
                return name
    return "model_judgment"
