"""Stand-ins for the model CLIs. They replay prepared output; no real CLI is ever started."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from police_archive.llm.cli import OpenAICLIBackend

_SCRIPT = '''#!{python} -IB
import json, os, pathlib, subprocess, sys, time
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
plan = json.loads((here / "plan.json").read_text())
kind = "status" if "status" in args else "features" if "features" in args else "run"
step = plan[kind]
if isinstance(step, list):
    step = step[min(len(step) - 1, sum(1 for _ in here.glob("call-*.json")))]
record = {{"args": args, "env": dict(os.environ), "cwd": os.getcwd(),
          "listing": os.listdir("."), "stdin": sys.stdin.read()}}
if "--output-schema" in args:
    record["schema"] = json.loads(pathlib.Path(args[args.index("--output-schema") + 1]).read_text())
(here / f"{{kind}}.json").write_text(json.dumps(record))
if step.get("spawn"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (here / "child.pid").write_text(str(child.pid))
for line in step.get("stdout", []):
    print(line, flush=True)
print(step.get("stderr", ""), file=sys.stderr, flush=True)
time.sleep(step.get("sleep", 0))
(here / "finished").write_text("")
sys.exit(step.get("code", 0))
'''

CALL = {"name": "fetch_page", "link_id": "L1", "page_id": None, "offset": None}
ANSWER = {"calls": [CALL]}


class FakeCli:
    def __init__(self, directory: Path, name: str) -> None:
        self.directory = directory
        self.name = name
        self.plan: dict[str, Any] = {}
        script = directory / name
        script.write_text(_SCRIPT.format(python=sys.executable))
        script.chmod(0o755)

    def set(self, **steps: Any) -> None:
        self.plan |= steps
        (self.directory / "plan.json").write_text(json.dumps(self.plan))

    def seen(self, kind: str = "run") -> dict[str, Any]:
        return json.loads((self.directory / f"{kind}.json").read_text())


def codex_features(**overrides: bool) -> dict[str, Any]:
    states = dict.fromkeys(OpenAICLIBackend.disabled_features, False)
    states |= {"unified_exec": True} | overrides
    return {"stdout": [f"{name}   stable   {str(on).lower()}" for name, on in states.items()]}


def codex_run(*extra: dict[str, Any], answer: Any = ANSWER, usage: Any = None) -> dict[str, Any]:
    events = [
        {"type": "thread.started", "thread_id": "thread-1"},
        {"type": "turn.started"},
        {"type": "error", "message": "Reconnecting... 1/5"},
        *extra,
        {"type": "item.completed", "item": {"id": "1", "type": "reasoning", "text": "hm"}},
        {"type": "item.completed",
         "item": {"id": "2", "type": "agent_message", "text": json.dumps(answer)}},
        {"type": "turn.completed", "usage": usage},
    ]
    return {"stdout": ["not json", *map(json.dumps, events)]}


def codex_failure(message: str) -> dict[str, Any]:
    event = {"type": "turn.failed", "error": {"message": message}}
    return {"stdout": [json.dumps(event)], "code": 1}


def claude_run(
    *extra: dict[str, Any], init: dict[str, Any] | None = None, **result: Any
) -> dict[str, Any]:
    events = [
        {"type": "system", "subtype": "init", "apiKeySource": "none", "tools": ["StructuredOutput"],
         "model": "claude-fixture-1"} | (init or {}),
        *extra,
        {"type": "result", "subtype": "success", "is_error": False, "session_id": "session-1",
         "result": "", "structured_output": ANSWER} | result,
    ]
    return {"stdout": [json.dumps(event) for event in events]}


def claude_failure(text: str, error: str | None = None, **result: Any) -> dict[str, Any]:
    extra = [{"type": "assistant", "error": error, "message": {"content": []}}] if error else []
    step = claude_run(*extra, is_error=True, result=text, structured_output=None, **result)
    return step | {"code": 1}
