"""Patterns that are typical of private details in a call log. They need no model.

CERTAIN ones settle it: the log is private. The others are only signs, because the same pattern can
be harmless, such as the phone number of the department at the top of a page. Where there is such a
sign, the answer "safe" of a model is not enough. Nothing here returns any of the text.
"""

from __future__ import annotations

import re

CERTAIN = frozenset({"birth_date", "social_security_number"})

_DATE = r"(?:\d{1,2}[/.-]\d{1,2}[/.-](?:\d{4}|\d{2})|\d{4}-\d{2}-\d{2})\b"
_BIRTH = r"(?:\bD\.?O\.?B\b\.?|\bdate\s+of\s+birth\b|\bbirth\s?date\b)"
_BIRTH_DATE = re.compile(rf"{_BIRTH}[\s:;#|=-]{{0,12}}{_DATE}", re.I)
_BIRTH_COLUMN = re.compile(rf"^[^\n]{{0,2000}}(?:{_BIRTH}|\bbirth_?date\b|\bdate_of_birth\b)", re.I)
_SOCIAL = re.compile(r"\b(?:SSN|social\s+security)\b[\s:;#.a-z]{0,20}\d{3}-?\d{2}-?\d{4}\b", re.I)
_PHONE = re.compile(r"(?<![\d-])(?:\+?1[ .-]?)?(?:\(\d{3}\) ?|\d{3}[.-])\d{3}[.-]\d{4}(?![\d-])")
_ROLE = (r"(?:caller|complainant|victim|suspect|arrestee|defendant|offender|reporting\s+(?:party|"
         r"person)|subject|driver|owner|resident|patient)")
_NAME_FIELD = re.compile(
    rf"\b(?i:{_ROLE})(?i:'?s?\s+name|\s+name\(s\))?\s*:[ \t]*"
    r"(?!(?i:unk|n/?a|none|refused|anon|male|female))"
    r"[A-Z][A-Za-z'-]+,?[ \t]+[A-Z][A-Za-z'-]*")
_LAST_FIRST = re.compile(
    r"\b([A-Z][A-Za-z'-]{2,}), ?([A-Z][A-Za-z'-]{2,})(?: [A-Z]\b\.?)?(?=[\s,]|$)")
_NO_NAMES = frozenset(  # "Monday, January" and "Madison, Wisconsin" look like names.
    "monday tuesday wednesday thursday friday saturday sunday mon tue tues wed thu thur thurs fri "
    "sat sun january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec alabama alaska arizona arkansas california "
    "colorado connecticut delaware florida georgia hawaii idaho illinois indiana iowa kansas "
    "kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri "
    "montana nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah vermont "
    "virginia washington wisconsin wyoming new north south west rhode district".split())
_SUFFIX = (r"(?:ST|STREET|AVE?|AVENUE|RD|ROAD|DR|DRIVE|LN|LANE|CT|COURT|CIR|CIRCLE|PL|PLACE|WAY|"
           r"TER|TERRACE|TRL|TRAIL|PKWY|PARKWAY|BLVD|BOULEVARD|HWY|HIGHWAY|LOOP)")
_ADDRESS = re.compile(
    rf"(?<![\d/:.-])(\d{{1,5}})[ \t]+(?!(?i:blo?c?k|blk)\b)((?:[A-Z0-9][\w.'-]*[ \t]+){{1,4}}?"
    rf"{_SUFFIX})\b(?![ \t]*[/&@])", re.I)
MANY_PHONES = 4  # Different ones. A department shows a few of its own.
MANY_NAMES = 5
MANY_ADDRESSES = 3  # Different ones with the exact number of a house.


def _exact(text: str) -> set[tuple[str, str]]:
    """Addresses with a house number. Logs write the block as 1200 or 1200 BLOCK, or as 12XX."""
    return {(number, " ".join(street.upper().split()))
            for number, street in _ADDRESS.findall(text) if int(number) % 100}


def _listed_names(text: str) -> set[tuple[str, ...]]:
    return {pair for pair in _LAST_FIRST.findall(text)
            if not _NO_NAMES & {word.lower() for word in pair}}


def signs(text: str, table: bool = False) -> set[str]:
    """What the patterns find. `table` is for files whose first line names the columns."""
    found = set()
    if _BIRTH_DATE.search(text) or (
            table and _BIRTH_COLUMN.match(text) and re.search(_DATE, text.partition("\n")[2])):
        found.add("birth_date")
    if _SOCIAL.search(text):
        found.add("social_security_number")
    if len({re.sub(r"\D", "", item)[-10:] for item in _PHONE.findall(text)}) >= MANY_PHONES:
        found.add("phone")
    if _NAME_FIELD.search(text) or len(_listed_names(text)) >= MANY_NAMES:
        found.add("name")
    if len(_exact(text)) >= MANY_ADDRESSES:
        found.add("address")
    return found
