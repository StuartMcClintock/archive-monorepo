"""Deterministic scope checks that apply whatever the model decides."""

from __future__ import annotations

import re
from collections.abc import Collection
from urllib.parse import unquote, urlsplit

from police_archive.models import Category


def _terms(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)


_TERMS = {
    Category.CALLS: _terms(
        r"calls?|dispatch(?:es)?|cad|cfs|call[- ]?logs?|calls?[- ]for[- ]service|incidents?|"
        r"police logs?|activity logs?|daily logs?|media logs?|press logs?|blotters?|citations?|"
        r"crimes? and (?:crash|accident|traffic) (?:reports?|logs?)"
    ),
    Category.MEETINGS: _terms(
        r"minutes|agendas?|packets?|proceedings|(?:council|commission|board) journals?|"
        r"(?:meeting|hearing) (?:transcripts?|summar(?:y|ies)|notes)|transcripts?"
    ),
    Category.RESIDENTS: _terms(
        r"surveys?|listening sessions?|town halls?|task force|public comments?|"
        r"community (?:forums?|conversations?|meetings?|input|feedback|engagement)|"
        r"service requests?|311"
    ),
    Category.NEWS: _terms(
        r"(?:press|news|media) (?:releases?|bulletins?|advisor(?:y|ies))|crime alerts?|"
        r"cold cases?|unsolved"
    ),
    Category.ACCOUNTABILITY: _terms(
        r"use of force|response to resistance|complaints?|internal affairs|misconduct|"
        r"professional standards|discipline|disciplinary|pursuits?|officer involved|"
        r"critical incidents?|(?:traffic |pedestrian )?stops?|racial profiling|bias|oversight|"
        r"review board|settlements?|consent decree|drones?|uas|unmanned|alpr|lpr|"
        r"license plate readers?|body (?:worn )?cameras?|military equipment|surveillance"
    ),
    Category.NEWSLETTERS: _terms(
        r"newsletters?|(?:town|city|village|county) (?:manager|administrator)s?|weekly reports?"
    ),
    Category.NOTICES: _terms(
        r"sheriff'?s? sales?|foreclosures?|estrays?|(?:lost|found|unclaimed|abandoned)"
        r"(?: and found)? property|lost and found|code (?:enforcement|compliance)|nuisances?"
    ),
}
_EXCLUDED_TERMS = _terms(
    r"arrests?|bookings?|jail|inmates?|mugshots?|warrants?|sex offenders?|case reports?|"
    r"(?:accident|crash) reports?"
)
# Lists of people. Unlike a news release or minutes about an arrest, these are never wanted.
_PEOPLE_LISTS = _terms(
    r"(?:arrests?|bookings?|jail|inmates?|warrants?)"
    r" (?:logs?|lists?|rosters?|reports?|records?|blotters?|sheets?)|"
    r"(?:logs?|lists?|rosters?) of (?:arrests?|bookings?|inmates?|warrants?)|"
    r"(?:daily|weekly|monthly|recent|current) (?:arrests?|bookings?|inmates?)|"
    r"arrests? for \d+|inmate (?:search|lookup)|mugshots?|sex offenders?|most wanted|"
    r"wanted persons?"
)
_LIVE_TERMS = re.compile(
    r"\b(live|real[- ]?time|active|current)\b[\w\s-]{0,20}"
    r"\b(calls?|dispatch|incidents?|scanner|cad)\b",
    re.IGNORECASE,
)
_AUDIO_TERMS = _terms(r"(?:scanner|dispatch)\s+(?:audio|feed|stream)")
_HEADLINE_WORDS = 4


def _words(*texts: str | None) -> str:
    return " ".join(re.sub(r"[_%+./-]+", " ", " ".join(text for text in texts if text)).split())


def _matches(text: str, categories: Collection[Category]) -> bool:
    return any(_TERMS[category].search(text) for category in categories)


