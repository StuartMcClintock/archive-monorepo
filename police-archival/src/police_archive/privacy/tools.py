"""The reviewer's only tool: a checklist about one call log. It has no field for free text, so no
detail of a log can leave through it."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from police_archive.models import Strict

Answer = Literal["no", "unsure", "yes"]


class JudgeLog(Strict):
    """Answer every question about the text. Call it exactly once."""

    private_name: Answer
    birth_date: Answer
    private_phone: Answer
    personal_number: Answer
    home_address: Answer
    sensitive_household: Answer
    unreadable: Answer


TOOLS: dict[str, type[BaseModel]] = {"judge_log": JudgeLog}
