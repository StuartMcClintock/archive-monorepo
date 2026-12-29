"""Dates that are literally present in a short text, such as a link label or a title.

A deterministic reading, so that no model can invent a date. `period.py` weighs what is read here.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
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
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_QUARTER = (
    r"(?<![a-z0-9])(?:(?:q|qtr\.?|quarter)[\s_-]*([1-4])(?!\d)"
    r"|([1-4])(?:st|nd|rd|th)?[\s_-]*(?:qtr|quarter)(?![a-z])"
    r"|(first|second|third|fourth)[\s_-]*(?:qtr|quarter)(?![a-z]))"
)
_FISCAL = re.compile(r"(?<![a-z])(?:fy|fiscal)", re.IGNORECASE)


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


def _range(y: str, m1: int, d1: int, m2: int, d2: int | None) -> DateSpan | None:
    """A range whose year is written once, at its end. December to January began a year earlier."""
    year = int(y)
    last = d2 or calendar.monthrange(year, m2)[1]
    return _span(year - ((m1, d1) > (m2, last)), m1, d1, year, m2, last)


def _quarter(y: str, number: str) -> DateSpan | None:
    last_month = 3 * _number(number)
    return _range(y, last_month - 2, 1, last_month, None)


def _number(text: str) -> int:
    return _ORDINALS.get(text.lower(), 0) or int(text)


def _name(text: str) -> int:
    return _MONTHS[text.lower().rstrip(".")]


# Ordered most specific first. Matched text is consumed so "2023-01-05" is not also "2023".
_PATTERNS = (
    (  # January 30 - February 5, 2023
        rf"\b({_MONTH})\s*({_DAY}){_JOIN}({_MONTH})\s*({_DAY}),?\s+({_YEAR})",
        lambda g: _range(g[4], _name(g[0]), int(g[1]), _name(g[2]), int(g[3])),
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
    (  # 01052023, as in the addresses of some meeting calendars
        rf"{_NOT_DIGIT_BEFORE}(1[0-2]|0[1-9])(3[01]|[12]\d|0[1-9])({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _day(g[2], g[0], g[1]),
    ),
    (  # Jan. - March 2023
        rf"(?<![a-z])({_MONTH}){_JOIN}({_MONTH})[\s,_-]*({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _range(g[2], _name(g[0]), 1, _name(g[1]), None),
    ),
    (  # Q1 2023, First Quarter of 2023
        rf"{_QUARTER}[\s,_-]*(?:of\s+)?({_YEAR}){_NOT_DIGIT_AFTER}",
        lambda g: _quarter(g[3], g[0] or g[1] or g[2]),
    ),
    (  # 2023 Q1
        rf"{_NOT_DIGIT_BEFORE}({_YEAR})[\s,_-]*{_QUARTER}",
        lambda g: _quarter(g[0], g[1] or g[2] or g[3]),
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
_WHOLE_YEAR = _COMPILED[-1][0]
_JOINER = re.compile(rf"^{_JOIN}$", re.IGNORECASE)
_Found = list[tuple[int, int, DateSpan]]


def _scan(text: str) -> tuple[_Found, str]:
    """What was found, and the text with everything but whole years blanked out."""
    remaining = text
    found: _Found = []
    fiscal = _FISCAL.search(text) is not None
    for pattern, build in _COMPILED:
        if fiscal and _QUARTER in pattern.pattern:
            continue  # The bounds of fiscal quarters are agency-specific.
        for match in pattern.finditer(remaining):
            span = build(match.groups())
            if span:
                found.append((match.start(), match.end(), span))
        if pattern is not _WHOLE_YEAR:
            remaining = pattern.sub(lambda match: "\x00" * len(match.group()), remaining)
    found.sort(key=lambda item: item[0])
    return found, remaining


def extract_spans(text: str) -> list[DateSpan]:
    """Every date or date range written in the text, plus ranges joined by '-' or 'to'."""
    text = text[:2_000]
    found, _ = _scan(text)
    spans = [span for _, _, span in found]
    for (_, end, first), (start, _, second) in zip(found, found[1:], strict=False):
        if _JOINER.match(text[end:start]) and first.start <= second.end:
            spans.append(DateSpan(start=first.start, end=second.end))
    return spans


@dataclass(frozen=True)
class Yearless:
    """A period written without its year, such as "Quarter 1" or "Jan. 5 - 11"."""

    start: tuple[int, int]
    end: tuple[int, int | None]  # No day means the end of the month.

    def in_year(self, year: int) -> DateSpan | None:
        """The period that starts in this year."""
        month, day = self.end
        year_end = year + (month < self.start[0])
        last = day or calendar.monthrange(year_end, month)[1]
        return _span(year, *self.start, year_end, month, last)


def _yearless_quarter(number: str) -> Yearless:
    last_month = 3 * _number(number)
    return Yearless((last_month - 2, 1), (last_month, None))


_YEARLESS = tuple(
    (re.compile(pattern, re.IGNORECASE), build)
    for pattern, build in (
        (  # Jan. 26 - Feb. 1
            rf"(?<![a-z])({_MONTH})\s*({_DAY}){_JOIN}({_MONTH})\s*({_DAY}){_NOT_DIGIT_AFTER}",
            lambda g: Yearless((_name(g[0]), int(g[1])), (_name(g[2]), int(g[3]))),
        ),
        (  # Jan. 5 - 11
            rf"(?<![a-z])({_MONTH})\s*({_DAY}){_JOIN}({_DAY}){_NOT_DIGIT_AFTER}",
            lambda g: Yearless((_name(g[0]), int(g[1])), (_name(g[0]), int(g[2]))),
        ),
        (  # 1/5 - 1/11
            rf"(?<![\d/.-])(1[0-2]|0?[1-9])/({_DAY}){_JOIN}(1[0-2]|0?[1-9])/({_DAY})(?![\d/])",
            lambda g: Yearless((int(g[0]), int(g[1])), (int(g[2]), int(g[3]))),
        ),
        (  # Jan. - March
            rf"(?<![a-z])({_MONTH}){_JOIN}({_MONTH})(?![a-z])",
            lambda g: Yearless((_name(g[0]), 1), (_name(g[1]), None)),
        ),
        (
            _QUARTER,
            lambda g: _yearless_quarter(g[0] or g[1] or g[2]),
        ),
        (  # January 5
            rf"(?<![a-z])({_MONTH})\s*({_DAY})(?:st|nd|rd|th)?{_NOT_DIGIT_AFTER}",
            lambda g: Yearless((_name(g[0]), int(g[1])), (_name(g[0]), int(g[1]))),
        ),
        (  # January, first or last in the text. Elsewhere "may" and "march" are often just words.
            rf"^\W*({_MONTH})(?![a-z])|(?<![a-z])({_MONTH})\W*$",
            lambda g: Yearless((_name(g[0] or g[1]), 1), (_name(g[0] or g[1]), None)),
        ),
    )
)


def extract_yearless(text: str) -> list[Yearless]:
    """The most specific periods in the text that lack a year."""
    text = text[:2_000]
    _, remaining = _scan(text)
    fiscal = _FISCAL.search(text) is not None
    for pattern, build in _YEARLESS:
        if fiscal and pattern.pattern == _QUARTER:
            continue
        found = []
        for match in pattern.finditer(remaining):
            item = build(match.groups())
            if item.in_year(2024):  # A leap year, so only impossible days are dropped.
                found.append(item)
        if found:
            return found
    return []


def verify_span(start: date, end: date, evidence: list[str]) -> tuple[DateSpan, str] | None:
    for text in evidence:
        for span in extract_spans(text):
            if span.start == start and span.end == end:
                return span, text
    return None
