"""Structured per-department logs with a closed set of fields.

Free text from pages, documents or models is never logged, which keeps incident details and
credentials out without relying on pattern matching alone.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from police_archive.util import iso

_ALLOWED_FIELDS = frozenset(
    "url host code status tool target tokens_in tokens_out bytes sha256 version_id phase reason "
    "count attempt format category agency waited model effort drawn".split()
)
_SECRETS = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|eyJ[A-Za-z0-9_-]{8,}[A-Za-z0-9_.-]*|"
    r"AKIA[0-9A-Z]{12,}|(?i:bearer)\s+\S+|"
    r"(?i:(?:api[_-]?key|access[_-]?token|token|signature|password|x-amz-[a-z-]+)=)[^&\s]+)"
)


def redact(text: str) -> str:
    return _SECRETS.sub("[redacted]", text)


class EventLog:
    def __init__(self, path: Path, **always: str) -> None:
        """`always` is added to every line."""
        self._path = path
        self._always = always
        path.parent.mkdir(parents=True, exist_ok=True)

    def bind(self, **always: str) -> EventLog:
        """The same file, for one of several jobs that write to it at the same time."""
        return EventLog(self._path, **self._always, **always)

    def write(self, event: str, **fields: Any) -> None:
        fields = self._always | fields
        unknown = set(fields) - _ALLOWED_FIELDS
        if unknown:
            raise ValueError(f"log fields not allowed: {sorted(unknown)}")
        record: dict[str, Any] = {"at": iso(), "event": event}
        for name, value in fields.items():
            if value is not None:
                record[name] = redact(value)[:500] if isinstance(value, str) else value
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
