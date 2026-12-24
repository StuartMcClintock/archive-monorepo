"""Does a page name the right place and state? Towns share names, so both matter."""

from __future__ import annotations

import re

_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "PR": "Puerto Rico", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin",
    "WY": "Wyoming",
}


def names_state(text: str, state: str) -> bool:
    """The state's name, or its code where an address would have it: "Reno, TX" or "TX 75462"."""
    if re.search(rf",\s*{state}\b|\b{state}\.?\s+\d{{5}}\b", text):
        return True
    name = _NAMES.get(state)
    if name is None:
        return False
    before = r"(?<!west )" if state == "VA" else ""
    return re.search(rf"{before}\b{re.escape(name)}\b", text, re.IGNORECASE) is not None


def names_place(text: str, place: str) -> bool:
    """Ignores case, punctuation and spacing: "DeKalb" is "DE KALB"."""

    def plain(value: str) -> str:
        words = re.sub(r"\bsaint\b", "st", value.lower())
        words = re.sub(r"\bmount\b", "mt", re.sub(r"\bfort\b", "ft", words))
        return re.sub(r"[^a-z0-9]", "", words)

    wanted = plain(place)
    return len(wanted) > 2 and wanted in plain(text)
