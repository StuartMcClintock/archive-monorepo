"""Minimal RFC 9309 robots.txt evaluation with `*` and `$` support.

The standard library parser ignores path wildcards, so it would allow a URL that a rule such as
`Disallow: /*.pdf$` forbids.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_ROBOTS_BYTES = 512 * 1024


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)
    crawl_delay: float | None = None


@dataclass(frozen=True)
class RobotsPolicy:
    rules: tuple[tuple[bool, str], ...] = ()
    crawl_delay: float | None = None
    deny_all: bool = False

    def allows(self, url: str) -> bool:
        if self.deny_all:
            return False
        parts = urlsplit(url)
        target = parts.path or "/"
        if target == "/robots.txt":
            return True
        if parts.query:
            target += f"?{parts.query}"
        target = _normalize(target)
        best_length, best_allow = -1, True
        for allow, pattern in self.rules:
            if _matches(pattern, target):
                # Longest pattern wins; on a tie the less restrictive rule wins.
                if len(pattern) > best_length or (len(pattern) == best_length and allow):
                    best_length, best_allow = len(pattern), allow
        return best_allow


ALLOW_ALL = RobotsPolicy()
DENY_ALL = RobotsPolicy(deny_all=True)


def _normalize(path: str) -> str:
    return re.sub(r"%[0-9a-fA-F]{2}", lambda match: match.group().upper(), path)


def _matches(pattern: str, target: str) -> bool:
    """Linear-time glob match, so a hostile pattern cannot cause regex backtracking."""
    anchored = pattern.endswith("$")
    pieces = (pattern[:-1] if anchored else pattern).split("*")
    if not target.startswith(pieces[0]):
        return False
    position = len(pieces[0])
    if len(pieces) == 1:
        return position == len(target) if anchored else True
    for piece in pieces[1:-1]:
        found = target.find(piece, position)
        if found < 0:
            return False
        position = found + len(piece)
    last = pieces[-1]
    if anchored:
        return len(target) - len(last) >= position and target.endswith(last)
    return target.find(last, position) >= 0


def parse_robots(text: str, user_agent: str) -> RobotsPolicy:
    product = re.split(r"[/\s]", user_agent.strip().lower(), maxsplit=1)[0]
    groups: list[_Group] = []
    collecting_agents = False
    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if not collecting_agents:
                groups.append(_Group())
                collecting_agents = True
            groups[-1].agents.append(value.lower())
        elif groups and key in ("allow", "disallow", "crawl-delay"):
            collecting_agents = False
            if key == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    continue
                if 0 <= delay < float("inf"):
                    groups[-1].crawl_delay = delay
            elif value:
                groups[-1].rules.append((key == "allow", _normalize(value)))
    selected = [group for group in groups if product in group.agents]
    if not selected:
        selected = [group for group in groups if "*" in group.agents]
    delays = [group.crawl_delay for group in selected if group.crawl_delay is not None]
    return RobotsPolicy(
        rules=tuple(rule for group in selected for rule in group.rules),
        crawl_delay=max(delays, default=None),
    )
