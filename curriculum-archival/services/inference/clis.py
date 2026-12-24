"""Run Codex or Claude Code once, as a source of text and nothing more.

The CLI is an agent of its own, so everything that would let it act is turned off: by its options, by the managed settings built into this
image, by an empty working folder, and by what the container can reach. None of these is trusted alone. Its event stream is also read
while it runs, and the first sign of any tool ends the process and discards the answer.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_STDOUT, MAX_STDERR = 20_000_000, 20_000
CHECK_SECONDS = 40

# The same form as archiver.llm.cli.Decision. Both providers require every field to be listed and no others to be allowed.
DECISION = {
    "type": "object", "additionalProperties": False, "required": ["message", "tool_calls"],
    "properties": {
        "message": {"type": "string"},
        "tool_calls": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["tool", "arguments_json"],
            "properties": {"tool": {"type": "string"}, "arguments_json": {"type": "string"}}}}}}

# Any of these could move a CLI from the subscription to an API key, a cloud account or another server.
CONFLICTS = re.compile(r"(ANTHROPIC|OPENAI|AWS|AZURE|GOOGLE|GCLOUD|VERTEX)_.*|CODEX_(API_KEY|ACCESS_TOKEN)|CLAUDE_CODE_(USE_.*|OAUTH_TOKEN|API_.*)")


class Problem(Exception):
    """`category` is one of the categories in docs/llm-contract.md. `halts` is False if only this request is affected."""

    def __init__(self, category, detail="", halts=True):
        super().__init__(category)
        self.category, self.detail, self.halts = category, tidy(detail), halts


def tidy(text):
    """A short diagnostic without control characters or anything that looks like a credential or an address."""
    text = re.sub(r"[^\x20-\x7e]+", " ", str(text))
    # Names of variables, which have only capitals and underscores, are left alone.
    return re.sub(r"(?=[A-Z_]*[a-z0-9\-.+/=*])[A-Za-z0-9_\-.+/=*]{28,}|\S+@\S+", "[removed]", text).strip()[:200]


def run(argv, env, folder, seconds, prompt="", on_line=lambda _: None):
    """Run a program without a shell. Returns (exit code, the end of its diagnostics). It and its children never outlive this call."""
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=folder, start_new_session=True)
    except FileNotFoundError:
        raise Problem("missing_executable", f"{argv[0]} is not installed in the inference container") from None
    except OSError as error:
        raise Problem("cli_failure", f"could not start {argv[0]}: {type(error).__name__}") from None
    late, errors = threading.Event(), bytearray()

    def kill():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def expire():
        late.set()
        kill()

    def send():
        try:
            with process.stdin:
                process.stdin.write(prompt.encode("utf-8", "replace"))
        except OSError:  # it ended without reading everything
            pass

    def drain():
        while chunk := process.stderr.read1(65536):
            errors.extend(chunk)
            del errors[:-MAX_STDERR]

    timer = threading.Timer(seconds, expire)
    helpers = [threading.Thread(target=target, daemon=True) for target in (send, drain)]
    try:
        timer.start()
        for helper in helpers:
            helper.start()
        size, rest = 0, b""
        while chunk := process.stdout.read1(65536):
            size += len(chunk)
            if size > MAX_STDOUT:
                raise Problem("cli_failure", "it wrote too much output", halts=False)
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                on_line(line)
        if rest and not late.is_set():
            on_line(rest)
        code = process.wait()
    finally:
        timer.cancel()
        kill()
        process.wait()
        for helper in helpers:
            helper.join(5)
        process.stdout.close()
        process.stderr.close()
    if late.is_set():
        raise Problem("timeout", f"no answer within {seconds:.0f} seconds")
    return code, errors.decode("utf-8", "replace")


class CLI:
    provider = executable = home_variable = None

    def __init__(self, login_folder, proxy, search_path=None):
        self.login_folder, self.proxy = login_folder, proxy
        self.search_path = search_path or os.environ.get("PATH", os.defpath)

    def environment(self, home):
        """Written out in full, so nothing is inherited from the container by accident."""
        return {"PATH": self.search_path, "HOME": home, "TMPDIR": home, "LANG": "C.UTF-8", "NO_COLOR": "1",
                "HTTPS_PROXY": self.proxy, "HTTP_PROXY": self.proxy, self.home_variable: self.login_folder}

    def status(self):
        conflicts = sorted(name for name in os.environ if CONFLICTS.fullmatch(name))
        if conflicts:
            raise Problem("incompatible_authentication", f"remove these variables from the inference container: {', '.join(conflicts)}")
        if not shutil.which(self.executable, path=self.search_path):
            raise Problem("missing_executable", f"{self.executable} is not installed in the inference container")
        with tempfile.TemporaryDirectory() as home:
            env, lines = self.environment(home), []
            code, _ = run([self.executable, "--version"], env, home, CHECK_SECONDS, on_line=lines.append)
            if code != 0:
                raise Problem("cli_failure", f"{self.executable} --version ended with code {code}")
            self.check_login(env, home)
        return {"kind": "subscription", "version": tidy(b" ".join(lines).decode("utf-8", "replace"))[:100]}

    def complete(self, model, effort, seconds, system, prompt):
        started = time.monotonic()
        self.status()  # someone may have signed in differently since the last request
        with tempfile.TemporaryDirectory() as home:
            empty = os.path.join(home, "empty")
            os.mkdir(empty)
            files = {}
            for name, text in (("instructions.md", system), ("schema.json", json.dumps(DECISION))):
                files[name] = os.path.join(home, name)
                with open(files[name], "w", encoding="utf-8", errors="replace") as out:
                    out.write(text)
            reader = self.reader(model)
            env = self.environment(home) | self.request_environment(seconds)
            left = max(1, seconds - (time.monotonic() - started))
            code, errors = run([self.executable, *self.arguments(model, effort, files, empty)], env, empty, left, prompt, reader.line)
            answer = reader.finish(code, errors)
        return answer | {"seconds": round(time.monotonic() - started, 2)}

    def request_environment(self, seconds):
        return {}


class Reader:
    """Collects the answer from the lines of an event stream."""

    def __init__(self, model):
        self.requested = model

    def line(self, line):
        if not line.strip():
            return
        try:
            event = json.loads(line)
        except ValueError:
            raise Problem("cli_failure", "it wrote something that is not JSON", halts=False) from None
        if isinstance(event, dict):
            self.event(event)

    @staticmethod
    def forbidden(what):
        raise Problem("security_policy", f"the CLI must not have or use anything besides the model, but found: {what}")


# ---------------------------------------------------------------- Claude Code
class ClaudeReader(Reader):
    ANSWER_TOOL = "StructuredOutput"  # Claude Code's own way of returning an answer that fits a schema
    ERRORS = {"authentication_failed": "authentication_failed", "oauth_org_not_allowed": "incompatible_authentication",
              "account_on_hold": "authentication_failed", "billing_error": "subscription_exhausted", "rate_limit": "rate_limited",
              "overloaded": "transient", "server_error": "transient", "invalid_request": "invalid_configuration",
              "model_not_found": "unsupported_capability", "cloud_credential_error": "incompatible_authentication"}
    LIMIT = re.compile(r"(?i)hit your .{0,40}limit|usage limit|out of .{0,20}(usage|credits)")

    def __init__(self, model):
        super().__init__(model)
        self.ready, self.error, self.model, self.result = False, None, None, None

    def event(self, e):
        kind = e.get("type"), e.get("subtype")
        if kind == ("system", "init"):
            self.check_start(e)
        elif kind == ("system", "api_retry"):
            self.fail(e.get("error"), f"HTTP {e.get('error_status')}")  # the archiver decides about trying again
        elif kind[0] == "assistant":
            if not self.ready:
                self.forbidden("an answer before the list of active tools")
            message = e.get("message") or {}
            for block in message.get("content") or []:
                if "tool_use" in str(block.get("type")) and block.get("name") != self.ANSWER_TOOL:
                    self.forbidden(f"use of {block.get('name')}")
            self.error = e.get("error") or self.error
            name = message.get("model")
            if isinstance(name, str) and not name.startswith("<"):  # <synthetic> marks messages that no model wrote
                self.model = name
                self.check_model()
        elif kind[0] == "result":
            self.result = e

    def check_start(self, e):
        tools = e.get("tools")
        if not isinstance(tools, list) or set(tools) - {self.ANSWER_TOOL}:
            self.forbidden(f"tools {tools}")
        for name in ("mcp_servers", "plugins"):
            if e.get(name):
                self.forbidden(name)
        if e.get("apiKeySource") != "none":
            raise Problem("incompatible_authentication", f"Claude Code would use an API key ({e.get('apiKeySource')}) and not the subscription")
        self.ready = True

    def check_model(self):
        wanted = self.requested.split("[")[0]
        if wanted.startswith("claude-") and not self.model.startswith(wanted):
            raise Problem("security_policy", f"the answer came from {self.model}, not from the requested model")

    def fail(self, code, text):
        category = self.ERRORS.get(code, "cli_failure")
        if self.LIMIT.search(text):
            category = "subscription_exhausted"
        raise Problem(category, f"{code or 'error'}: {text}", halts=category != "invalid_configuration")

    def finish(self, code, errors):
        r = self.result
        if r is None:
            raise Problem("cli_failure", f"claude ended with code {code} and no result: {errors.strip()[-150:]}", halts=False)
        refused = r.get("stop_reason") == "refusal"
        unusable = self.error == "max_output_tokens" or r.get("subtype") in ("error_max_turns", "error_max_structured_output_retries")
        if (r.get("is_error") or r.get("subtype") != "success" or code != 0) and not refused and not unusable:
            self.fail(self.error, str(r.get("result") or r.get("errors") or f"exit code {code}"))
        if not self.ready:
            self.forbidden("a result before the list of active tools")
        usage = r.get("usage") or {}
        parts = [usage.get(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        return {"status": "refused" if refused else "complete", "answer": None if unusable else r.get("structured_output"),
                "model": self.model, "request_id": r.get("session_id"), "api_equivalent_usd": r.get("total_cost_usd"),
                "usage": {"input": None if parts[0] is None else sum(p or 0 for p in parts), "cached_input": parts[1], "cache_write": parts[2],
                          "output": usage.get("output_tokens")}}


class Claude(CLI):
    provider, executable, home_variable, reader = "anthropic", "claude", "CLAUDE_CONFIG_DIR", ClaudeReader

    def environment(self, home):
        return super().environment(home) | {
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1", "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK": "1"}

    def request_environment(self, seconds):
        return {"API_TIMEOUT_MS": str(seconds * 1000)}

    def arguments(self, model, effort, files, _folder):
        return ["-p", "--safe-mode", "--output-format", "stream-json", "--verbose", "--model", model, *(["--effort", effort] if effort else []),
                "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config", "--disable-slash-commands", "--no-chrome",
                "--permission-mode", "dontAsk", "--no-session-persistence",
                "--max-turns", "5",  # returning a structured answer takes more than one
                "--system-prompt-file", files["instructions.md"], "--json-schema", json.dumps(DECISION)]

    def check_login(self, env, folder):
        lines = []
        code, _ = run([self.executable, "auth", "status"], env, folder, CHECK_SECONDS, on_line=lines.append)
        try:
            method = json.loads(b"\n".join(lines))["authMethod"]
        except (ValueError, KeyError, TypeError):
            method = "none" if code == 1 else "unknown"
        if method == "none":
            raise Problem("missing_authentication", "Claude Code is not signed in")
        if code != 0 or method != "claude.ai":
            raise Problem("incompatible_authentication", f"Claude Code is signed in with {method}, not with a Claude subscription")


# ---------------------------------------------------------------- Codex
class CodexReader(Reader):
    HARMLESS = {"agent_message", "reasoning", "error"}
    # Codex reports problems only as text, so these patterns are best guesses. The first that matches decides.
    ERRORS = [("subscription_exhausted", r"usage limit|out of credits|credits? (balance|remaining|limit)|quota"),
              ("rate_limited", r"\b429\b|rate.?limit|too many requests"),
              ("unsupported_capability", r"model.{0,120}(not supported|not exist|not found|not available|requires a newer)|reasoning.{0,60}(not supported|invalid)"),
              ("authentication_failed", r"\b40[13]\b|unauthori[sz]ed|(log|sign) ?in|refresh token|token.{0,30}(expired|revoked|invalid)"),
              ("transient", r"\b5\d\d\b|overloaded|at capacity|disconnected|connection|network|timed? ?out|unavailable")]

    def __init__(self, model):
        super().__init__(model)
        self.thread = self.text = self.usage = self.problem = None

    def event(self, e):
        kind = e.get("type")
        if kind == "thread.started":
            self.thread = e.get("thread_id")
        elif str(kind).startswith("item."):
            item = e.get("item") or {}
            if item.get("type") not in self.HARMLESS:
                self.forbidden(f"{item.get('type')}")
            if kind == "item.completed" and item["type"] == "agent_message":
                self.text = item.get("text")
        elif kind == "turn.completed":
            self.usage = e.get("usage") or {}
        elif kind == "turn.failed":
            self.problem = str((e.get("error") or {}).get("message"))
        elif kind == "error":  # also used for notices such as "reconnecting", so it counts only if no answer follows
            self.problem = self.problem or str(e.get("message"))

    def finish(self, code, errors):
        if code != 0 or self.usage is None:
            text = self.problem or errors.strip()[-300:]
            category = next((c for c, pattern in self.ERRORS if re.search(pattern, text, re.I | re.S)), "cli_failure")
            raise Problem(category, f"codex ended with code {code}: {text}", halts=category != "cli_failure")
        u = self.usage
        return {"status": "complete", "answer": self.text, "request_id": self.thread,
                "model": None, "api_equivalent_usd": None,  # Codex reports neither
                "usage": {"input": u.get("input_tokens"), "cached_input": u.get("cached_input_tokens"), "cache_write": u.get("cache_write_input_tokens"),
                          "output": u.get("output_tokens"), "reasoning": u.get("reasoning_output_tokens")}}


class Codex(CLI):
    provider, executable, home_variable, reader = "openai", "codex", "CODEX_HOME", CodexReader
    OFF = ("shell_tool", "unified_exec", "apps", "multi_agent", "hooks", "memories", "goals", "view_image", "remote_plugin")
    SETTINGS = {'approval_policy': '"never"', "web_search": '"disabled"', "history.persistence": '"none"', "project_doc_max_bytes": "0",
                "analytics.enabled": "false", "feedback.enabled": "false", "check_for_update_on_startup": "false",
                "skills.bundled.enabled": "false", "skills.include_instructions": "false", **{f"features.{name}": "false" for name in OFF}}

    def arguments(self, model, effort, files, folder):
        settings = self.SETTINGS | {"model_instructions_file": json.dumps(files["instructions.md"])}
        if effort:
            settings = settings | {"model_reasoning_effort": json.dumps(effort)}
        return ["exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--sandbox", "read-only",
                "--color", "never", "--cd", folder, "--model", model, "--output-schema", files["schema.json"],
                *(part for name, value in settings.items() for part in ("-c", f"{name}={value}")), "-"]

    def check_login(self, env, folder):
        lines = []
        code, errors = run([self.executable, "login", "status"], env, folder, CHECK_SECONDS, on_line=lines.append)
        text = b"\n".join(lines).decode("utf-8", "replace") + "\n" + errors
        # The text is never repeated: for an API key, it contains part of the key.
        if code == 0 and re.search(r"(?m)^\s*Logged in using ChatGPT\s*$", text):
            return
        if "Not logged in" in text:
            raise Problem("missing_authentication", "Codex is not signed in")
        raise Problem("incompatible_authentication", "Codex is not signed in with a ChatGPT subscription")


CLIS = {"openai": Codex, "anthropic": Claude}