def out_of_scope(
    text: str | None,
    filename: str | None = None,
    heading: str | None = None,
    category: Category | None = None,
) -> str | None:
    """Return a reason to refuse a download, judged from its label, filename and heading.

    The category is the model's claim. It can only excuse words that are normal in such a document,
    such as "arrest" in the headline of a news release, and never a list of people.
    """
    own, combined = _words(text, filename), _words(text, filename, heading)
    if _AUDIO_TERMS.search(combined):
        return "live_or_audio_source"
    if category in (None, Category.CALLS) and _LIVE_TERMS.search(combined):
        return "live_or_audio_source"
    if _PEOPLE_LISTS.search(own) and not _matches(own, (Category.CALLS, Category.MEETINGS)):
        return "excluded_record_type"
    headline = category is Category.NEWS and len(_words(text).split()) >= _HEADLINE_WORDS
    if _EXCLUDED_TERMS.search(combined) and not headline and not _matches(combined, _TERMS):
        return "excluded_record_type"
    return None


def looks_relevant(
    text: str | None,
    filename: str | None = None,
    heading: str | None = None,
    categories: Collection[Category] = tuple(Category),
) -> bool:
    """Used only to order links and to report likely gaps, never to trigger a download."""
    combined = _words(text, filename, heading)
    return _matches(combined, categories) and out_of_scope(text, filename, heading) is None


# Words of pages that can lead to records, whatever the wanted categories are.
_POLICE = re.compile(r"\b(police|sheriff\w*|public safety|law enforcement|\w*pd)\b", re.I)
_RECORDS = re.compile(
    r"\b(records?|transparen\w+|open data|data|reports?|statistics|stats|logs?|calls?|dispatch|"
    r"polic(?:y|ies)|general orders?|procedures?|manual|use of force|force|stops?|racial profiling|"
    r"complaints?|internal affairs|oversight|accountability|surveillance|drones?|alpr|"
    r"military equipment|ab ?481|crime|archives?|documents?|foia|public information|"
    r"histor(?:y|ical)|newsletters?|bulletins?|directives?|memos?|memorand\w+|minutes|agendas?|"
    r"commission|audits?|inspections?|agreements?|contracts?|mous?|budgets?|plans?|studies|study|"
    r"surveys?|maps?|dashboards?|publications?|library)\b",
    re.I,
)


def about_police(*texts: str | None) -> bool:
    return bool(_POLICE.search(_words(*texts)))


def leads_to_records(text: str | None, filename: str | None = None) -> int:
    """How promising a link is for finding a department's records, from 0 to 3."""
    words = _words(text, filename)
    return 2 * bool(_POLICE.search(words)) + bool(_RECORDS.search(words))


_PARTS = {
    part: re.compile(rf"\b{part}s?\b", re.IGNORECASE) for part in ("minute", "agenda", "packet")
}
_MEETING_WORDS = re.compile(
    r"\b(?:minutes?|agendas?|packets?|meetings?|regular|special|final|approved|draft|signed|"
    r"unapproved|amended|revised|updated|pdf|docx?|html|web|view|download|file|document|the|of|and|"
    r"for|jan\w*|feb\w*|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)\b"
    r"|[\W\d_]+",
    re.IGNORECASE,
)


def meeting_part(text: str | None, url: str) -> str | None:
    """"minutes", "agenda" or "packet", if the link itself says which one it is.

    Its own words count first, then the name of the file and of its folder. "Agendas and Minutes"
    says nothing.
    """
    parts = urlsplit(url)
    if re.search(r"(?:^|&)packet=true(?:&|$)", parts.query, re.IGNORECASE):
        return "packet"
    for source in (text, *reversed(unquote(parts.path).split("/")[-2:])):
        found = {name for name, words in _PARTS.items() if words.search(_words(source))}
        if "packet" in found and "minute" not in found:
            return "packet"
        if len(found) == 1:
            return "minutes" if found == {"minute"} else "agenda"
    return None


def public_body(*texts: str | None) -> frozenset[str]:
    """The words that name a council or board, from the first text that has any."""
    for text in texts:
        if words := _MEETING_WORDS.sub(" ", text or "").lower().split():
            return frozenset(words)
    return frozenset()
