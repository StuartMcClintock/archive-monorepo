"""Date spans that are literally present in evidence text.

The model proposes coverage dates; they are kept only if a deterministic reading of the link label,
filename or heading produces the same dates. Everything else stays unknown.
"""

from __future__ import annotations

import calendar
import re
from datetime import date

from police_archive.models import DateSpan

_MONTHS = {
    name.lower(): index
    for names in (calendar.month_name, calendar.month_abbr)
    for index, name in enumerate(names)
    if name
} | {"sept": 9}
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_YEAR = r"(?:19[89]\d|20\d\d)"
_DAY = r"(?:3[01]|[12]\d|0?[1-9])"
_NOT_DIGIT_BEFORE, _NOT_DIGIT_AFTER = r"(?<!\d)", r"(?!\d)"
_JOIN = r"\s*(?:-|–|—|to|through|thru)\s*"


def _span(y1: int, m1: int, d1: int, y2: int, m2: int, d2: int) -> DateSpan | None:
    try:
        start, end = date(y1, m1, d1), date(y2, m2, d2)
    except ValueError:
        return None
    return DateSpan(start=start, end=end) if start <= end else None


def _day(y: str, m: str | int, d: str) -> DateSpan | None:
    year = int(y) + 2000 if len(y) == 2 else int(y)
    return _span(year, int(m), int(d), year, int(m), int(d))


def _month(y: str, m: int) -> DateSpan | None:
    if not 1 <= m <= 12:
        return None
    return _span(int(y), m, 1, int(y), m, calendar.monthrange(int(y), m)[1])


def _name(text: str) -> int:
    return _MONTHS[text.lower().rstrip(".")]


# Ordered most specific first. Matched text is consumed so "2023-01-05" is not also "2023".
_PATTERNS = (
    (  # January 30 - February 5, 2023
        rf"\b({_MONTH})\s*({_DAY}){_JOIN}({_MONTH})\s*({_DAY}),?\s+({_YEAR})",
        lambda g: _span(int(g[4]), _name(g[0]), int(g[1]), int(g[4]), _name(g[2]), int(g[3])),
    ),
    (  # January 1-7, 2023
        rf"\b({_MONTH})\s*({_DAY}){_JOIN}({_DAY}),?\s+({_YEAR})",
        lambda g: _span(int(g[3]), _name(g[0]), int(g[1]), int(g[3]), _name(g[0]), int(g[2])),
    ),
    (  # January 5, 2023
        rf"\b({_MONTH})\s*({_DAY})(?:st|nd|rd|th)?,?\s+({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[2], _name(g[0]), g[1]),
    ),
    (  # 5 January 2023
        rf"{_NOT_DIGIT_BEFORE}({_DAY})\s+({_MONTH}),?\s+({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[2], _name(g[1]), g[0]),
    ),
    (  # 2023-01-05
        rf"{_NOT_DIGIT_BEFORE}({_YEAR})([-/._])(1[0-2]|0?[1-9])\2({_DAY}){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[0], g[2], g[3]),
    ),
    (  # 01/05/2023 and 1-5-23, US order
        rf"{_NOT_DIGIT_BEFORE}(1[0-2]|0?[1-9])([-/._])({_DAY})\2({_YEAR}|\d\d){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[3], g[0], g[2]),
    ),
    (  # 20230105
        rf"{_NOT_DIGIT_BEFORE}({_YEAR})(1[0-2]|0[1-9])(3[01]|[12]\d|0[1-9]){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[0], g[1], g[2]),
    ),
    (  # January 2023, Jan-2023, January_2023
        rf"(?<![a-z])({_MONTH})[\s,_-]*({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _month(g[1], _name(g[0])),
    ),
    (  # 2023-01
        rf"{_NOT_DIGIT_BEFORE}({_YEAR})[-/_](1[0-2]|0[1-9]){_NOT_DIGIT_AFTER}",
        lambda g: _month(g[0], int(g[1])),
    ),
    (  # 2023, but not a fiscal year, whose bounds are agency-specific
        r"(?<!fy)(?<!fy )(?<!fiscal year )(?<!fy-)(?<!fy_)"
        rf"{_NOT_DIGIT_BEFORE}({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _span(int(g[0]), 1, 1, int(g[0]), 12, 31),
    ),
)
_COMPILED = tuple((re.compile(pattern, re.IGNORECASE), build) for pattern, build in _PATTERNS)
_JOINER = re.compile(rf"^{_JOIN}$", re.IGNORECASE)


def extract_spans(text: str) -> list[DateSpan]:
    """Every date or date range written in the text, plus ranges joined by '-' or 'to'."""
    remaining = text[:2_000]
    found: list[tuple[int, int, DateSpan]] = []
    for pattern, build in _COMPILED:
        for match in pattern.finditer(remaining):
            span = build(match.groups())
            if span:
                found.append((match.start(), match.end(), span))
        remaining = pattern.sub(lambda match: "\x00" * len(match.group()), remaining)
    found.sort(key=lambda item: item[0])
    spans = [span for _, _, span in found]
    for (_, end, first), (start, _, second) in zip(found, found[1:], strict=False):
        if _JOINER.match(text[end:start]) and first.start <= second.end:
            spans.append(DateSpan(start=first.start, end=second.end))
    return spans


def verify_span(start: date, end: date, evidence: list[str]) -> tuple[DateSpan, str] | None:
    for text in evidence:
        for span in extract_spans(text):
            if span.start == start and span.end == end:
                return span, text
    return None
