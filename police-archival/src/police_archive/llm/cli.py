"""Subscription backends that run the official Codex and Claude Code CLIs as pure text models.

Each request is a new process with no session, no tools, an empty working directory and an
environment built from scratch. The untrusted observation travels only on standard input. The event
stream is watched while it arrives: at the first sign of a tool, the process is killed, which is
before a tool's output could reach the model.

Authentication belongs to the CLI. This module points it at a dedicated login directory and asks it
which login is active. It never reads that directory's credentials.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from police_archive.llm.base import (
    Decision,
    ErrorCategory,
    LlmError,
    ModelRequest,
    ModelSelection,
    count,
    short,
)
from police_archive.llm.process import ProcessResult, run_process
from police_archive.llm.structured import decision_schema, decode_calls, structured_prompt

SEARCH_PATH = "/usr/local/bin:/usr/bin:/bin"  # Fixed, so nothing can redirect the lookup.
CHECK_TIMEOUT = 30.0
TRY_AGAIN_SECONDS = 1800.0  # If a plan limit was reached and the CLI does not say until when.


def _object(line: str) -> dict[str, Any]:
    """A JSON event, or an empty one for anything else the CLI prints."""
    try:
        value = json.loads(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class _CliBackend(ABC):
    executable: str
    authentication: str

    def __init__(self, login_dir: Path, proxy: str, search_path: str = SEARCH_PATH) -> None:
        self._login_dir = login_dir
        self._proxy = proxy
        self._search_path = search_path

    @abstractmethod
    async def check(self, selection: ModelSelection) -> str: ...

    @abstractmethod
    async def decide(self, request: ModelRequest) -> Decision: ...

    def _find(self) -> str:
        found = shutil.which(self.executable, path=self._search_path)
        if not found:
            raise LlmError(
                ErrorCategory.MISSING_EXECUTABLE,
                detail=f"the official {self.executable} CLI is not installed in the broker image",
            )
        return found

    def _environment(self, scratch: Path) -> dict[str, str]:
        """Everything the CLI gets. Broker variables, including any API key, are not inherited."""
        return {
            "PATH": self._search_path,
            "HOME": str(scratch / "home"),
            "TMPDIR": str(scratch / "tmp"),
            "LANG": "C.UTF-8",
            "HTTPS_PROXY": self._proxy,
        }

    async def _command(self, *arguments: str) -> ProcessResult:
        """A local, non-generating command such as a login status query."""
        with tempfile.TemporaryDirectory(prefix="llm-") as directory:
            scratch = _scratch(directory)
            return await run_process(
                [self._find(), *arguments],
                env=self._environment(scratch),
                cwd=scratch / "work",
                timeout=CHECK_TIMEOUT,
            )


def _scratch(directory: str) -> Path:
    root = Path(directory)
    for name in ("home", "tmp", "work"):
        (root / name).mkdir()
    return root


class OpenAICLIBackend(_CliBackend):
    """`codex exec`, authenticated with a ChatGPT plan."""

    executable = "codex"
    authentication = "chatgpt_subscription"

    # Anything that gives the model a tool, loads outside instructions or starts other work.
    disabled_features = (
        "apps", "auth_elicitation", "browser_use", "browser_use_external",
        "browser_use_full_cdp_access", "code_mode", "code_mode_host", "computer_use",
        "daemon_auto_start", "goals", "hooks", "image_generation", "in_app_browser",
        "in_app_local_automation", "memories", "multi_agent", "multi_agent_v2", "plugins",
        "remote_plugin", "shell_snapshot", "shell_tool", "skill_mcp_dependency_install",
        "skill_search", "sleep_tool", "standalone_web_search", "tool_call_mcp_elicitation",
        "tool_suggest", "unified_exec", "unified_exec_tty", "view_image",
        "workspace_dependencies",
    )
    # Codex 0.169.0 reports this one as enabled whatever it is told. shell_tool is off, and the
    # event watch below stops any command, but that is why the watch is not optional.
    unswitchable_features = frozenset({"unified_exec"})
    # Codex would read these from the login directory in spite of --ignore-user-config.
    instruction_files = ("AGENTS.md", "AGENTS.override.md", "hooks.json")
    harmless_items = frozenset({"agent_message", "reasoning", "todo_list", "error"})

    def _environment(self, scratch: Path) -> dict[str, str]:
        return super()._environment(scratch) | {"CODEX_HOME": str(self._login_dir)}

    def _switches(self) -> list[str]:
        return [part for name in self.disabled_features for part in ("--disable", name)]

    async def check(self, selection: ModelSelection) -> str:
        self._find()
        for name in self.instruction_files:
            if (self._login_dir / name).exists():
                raise LlmError(
                    ErrorCategory.SECURITY_VIOLATION,
                    "cli_instructions_present",
                    f"remove {name} from the Codex login directory",
                )
        await self._check_login()
        await self._check_features()
        return self.authentication

    async def _check_login(self) -> None:
        # forced_login_method would also enforce this, but it logs the user out on a mismatch.
        result = await self._command("login", "status")
        lines = [line.strip() for line in f"{result.stdout}\n{result.stderr}".splitlines()]
        if result.returncode == 0 and "Logged in using ChatGPT" in lines:
            return
        if result.returncode == 0:
            raise LlmError(
                ErrorCategory.INCOMPATIBLE_AUTHENTICATION,
                detail="Codex is not logged in with ChatGPT. Log in again with a ChatGPT plan",
            )
        raise LlmError(
            ErrorCategory.MISSING_AUTHENTICATION,
            detail="Codex is not logged in. Run `codex login --device-auth` in its container",
        )

    async def _check_features(self) -> None:
        result = await self._command(*self._switches(), "features", "list")
        states = {}
        for line in result.stdout.splitlines():
            if match := re.fullmatch(r"([a-z0-9_.]+)\s.*\s(true|false)\s*", line):
                states[match[1]] = match[2] == "true"
        expected = set(self.disabled_features) - self.unswitchable_features
        still_on = sorted(name for name in expected if states.get(name) is not False)
        if result.returncode != 0 or still_on:
            raise LlmError(
                ErrorCategory.SECURITY_VIOLATION,
                "cli_not_restricted",
                "this Codex version does not confirm that its tools are off",
            )

    def arguments(self, request: ModelRequest, scratch: Path) -> list[str]:
        settings = {
            "web_search": "disabled",
            "approval_policy": "never",
            "project_doc_max_bytes": 0,
            "developer_instructions": structured_prompt(request.agent),
        }
        if request.effort:
            settings["model_reasoning_effort"] = request.effort
        arguments = [
            "exec", *self._switches(), "--json", "--ephemeral", "--ignore-user-config",
            "--ignore-rules", "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
            "--cd", str(scratch / "work"),
            "--output-schema", str(scratch / "schema.json"),
            "--model", request.model,
        ]
        for name, value in settings.items():
            arguments += ["--config", f"{name}={json.dumps(value)}"]  # JSON scalars are valid TOML.
        return [*arguments, "-"]

    async def decide(self, request: ModelRequest) -> Decision:
        final: str | None = None
        completed: dict[str, Any] | None = None
        failure: str | None = None
        thread: str | None = None

        def watch(line: str) -> None:
            nonlocal final, completed, failure, thread
            event = _object(line)
            kind = event.get("type")
            if isinstance(kind, str) and kind.startswith("item."):
                item = event.get("item")
                item = item if isinstance(item, dict) else {}
                if item.get("type") not in self.harmless_items:
                    raise LlmError(ErrorCategory.SECURITY_VIOLATION, "cli_tool_use")
                if kind == "item.completed" and item["type"] == "agent_message":
                    final = str(item.get("text", ""))
            elif kind == "thread.started":
                thread = short(event.get("thread_id"))
            elif kind == "turn.completed":
                completed = event
            elif kind == "turn.failed":
                failure = str((event.get("error") or {}).get("message", ""))
            elif kind == "error" and failure is None:
                # Also used for reconnect notices, so it matters only if the turn never completes.
                failure = str(event.get("message", ""))

        with tempfile.TemporaryDirectory(prefix="llm-") as directory:
            scratch = _scratch(directory)
            (scratch / "schema.json").write_text(json.dumps(decision_schema(request.agent)))
            result = await run_process(
                [self._find(), *self.arguments(request, scratch)],
                env=self._environment(scratch),
                cwd=scratch / "work",
                timeout=request.timeout_seconds,
                stdin=request.observation.encode(),
                on_line=watch,
            )
        if completed is None or result.returncode != 0:
            raise _codex_error(failure if failure is not None else result.stderr)
        usage = completed.get("usage") or {}
        return Decision(
            calls=_decode(final),
            input_tokens=count(usage.get("input_tokens")),
            output_tokens=count(usage.get("output_tokens")),
            cached_input_tokens=count(usage.get("cached_input_tokens")),
            reasoning_tokens=count(usage.get("reasoning_output_tokens")),
            finish_status="completed",
            request_id=thread,
        )


class AnthropicCLIBackend(_CliBackend):
    """`claude -p`, authenticated with a claude.ai plan."""

    executable = "claude"
    authentication = "claude_subscription"
    output_tool = "StructuredOutput"  # How Claude Code delivers --json-schema results.

    def _environment(self, scratch: Path) -> dict[str, str]:
        return super()._environment(scratch) | {
            "CLAUDE_CONFIG_DIR": str(self._login_dir),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CODE_MAX_RETRIES": "0",  # This application owns the retry policy.
            "DISABLE_AUTOUPDATER": "1",
        }

    async def check(self, selection: ModelSelection) -> str:
        result = await self._command("auth", "status")
        method = _object(result.stdout).get("authMethod")
        if result.returncode == 0 and method == "claude.ai":
            return self.authentication
        if result.returncode != 0 or method in (None, "none"):
            raise LlmError(
                ErrorCategory.MISSING_AUTHENTICATION,
                detail="Claude Code is not logged in. Run `claude auth login` in its container",
            )
        raise LlmError(
            ErrorCategory.INCOMPATIBLE_AUTHENTICATION,
            detail="Claude Code is not using a claude.ai login. Log in again with a Claude plan",
        )

    def arguments(self, request: ModelRequest) -> list[str]:
        arguments = [
            "--print", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
            "--permission-mode", "dontAsk", "--safe-mode", "--disable-slash-commands",
            "--no-chrome", "--no-session-persistence",
            # Only the empty working directory is consulted, so no settings file is loaded.
            "--setting-sources", "project",
            "--max-turns", "4",
            "--model", request.model,
            "--system-prompt", structured_prompt(request.agent),
            "--json-schema", json.dumps(decision_schema(request.agent)),
        ]
        if request.effort:
            arguments += ["--effort", request.effort]
        return arguments

    async def decide(self, request: ModelRequest) -> Decision:
        stream = _ClaudeStream(self.output_tool)
        with tempfile.TemporaryDirectory(prefix="llm-") as directory:
            scratch = _scratch(directory)
            environment = self._environment(scratch)
            environment["API_TIMEOUT_MS"] = str(request.timeout_seconds * 1000)
            result = await run_process(
                [self._find(), *self.arguments(request)],
                env=environment,
                cwd=scratch / "work",
                timeout=request.timeout_seconds,
                stdin=request.observation.encode(),
                on_line=stream.watch,
            )
        return stream.decision(result)


class _ClaudeStream:
    """Follows one stream-json session and refuses anything but a plain, tool-free answer."""

    def __init__(self, output_tool: str) -> None:
        self._allowed_tools = {output_tool}
        self.started = False
        self.model: str | None = None
        self.error: str | None = None
        self.credits_required = False
        self.limit_reached = False
        self.resets_at: float | None = None
        self.credits_enabled: bool | None = None
        self.result: dict[str, Any] | None = None

    def watch(self, line: str) -> None:
        event = _object(line)
        match event.get("type"):
            case "system" if event.get("subtype") == "init":
                self._start(event)
            case "assistant":
                self._assistant(event)
            case "rate_limit_event":
                info = event.get("rate_limit_info") or {}
                if info.get("errorCode") == "credits_required":
                    self.credits_required = True
                if info.get("status") == "rejected":
                    self.limit_reached = True
                if self.credits_required or self.limit_reached:
                    self.resets_at = _timestamp(info.get("resetsAt")) or self.resets_at
                if isinstance(info.get("overageEnabled"), bool):
                    self.credits_enabled = info["overageEnabled"]
            case "result":
                self.result = event

    def _start(self, event: dict[str, Any]) -> None:
        # "none" means no API key: with cloud and token variables absent, that is the plan login.
        if event.get("apiKeySource") != "none":
            raise LlmError(ErrorCategory.INCOMPATIBLE_AUTHENTICATION, "cli_api_key_in_use")
        tools = event.get("tools")
        if not isinstance(tools, list) or not set(map(str, tools)) <= self._allowed_tools:
            raise LlmError(ErrorCategory.SECURITY_VIOLATION, "cli_tools_available")
        self.started = True
        self.model = self.model or short(event.get("model"))

    def _assistant(self, event: dict[str, Any]) -> None:
        if isinstance(event.get("error"), str):
            self.error = event["error"]
            return
        message = event.get("message") or {}
        for block in message.get("content") or []:
            if block.get("type") == "tool_use" and block.get("name") not in self._allowed_tools:
                raise LlmError(ErrorCategory.SECURITY_VIOLATION, "cli_tool_use")
        self.model = short(message.get("model")) or self.model

    def decision(self, process: ProcessResult) -> Decision:
        result = self.result
        if result is None or result.get("is_error") or process.returncode != 0:
            raise self._failure(result, process)
        if not self.started:
            raise LlmError(ErrorCategory.SECURITY_VIOLATION, "cli_unverified_session")
        tokens = _claude_usage(result.get("modelUsage"))
        if result.get("stop_reason") == "refusal":
            raise LlmError(
                ErrorCategory.INVALID_RESPONSE,
                "stop_refusal",
                retryable=False,
                tokens=(tokens["input_tokens"] or 0) + (tokens["output_tokens"] or 0),
            )
        cost = result.get("total_cost_usd")
        return Decision(
            calls=_decode(result.get("structured_output")),
            model=self.model,
            finish_status=short(result.get("terminal_reason") or result.get("subtype")),
            request_id=short(result.get("session_id")),
            api_equivalent_cost_usd=cost if type(cost) in (int, float) and cost >= 0 else None,
            usage_credits_enabled=self.credits_enabled,
            **tokens,
        )

    def _failure(self, result: dict[str, Any] | None, process: ProcessResult) -> LlmError:
        """The text used here comes from the CLI itself, because the run is marked as an error."""
        result = result or {}
        text = _plain(
            " ".join([str(result.get("result", "")), *map(str, result.get("errors") or [])])
            or process.stderr
        )
        limited = re.search(r"hit your .{0,40}limit|usage credits|usage limit reached", text)
        limited = limited and "not your usage limit" not in text
        if self.credits_required or self.limit_reached or limited:
            # "credits_required" can also mean that the included usage is used up until the reset.
            wait = TRY_AGAIN_SECONDS
            if self.resets_at is not None:
                wait = max(0.0, self.resets_at - time.time())
            return LlmError(
                ErrorCategory.SUBSCRIPTION_EXHAUSTED,
                detail="wait for the plan limit to reset",
                retry_after=wait,
            )
        if "not logged in" in text:
            return LlmError(ErrorCategory.MISSING_AUTHENTICATION)
        category = {
            "authentication_failed": ErrorCategory.AUTHENTICATION_FAILURE,
            "oauth_org_not_allowed": ErrorCategory.AUTHENTICATION_FAILURE,
            "account_on_hold": ErrorCategory.AUTHENTICATION_FAILURE,
            "billing_error": ErrorCategory.SUBSCRIPTION_EXHAUSTED,
            "rate_limit": ErrorCategory.RATE_LIMITED,
            "overloaded": ErrorCategory.TRANSIENT_FAILURE,
            "server_error": ErrorCategory.TRANSIENT_FAILURE,
            "invalid_request": ErrorCategory.INVALID_CONFIGURATION,
            "model_not_found": ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT,
            "max_output_tokens": ErrorCategory.INVALID_RESPONSE,
        }.get(self.error or "")
        if category:
            return LlmError(category)
        if str(result.get("subtype", "")) == "error_max_structured_output_retries":
            return LlmError(ErrorCategory.INVALID_RESPONSE, "structured_output_retries")
        status = result.get("api_error_status")
        if status in (401, 403) or "/login" in text or "oauth token" in text:
            return LlmError(ErrorCategory.AUTHENTICATION_FAILURE)
        if status == 404:
            return LlmError(ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT)
        if status == 429:
            return LlmError(ErrorCategory.RATE_LIMITED)
        if type(status) is int and status >= 500:
            return LlmError(ErrorCategory.TRANSIENT_FAILURE)
        return LlmError(ErrorCategory.CLI_FAILURE)


def _timestamp(value: Any) -> float | None:
    """The documentation does not name the unit, so a value too late for seconds is milliseconds."""
    if type(value) not in (int, float) or not 0 < value < 1e14:
        return None
    return value / 1000 if value > 1e11 else float(value)


def _claude_usage(models: Any) -> dict[str, int | None]:
    """Totals over every model the CLI called, including any small helper model."""
    entries = [entry for entry in models.values() if isinstance(entry, dict)] if models else []

    def total(*names: str) -> int | None:
        values = [count(entry.get(name)) for entry in entries for name in names]
        known = [value for value in values if value is not None]
        return sum(known) if known else None

    return {
        "input_tokens": total("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"),
        "output_tokens": total("outputTokens"),
        "cached_input_tokens": total("cacheReadInputTokens"),
        "reasoning_tokens": total("thinkingTokens"),
    }


def _decode(value: Any) -> list[Any]:
    try:
        return decode_calls(json.loads(value) if isinstance(value, str) else value)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LlmError(ErrorCategory.INVALID_RESPONSE, "malformed_decision") from exc


def _plain(text: str) -> str:
    return text.lower().replace("\u2019", "'")


def _codex_error(message: str) -> LlmError:
    """Codex reports failures as text only, so match the phrases its public source uses."""
    text = _plain(message)
    rules = (
        (r"hit your usage limit|out of credits|spend cap|quota exceeded|with your chatgpt plan",
         ErrorCategory.SUBSCRIPTION_EXHAUSTED),
        (r"unknown feature flag|unexpected argument|error loading config",
         ErrorCategory.INVALID_CONFIGURATION),
        (r"not logged in", ErrorCategory.MISSING_AUTHENTICATION),
        (r"\b401\b|unauthorized|refresh token|sign in again|log in again",
         ErrorCategory.AUTHENTICATION_FAILURE),
        (r"unsupported_value|model.{0,80}(not supported|not found|does not exist|unsupported)",
         ErrorCategory.UNSUPPORTED_MODEL_OR_EFFORT),
        (r"\b429\b|rate limit|too many requests", ErrorCategory.RATE_LIMITED),
        (r"timed out|timeout", ErrorCategory.TIMEOUT),
        (r"\b5\d\d\b|overloaded|at capacity|high demand|disconnected|connection|network error",
         ErrorCategory.TRANSIENT_FAILURE),
    )
    for pattern, category in rules:
        if re.search(pattern, text):
            return LlmError(category)
    return LlmError(ErrorCategory.CLI_FAILURE)
