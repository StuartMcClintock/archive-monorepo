"""Deterministic scope checks that apply whatever the model decides."""

from __future__ import annotations

import re

_CALL_TERMS = re.compile(
    r"\b(calls?|dispatch(?:es)?|cad|cfs|call[- ]?logs?|calls?[- ]for[- ]service|"
    r"incidents?|police logs?|activity logs?|daily logs?|media logs?)\b",
    re.IGNORECASE,
)
_EXCLUDED_TERMS = re.compile(
    r"\b(arrests?|bookings?|jail|inmates?|mugshots?|warrants?|sex offenders?|press releases?|"
    r"case reports?|accident reports?)\b",
    re.IGNORECASE,
)
_LIVE_TERMS = re.compile(
    r"\b(live|real[- ]?time|active|current)\b[\w\s-]{0,20}"
    r"\b(calls?|dispatch|incidents?|scanner|cad)\b"
    r"|\b(scanner|dispatch)\s+(audio|feed|stream)\b",
    re.IGNORECASE,
)


def _words(*texts: str | None) -> str:
    return re.sub(r"[_%+./-]+", " ", " ".join(text for text in texts if text))


def out_of_scope(*texts: str | None) -> str | None:
    """Return a reason to refuse a download, judged from its label, filename and heading."""
    combined = _words(*texts)
    if _LIVE_TERMS.search(combined):
        return "live_or_audio_source"
    if _EXCLUDED_TERMS.search(combined) and not _CALL_TERMS.search(combined):
        return "excluded_record_type"
    return None


def looks_relevant(*texts: str | None) -> bool:
    """Used only to report likely gaps, never to trigger a download."""
    combined = _words(*texts)
    return bool(_CALL_TERMS.search(combined)) and out_of_scope(*texts) is None
