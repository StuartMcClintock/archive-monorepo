"""Tool calls expressed as plain JSON, for backends without native function calling.

The CLIs must run with every tool of their own disabled, so the model writes its choices as one
JSON object. This module only translates. agent.tools.parse_call still validates every call.
"""

from __future__ import annotations

from typing import Any

from police_archive.llm.base import MAX_CALLS_PER_DECISION, ToolCall
from police_archive.llm.roles import ROLES, AgentName


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """The common subset both providers accept: a type, an optional enum and a description."""
    source = next((item for item in schema.get("anyOf", []) if item["type"] != "null"), schema)
    result: dict[str, Any] = {"type": [source["type"], "null"]}
    if "enum" in source:
        result["enum"] = [*source["enum"], None]
    if description := schema.get("description"):
        result["description"] = description
    return result


def _fields() -> dict[str, set[str]]:
    """The fields of every tool. Agents that share the name of a tool share its entry."""
    fields: dict[str, set[str]] = {}
    for role in ROLES.values():
        for tool in role.definitions():
            fields.setdefault(tool["name"], set()).update(tool["schema"].get("properties", {}))
    return fields


def decision_schema(agent: AgentName = "collector") -> dict[str, Any]:
    """Every property is required and nullable, because strict schemas allow no optional ones."""
    tools = ROLES[agent].definitions()
    properties: dict[str, Any] = {"name": {"type": "string", "enum": [t["name"] for t in tools]}}
    for tool in tools:
        for name, schema in tool["schema"].get("properties", {}).items():
            if name == "name":
                raise ValueError(f"{tool['name']} has a field that hides the name of the tool")
            properties.setdefault(name, _nullable(schema))
    call = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"calls": {"type": "array", "items": call}},
        "required": ["calls"],
        "additionalProperties": False,
    }


def structured_prompt(agent: AgentName = "collector") -> str:
    role = ROLES[agent]
    lines = [
        role.prompt,
        "You cannot run anything yourself. Reply with one JSON object holding the calls you want "
        "the application to make, in order. In each call, set `name`, set the fields listed for "
        "that tool, and set every other field to null. Dates are YYYY-MM-DD.",
        "",
    ]
    for tool in role.definitions():
        schema = tool["schema"]
        required = set(schema.get("required", []))
        fields = ", ".join(
            name if name in required else f"{name} (optional)" for name in schema["properties"]
        )
        lines.append(f"- {tool['name']}: {tool['description']} Fields: {fields}.")
    return "\n".join(lines)


def decode_calls(data: Any) -> list[ToolCall]:
    """Raises ValueError, KeyError or TypeError when the object does not have the agreed shape.

    All tools share one object, so models sometimes fill a field that belongs to another tool. Such
    a field is dropped, as if it were null. Anything unknown stays, and parse_call refuses it.
    """
    if not isinstance(data, dict) or set(data) != {"calls"} or not isinstance(data["calls"], list):
        raise ValueError("unexpected decision shape")
    fields = _fields()
    known = set().union(*fields.values())

    def arguments(item: dict[str, Any]) -> dict[str, Any]:
        foreign = known - fields.get(item["name"], known)
        return {k: v for k, v in item.items() if k != "name" and k not in foreign and v is not None}

    return [
        ToolCall(name=item["name"], arguments=arguments(item))
        for item in data["calls"][:MAX_CALLS_PER_DECISION]
    ]
