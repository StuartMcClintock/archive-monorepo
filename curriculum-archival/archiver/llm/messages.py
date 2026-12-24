"""Requests and answers in one form for every backend. A value that a backend does not report is None, never a guess."""
from dataclasses import dataclass, field
from typing import Any, Literal, Optional


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Optional[dict]       # None if they were not a JSON object


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant", "tool"]
    text: str = ""
    calls: tuple = ()               # assistant: the ToolCalls it asked for
    call_id: Optional[str] = None   # tool: the call this answers
    name: Optional[str] = None      # tool: which tool it was
    native: Any = None              # assistant: the API's own record, sent back unchanged so the model keeps its reasoning


@dataclass(frozen=True)
class Request:
    system: str
    tools: list                     # {"name", "description", "parameters"}
    messages: tuple
    max_output_tokens: int


@dataclass(frozen=True)
class Usage:
    input: Optional[int] = None         # everything sent, including the cached parts below
    output: Optional[int] = None        # everything generated, including reasoning
    cached_input: Optional[int] = None
    cache_write: Optional[int] = None
    reasoning: Optional[int] = None


@dataclass(frozen=True)
class Completion:
    text: str = ""
    calls: tuple = ()
    status: Literal["complete", "incomplete", "refused"] = "complete"
    model: Optional[str] = None         # as reported by the provider
    usage: Usage = field(default_factory=Usage)
    request_id: Optional[str] = None
    seconds: Optional[float] = None
    api_cost_usd: Optional[float] = None         # estimated from configured prices; only for requests billed to an API key
    api_equivalent_usd: Optional[float] = None   # what a subscription request might have cost at API prices; nobody is billed this
    native: Any = None


@dataclass(frozen=True)
class Access:
    """How a backend is signed in, as far as it can tell."""
    kind: str
    detail: str
    warnings: tuple = ()
