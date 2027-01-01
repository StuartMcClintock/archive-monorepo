"""The agents a broker knows. A request names one; the broker supplies its prompt and tools.

A caller can therefore choose between four fixed jobs, but can never bring its own instructions.
Imported by the brokers, so nothing here may need more than the models and prompts themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from police_archive.agent import prompts as collector_prompts
from police_archive.agent import tools as collector_tools
from police_archive.finder import prompts as finder_prompts
from police_archive.finder import tools as finder_tools
from police_archive.privacy import prompts as reviewer_prompts
from police_archive.privacy import tools as reviewer_tools
from police_archive.scout import prompts as scout_prompts
from police_archive.scout import tools as scout_tools

AgentName = Literal["collector", "scout", "finder", "reviewer"]


@dataclass(frozen=True)
class Role:
    prompt: str
    tools: dict[str, type[BaseModel]]

    def definitions(self) -> list[dict[str, Any]]:
        return collector_tools.tool_definitions(self.tools)


ROLES: dict[AgentName, Role] = {
    "collector": Role(collector_prompts.SYSTEM_PROMPT, collector_tools.TOOLS),
    "scout": Role(scout_prompts.SYSTEM_PROMPT, scout_tools.TOOLS),
    "finder": Role(finder_prompts.SYSTEM_PROMPT, finder_tools.TOOLS),
    "reviewer": Role(reviewer_prompts.SYSTEM_PROMPT, reviewer_tools.TOOLS),
}
