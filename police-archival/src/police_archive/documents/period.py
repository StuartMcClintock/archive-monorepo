"""Works out which period a document covers, and how certain that is.

Four kinds of clues are weighed by fixed rules:

- link: the link's own text, filename, table row and heading;
- path: the pages that were opened to get there, such as "2026" and then "Quarter 1";
- document: a period stated near the top of the document, and the dates of its entries;
- agent: what the model suggested. It can choose between readings, but proves nothing by itself.

A log is dated by its entries. Minutes, a release or a newsletter is about one day or issue, and the
dates in its text are mostly of other events, so only its first lines are read.

Only a confirmed or likely period counts as coverage. An uncertain one is kept as a guess.
Everything read here was written by a website, so a wrong period is possible at every level.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from police_archive.documents.dates import (
    _DAY,
    _MONTH,
    _MONTHS,
    _YEAR,
    Yearless,
    extract_spans,
    extract_yearless,
)
from police_archive.models import (
    Category,
    Certainty,
    Classification,
    DateSpan,
    ExtractionStatus,
)
from police_archive.util import clean_metadata

MAX_TEXT_BYTES = 60_000_000
_ONE_DAY = timedelta(days=1)
_SHORT = 14  # Days. A week with a quiet day is still that week; a year with one month is not.
_ENOUGH_ENTRIES = 5
_LARGEST_GAP = 31  # Days without any entry before two groups of dates count as separate.
_ONE_ISSUE = 31  # Days. A longer period in a label says where a single document is filed.
# How many days before its own date a document can be published. A meeting or a sale is announced.
# News about an event to come still has the date of the news.
_AHEAD = {Category.MEETINGS: 366, Category.NOTICES: 366, Category.NEWSLETTERS: 31}
_TOP_LINES = 25
_TITLE_LINES = 8
_TITLE_CHARS = 40  # Labels are cut, and websites shorten titles.

_DATE = re.compile(
    rf"(?<![\d/.-])(?P<m>1[0-2]|0?[1-9])(?:/(?P<d>{_DAY})/(?P<y>{_YEAR}|\d\d)"
    rf"|-(?P<d2>{_DAY})-(?P<y2>{_YEAR}))(?!\d)"
    rf"|(?<!\d)(?P<y3>{_YEAR})-(?P<m3>1[0-2]|0[1-9])-(?P<d3>3[01]|[12]\d|0[1-9])(?!\d)"
    rf"|(?<![a-z])(?P<m4>{_MONTH})[ ]{{0,2}}(?P<d4>{_DAY})(?:st|nd|rd|th)?,?[ ]{{1,2}}"
    rf"(?P<y4>{_YEAR})(?!\d)"
    rf"|(?<!\d)(?P<d5>{_DAY})[ -](?P<m5>{_MONTH})[ -](?P<y5>{_YEAR})(?!\d)",
    re.IGNORECASE,
)
_TIME = (
    r"(?:[ T]*(?:at )?\d{1,2}:?\d{2}(?::\d{2})?(?:\.\d+)?(?: ?[ap]\.?m\.?)?"
    r"(?: ?(?:hrs|hours))?)?"
)
_BETWEEN = re.compile(
    rf"^{_TIME}[ ,;]*(?:-|–|—|to|through|thru|until|and|end(?:ing)?)"
    r"(?: (?:date|on))?[ :]*$",
    re.IGNORECASE,
)
_NOT_COVERAGE = (
    r"(?:print(?:ed)?|generated|created|run|as of|posted|updated|revised|published|modified"
    r"|uploaded)"
)
_OTHER_DATE = re.compile(rf"\b{_NOT_COVERAGE}(?: (?:on|date|by|at))*[ :]*$", re.IGNORECASE)
_OTHER_DATE_IN_LABEL = re.compile(
    rf"\b{_NOT_COVERAGE}(?: on)?[ :]*(?:{_DATE.pattern}|{_MONTH} ?{_YEAR})", re.IGNORECASE
)
_PAGE_MARKER = re.compile(r"^--- page \d+ of \d+ ---$", re.MULTILINE)
_PAGE_NUMBER = re.compile(r"\bpage \d+(?: of \d+)?|\b\d+ of \d+\b", re.IGNORECASE)


@dataclass(frozen=True)
class Labels:
    """What the website called the document, from the link itself outwards."""

    link: tuple[str, ...] = ()  # Text, table row, filename and heading of the link.
    path: tuple[str, ...] = ()  # Of the pages opened on the way, the nearest first.


@dataclass(frozen=True)
class Period:
    certainty: Certainty = Certainty.UNKNOWN
    span: DateSpan | None = None
    clues: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> DateSpan | None:
        return self.span if self.certainty in (Certainty.CONFIRMED, Certainty.LIKELY) else None

    @property
    def guess(self) -> DateSpan | None:
        return self.span if self.certainty is Certainty.UNCERTAIN else None


def clean_clues(period: Period) -> list[str]:
    return [text for clue in period.clues if (text := clean_metadata(clue))]


def show(span: DateSpan) -> str:
    return str(span.start) if span.start == span.end else f"{span.start} to {span.end}"


def _days(span: DateSpan) -> int:
    return (span.end - span.start).days + 1


def _overlap(a: DateSpan, b: DateSpan) -> bool:
    return a.start <= b.end and b.start <= a.end


def _inside(inner: DateSpan, outer: DateSpan) -> bool:
    """A log can run past midnight, and times can be in UTC, so one day over is accepted."""
    return outer.start - _ONE_DAY <= inner.start and inner.end <= outer.end + _ONE_DAY


def _fills(entries: DateSpan, stated: DateSpan) -> bool:
    return _inside(entries, stated) and (
        _days(stated) <= _SHORT or _days(entries) >= 0.8 * _days(stated)
    )


def _is_year(span: DateSpan) -> bool:
    return (span.start.month, span.start.day, span.end.month, span.end.day) == (1, 1, 12, 31)


# ---------------------------------------------------------------- labels
def _single(spans: list[DateSpan]) -> DateSpan | None:
    """The one period that a text states. A range beats a day, and an outer range its parts."""
    ranges = [span for span in spans if span.start != span.end] or spans
    widest = max(ranges, key=_days, default=None)
    if widest is None or any(not _inside(span, widest) for span in ranges):
        return None
    return widest


@dataclass(frozen=True)
class _Named:
    """What the labels say. Without a year, the period waits for the document to supply it."""

    text: str
    own: bool  # In the link itself, rather than only on the way to it.
    span: DateSpan | None = None
    yearless: Yearless | None = None
    near: DateSpan | None = None

    def candidates(self, around: DateSpan) -> list[DateSpan]:
        assert self.yearless is not None
        years = range(around.start.year - 1, around.end.year + 1)
        spans = [span for year in years if (span := self.yearless.in_year(year))]
        return [
            span
            for span in spans
            if _overlap(span, around) and (self.near is None or _overlap(span, self.near))
        ]


def _read_labels(labels: Labels) -> _Named | None:
    """From the link outwards: the first period wins, and a missing year comes from further out."""
    waiting: tuple[Yearless, str, bool] | None = None
    levels = [(text, True) for text in labels.link] + [(text, False) for text in labels.path]
    for raw, own in levels:
        text = _OTHER_DATE_IN_LABEL.sub(" ", " ".join(raw.split())[:400])
        spans = extract_spans(text)
        span = _single(spans)
        if span is None and spans:
            continue  # Several periods, so this text does not say which one is meant.
        if waiting is None:
            partial = extract_yearless(text) if span is None or _is_year(span) else []
            if len(partial) == 1:
                waiting = (partial[0], text, own)
            elif span:
                return _Named(text, own, span)
        if waiting and span:
            yearless, first, first_own = waiting
            shown = first if text == first else f"{first} < {text}"
            named = _Named(shown, first_own, None, yearless, span)
            options = named.candidates(span)
            return _Named(shown, first_own, options[0]) if len(options) == 1 else named
    return _Named(waiting[1], waiting[2], None, waiting[0]) if waiting else None


# ---------------------------------------------------------------- document text
@dataclass(frozen=True)
class DocumentDates:
    stated: DateSpan | None = None
    entries: DateSpan | None = None
    count: int = 0
    strong: bool = False  # Enough entries, and nearly all of them close together.


def _to_date(match: re.Match[str]) -> date | None:
    g = match.groupdict()
    if g["y"]:
        year = int(g["y"]) + (2000 if len(g["y"]) == 2 else 0)
        parts = (year, int(g["m"]), int(g["d"]))
    elif g["y2"]:
        parts = (int(g["y2"]), int(g["m"]), int(g["d2"]))
    elif g["y3"]:
        parts = (int(g["y3"]), int(g["m3"]), int(g["d3"]))
    else:
        n = "4" if g["y4"] else "5"
        parts = (int(g["y" + n]), _MONTHS[g["m" + n].lower().rstrip(".")], int(g["d" + n]))
    try:
        return date(*parts)
    except ValueError:
        return None


def _find_dates(text: str, latest: date) -> list[tuple[int, int, date]]:
    found = []
    for match in _DATE.finditer(text):
        day = _to_date(match)
        before = text[max(0, match.start() - 24) : match.start()].rpartition("\n")[2]
        if day and day <= latest and not _OTHER_DATE.search(before):
            found.append((match.start(), match.end(), day))
    return found


def _split_page_headers(text: str) -> tuple[list[str], str]:
    """Lines repeated on most pages, and the text without them: they often hold a print date."""
    pages = _PAGE_MARKER.split(text)[1:]
    if len(pages) < 2:
        return [], text

    def key(line: str) -> str:
        return " ".join(_PAGE_NUMBER.sub(" ", line).split())

    on_pages: Counter[str] = Counter()
    total: Counter[str] = Counter()
    for page in pages:
        lines = [key(line) for line in page.splitlines()]
        total.update(lines)
        on_pages.update(set(lines))
    # A date that is printed once per entry also repeats, but many times on a page.
    repeated = {
        line
        for line, count in on_pages.items()
        if line and count >= 2 and count > len(pages) / 2 and total[line] <= 1.5 * len(pages)
    }
    kept = [
        line for page in pages for line in page.splitlines() if key(line) not in repeated
    ]
    return sorted(repeated), "\n".join(kept)


def _entry_dates(days: Counter[date]) -> tuple[DateSpan | None, int, bool]:
    groups: list[list[date]] = []
    for day in sorted(days):
        if groups and (day - groups[-1][-1]).days <= _LARGEST_GAP:
            groups[-1].append(day)
        else:
            groups.append([day])
    if not groups:
        return None, 0, False
    group = max(groups, key=lambda item: sum(days[day] for day in item))
    counts = sorted(days[day] for day in group)
    if len(group) > 2 and counts[len(counts) // 2] >= _ENOUGH_ENTRIES:
        # On a busy log, a single date at the edge is a print date or a call after midnight.
        for edge in (0, -1):
            if days[group[edge]] == 1:
                group.pop(edge)
    count = sum(days[day] for day in group)
    strong = count >= _ENOUGH_ENTRIES and count >= 0.9 * days.total()
    return DateSpan(start=group[0], end=group[-1]), count, strong


def read_document(text: str, latest: date) -> DocumentDates:
    """Find the stated period and the entry dates. Dates after `latest` cannot be of a record."""
    headers, body = _split_page_headers(text)
    entries, count, strong = _entry_dates(
        Counter(day for _, _, day in _find_dates(body, latest))
    )

    first = [line for line in _PAGE_MARKER.sub("", text)[:20_000].splitlines() if line.strip()]
    top = " ".join(" ".join([*headers[:20], *first[:40]]).split())[:6_000]
    options: list[DateSpan] = []
    dates = _find_dates(top, latest + timedelta(days=366))
    for (_, end, start_day), (start, _, end_day) in zip(dates, dates[1:], strict=False):
        if start_day <= end_day and _BETWEEN.match(top[end:start]):
            options.append(DateSpan(start=start_day, end=end_day))
    for line in [*headers[:20], *first[:10]]:
        clean = _OTHER_DATE_IN_LABEL.sub(" ", " ".join(line.split())[:300])
        options += [s for s in extract_spans(clean) if s.start != s.end and not _is_year(s)]
    options = [span for span in options if span.start <= latest]
    if entries is None and not options:  # Entries with only a time, below a date on every page.
        options = [
            DateSpan(start=day, end=day)
            for line in headers
            for _, _, day in _find_dates(line, latest)
        ]

    stated = None
    if entries is None:
        stated = _single(options)
    else:
        around = [span for span in options if _inside(entries, span)]
        # A range smaller than the entries is one row of the table, not the period.
        other = [span for span in options if _days(span) > _days(entries)]
        stated = min(around, key=_days, default=None) or _single(other)
    return DocumentDates(stated, entries, count, strong)


def read_text(paths: list[Path]) -> str:
    """The text that the isolated processor produced, or the original when it is plain text."""
    parts, left = [], MAX_TEXT_BYTES
    for path in paths:
        with path.open("rb") as handle:
            data = handle.read(left)
        left -= len(data)
        utf16 = data.startswith((b"\xff\xfe", b"\xfe\xff"))
        parts.append(data.decode("utf-16" if utf16 else "utf-8", errors="replace"))
    return "\n".join(parts)


def text_files(status: ExtractionStatus, original: Path, extracted: list[Path]) -> list[Path]:
    if status is ExtractionStatus.NATIVE:
        return [original]
    return extracted if status is ExtractionStatus.EXTRACTED else []


# ---------------------------------------------------------------- the decision
def _lower(certainty: Certainty) -> Certainty:
    return Certainty.LIKELY if certainty is Certainty.CONFIRMED else Certainty.UNCERTAIN


def work_out(
    labels: Labels,
    document: DocumentDates,
    latest: date,
    stated_by_link: DateSpan | None = None,
    suggestion: DateSpan | None = None,
    basis: str | None = None,
) -> Period:
    """Weigh the clues. `stated_by_link` is a reading of the link that the agent chose."""
    named = _read_labels(labels)
    if stated_by_link:
        named = _Named(labels.link[0] if labels.link else "", True, stated_by_link)
    if named and named.span and named.span.start > latest:
        named = None
    assumed = None
    if named and named.yearless and not (document.stated or document.entries):
        near = named.near or DateSpan(start=date(latest.year - 1, 1, 1), end=latest)
        options = [option for option in named.candidates(near) if option.start <= latest]
        assumed = max(options, key=lambda option: option.start, default=None)

    clues = []
    if named:
        clues.append(f"{'link' if named.own else 'path'}: {named.text}")
    if document.stated:
        clues.append(f"document: states {show(document.stated)}")
    if document.entries:
        dates = "1 date" if document.count == 1 else f"{document.count} dates"
        clues.append(f"document: {dates}, {show(document.entries)}")
    if assumed:
        clues.append(f"no year found, so the latest one is assumed: {assumed.start.year}")
    if suggestion:
        clues.append(f"agent: {show(suggestion)}" + (f", from {basis}" if basis else ""))

    certainty, span = _weigh(named, document, suggestion or assumed)
    if span and span.end > latest:  # "2026" collected in June covers nothing after June.
        end = document.entries.end if document.entries else latest
        span = DateSpan(start=span.start, end=max(span.start, min(end, latest)))
        certainty = _lower(certainty) if certainty is Certainty.CONFIRMED else certainty
    return Period(certainty, span, clues)


def read_period(
    classification: Classification,
    labels: Labels,
    text: str,
    latest: date,
    stated_by_link: DateSpan | None = None,
    suggestion: DateSpan | None = None,
    basis: str | None = None,
) -> Period:
    """The rules for a log, or those for a document about one day or issue."""
    if classification.lists_entries:
        document = read_document(text, latest)
        return work_out(labels, document, latest, stated_by_link, suggestion, basis)
    horizon = latest + timedelta(days=_AHEAD.get(classification.category, 0))
    news = classification.category is Category.NEWS
    return _work_out_single(
        labels, text, latest, horizon, news, stated_by_link, suggestion, basis
    )


def _below_title(title: str, text: str, horizon: date) -> list[DateSpan]:
    """The first date below the title in a web page, whose first lines are only its menus. The day
    on which news was posted is its date, unlike that of a log."""
    wanted = " ".join(title.split()).casefold()[:_TITLE_CHARS]
    lines = [" ".join(line.split()) for line in text[:200_000].splitlines() if line.strip()]
    if len(wanted) < 12:
        return []
    for number, line in enumerate(lines[1:], start=1):  # The first one is the title of the tab.
        if line.casefold().startswith(wanted):
            for near in lines[number : number + _TITLE_LINES]:
                spans = [s for s in extract_spans(near[:300]) if s.start == s.end <= horizon]
                if spans:
                    return spans[:1]
    return []


def _first_dates(text: str, lines: int, horizon: date) -> list[DateSpan]:
    """Days and months in the first lines, in their order. A whole year is no date of a document."""
    first = [line for line in _PAGE_MARKER.sub("", text)[:20_000].splitlines() if line.strip()]
    found: list[DateSpan] = []
    for line in first[:lines]:
        clean = _OTHER_DATE_IN_LABEL.sub(" ", " ".join(line.split())[:300])
        found += [s for s in extract_spans(clean) if not _is_year(s) and s.start <= horizon]
    unique = dict.fromkeys((span.start, span.end) for span in found)
    return [DateSpan(start=start, end=end) for start, end in unique]


def _narrowest(labels: Labels, span: DateSpan) -> tuple[DateSpan, str | None]:
    """"Minutes" below "2026" can be the file 10-27-2026.pdf, which says more."""
    said = None
    for raw in labels.link:
        inner = _single(extract_spans(_OTHER_DATE_IN_LABEL.sub(" ", " ".join(raw.split())[:400])))
        if inner and _days(inner) < _days(span) and span.start <= inner.start <= span.end:
            span, said = inner, raw
    return span, said


def _work_out_single(
    labels: Labels,
    text: str,
    latest: date,
    horizon: date,
    news: bool,
    stated_by_link: DateSpan | None,
    suggestion: DateSpan | None,
    basis: str | None,
) -> Period:
    top = title = _below_title(labels.link[0], text, horizon) if news and labels.link else []
    if not top:
        top = _first_dates(text, _TOP_LINES, horizon)
        title = _first_dates(text, _TITLE_LINES, horizon)
    named = _read_labels(labels)
    clues = []
    if stated_by_link:
        named = _Named(labels.link[0] if labels.link else "", True, stated_by_link)
    if named:
        clues.append(f"{'link' if named.own else 'path'}: {named.text}")
    span = named.span if named else None
    if named and named.yearless and not span:  # The document supplies the missing year.
        options = {
            (option.start, option.end)
            for near in top
            for option in named.candidates(near)
            if _overlap(option, near)
        }
        if len(options) == 1:
            start, end = options.pop()
            span = DateSpan(start=start, end=end)
    if span and span.start > horizon:
        span = None
    # The link's own text names the document. A heading, a row or a folder can be about many.
    direct = bool(named and named.own and (stated_by_link or named.text in labels.link[:1]))
    if span and named and named.own and not direct:
        span, said = _narrowest(labels, span)
        if said:
            clues.append(f"link: {said}")
    if top:
        clues.append(f"document: begins with {', '.join(show(item) for item in top[:3])}")
    if suggestion:
        clues.append(f"agent: {show(suggestion)}" + (f", from {basis}" if basis else ""))

    if span and named and named.own and (direct or _days(span) <= _ONE_ISSUE):
        if _days(span) > _ONE_ISSUE:  # "2025 minutes" or a yearly report.
            end = max(span.start, min(span.end, latest))
            return Period(Certainty.LIKELY, DateSpan(start=span.start, end=end), clues)
        if any(_overlap(item, span) for item in top):
            return Period(Certainty.CONFIRMED, span, clues)
        return Period(Certainty.UNCERTAIN if top else Certainty.LIKELY, span, clues)
    if title or top:
        first = (title or top)[0]
        alone = len(title) == 1 and (span is None or _overlap(first, span))
        return Period(Certainty.LIKELY if alone else Certainty.UNCERTAIN, first, clues)
    guess = suggestion or span
    return Period(Certainty.UNCERTAIN if guess else Certainty.UNKNOWN, guess, clues)


def _weigh(
    named: _Named | None, document: DocumentDates, suggestion: DateSpan | None
) -> tuple[Certainty, DateSpan | None]:
    own, own_certainty = _from_document(document)
    if own is None:
        if named and named.span:
            # A folder says where a document is filed. Only its link says what it is.
            return (Certainty.LIKELY if named.own else Certainty.UNCERTAIN), named.span
        if suggestion:
            return Certainty.UNCERTAIN, suggestion
        return Certainty.UNKNOWN, None
    if named is None:
        return own_certainty, own

    span, year_from_document = named.span, False
    if span is None:
        options = named.candidates(own)
        if len(options) != 1:
            return _lower(own_certainty), own
        span, year_from_document = options[0], True

    observed = document.entries or own
    if _fills(observed, span):
        proven = document.entries is not None and document.strong and not year_from_document
        return (Certainty.CONFIRMED if proven else Certainty.LIKELY), span
    if _inside(observed, span) or (not named.own and _overlap(observed, span)):
        # A wider label, such as the folder of a quarter, supports what the document says.
        if own_certainty is not Certainty.UNCERTAIN:
            return own_certainty, own
        if named.own:  # A date or two in a file called "January 2026" do not make it shorter.
            return Certainty.LIKELY, span
        return (Certainty.LIKELY if document.count >= 3 else Certainty.UNCERTAIN), own
    if named.own:
        return Certainty.UNCERTAIN, own if own_certainty is not Certainty.UNCERTAIN else span
    return _lower(own_certainty), own


def _from_document(document: DocumentDates) -> tuple[DateSpan | None, Certainty]:
    stated, entries = document.stated, document.entries
    if entries is None:
        return stated, Certainty.LIKELY if stated else Certainty.UNKNOWN
    if stated and _fills(entries, stated):
        return stated, Certainty.CONFIRMED if document.strong else Certainty.LIKELY
    certainty = Certainty.LIKELY if document.strong else Certainty.UNCERTAIN
    if stated and not _inside(entries, stated):
        certainty = Certainty.UNCERTAIN
    return entries, certainty
