"""Direct API access through the official SDKs: OpenAI's Responses API and Anthropic's Messages API, billed to an API key.

The SDKs' own retries are off, because client.py retries for every backend. Proxy settings come from HTTPS_PROXY.
"""
import importlib
import json
import time

from ..config import secret
from ..logs import REDACTOR
from .contract import LLMError
from .messages import Access, Completion, ToolCall, Usage


class APIBackend:
    provider = key_name = base_url = package = client_class = None
    quota_codes = frozenset()
    rejected_codes = frozenset({"model_not_found", "unsupported_parameter", "unsupported_value"})

    def __init__(self, llm, sdk=None):
        """`sdk` replaces the provider's package in tests."""
        self.llm = llm
        self.key = secret(self.key_name)
        self.sdk = sdk or importlib.import_module(self.package)
        self.client = None

    def preflight(self) -> Access:
        """Create the client. Whether the key works is known only after the first request, which costs money, so none is made."""
        if not self.key:
            raise LLMError("missing_authentication", f"no API key for {self.provider}: set {self.key_name}_FILE (see secrets/README.md)")
        # The address is fixed here, so that an environment variable cannot send the key elsewhere.
        self.client = getattr(self.sdk, self.client_class)(api_key=self.key, base_url=self.base_url, timeout=float(self.llm.timeout_seconds), max_retries=0)
        return Access("api_key", f"{self.provider} API key present, not yet tried",
                      ("Requests are billed to the API account. Set a spending limit at the provider.",))

    def complete(self, request) -> Completion:
        started = time.monotonic()
        try:
            answer = self.send(request)
        except self.sdk.APITimeoutError:
            raise LLMError("timeout", f"no answer from {self.provider} within {self.llm.timeout_seconds} seconds") from None
        except self.sdk.APIConnectionError as error:
            raise LLMError("transient", f"could not reach {self.provider}: {type(error).__name__}") from None
        except self.sdk.APIStatusError as error:
            raise self.explain(error) from None
        return self.read(answer, round(time.monotonic() - started, 2))

    def explain(self, error) -> LLMError:
        status, codes = error.status_code, self.codes(error)
        detail = REDACTOR(f"HTTP {status} from {self.provider}: {getattr(error, 'message', '')}")[:300]
        if status == 402 or codes & self.quota_codes:
            return LLMError("api_quota", detail)
        if status == 429:
            return LLMError("rate_limited", detail, retry_after=_seconds(error.response.headers.get("retry-after")))
        if status in (401, 403):
            return LLMError("authentication_failed", detail)
        if status == 404 or codes & self.rejected_codes:
            return LLMError("unsupported_capability", detail)
        if status in (408, 409) or status >= 500:
            return LLMError("transient", detail)
        # One conversation can be rejected, for example for its length, without anything being wrong for the others.
        return LLMError("invalid_configuration", detail, halts=False)

    def finish(self, completion):
        """Return a usable answer. A cut-off one is refused whole, because its last tool call may be missing a part."""
        if completion.status == "incomplete":
            raise LLMError("invalid_response", "the answer was cut off before it was complete", completion=completion)
        if completion.status == "refused":
            raise LLMError("invalid_response", "the model declined to answer", completion=completion)
        return completion


class OpenAIAPIBackend(APIBackend):
    provider, key_name, base_url = "openai", "OPENAI_API_KEY", "https://api.openai.com/v1"
    package, client_class = "openai", "OpenAI"
    quota_codes = frozenset({"insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                             "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded"})

    def codes(self, error):
        return {getattr(error, "code", None), getattr(error, "type", None)}

    def send(self, request):
        items = []
        for m in request.messages:
            if m.role == "user":
                items.append({"role": "user", "content": m.text})
            elif m.role == "tool":
                items.append({"type": "function_call_output", "call_id": m.call_id, "output": m.text})
            elif m.native:
                items.extend(m.native)
            else:
                if m.text:
                    items.append({"role": "assistant", "content": m.text})
                items.extend({"type": "function_call", "call_id": c.id, "name": c.name, "arguments": json.dumps(c.arguments or {})} for c in m.calls)
        options = {"reasoning": {"effort": self.llm.effort}} if self.llm.effort else {}
        return self.client.responses.create(
            model=self.llm.model, instructions=request.system, input=items, max_output_tokens=request.max_output_tokens,
            tools=[{"type": "function", **tool, "strict": False} for tool in request.tools],
            store=False,  # the provider keeps nothing, so each request carries the whole conversation
            **options)

    def read(self, answer, seconds):
        text, calls, refused = [], [], False
        for item in answer.output:
            if item.type == "function_call":
                calls.append(ToolCall(item.call_id, item.name, _object(item.arguments)))
            elif item.type == "message":
                for part in item.content:
                    if part.type == "output_text":
                        text.append(part.text)
                    refused = refused or part.type == "refusal"
        usage = answer.usage
        completion = Completion(
            text="\n".join(text), calls=tuple(calls), model=answer.model, request_id=answer.id, seconds=seconds,
            status="refused" if refused else "complete" if answer.status == "completed" else "incomplete",
            usage=Usage(input=usage.input_tokens, output=usage.output_tokens,
                        cached_input=getattr(usage.input_tokens_details, "cached_tokens", None),
                        reasoning=getattr(usage.output_tokens_details, "reasoning_tokens", None)) if usage else Usage(),
            native=[item.to_dict(mode="json") for item in answer.output])
        if answer.status == "failed":
            raise LLMError("transient", f"openai could not finish the answer: {getattr(answer.error, 'code', None)}", completion=completion)
        return self.finish(completion)


class AnthropicAPIBackend(APIBackend):
    provider, key_name, base_url = "anthropic", "ANTHROPIC_API_KEY", "https://api.anthropic.com"
    package, client_class = "anthropic", "Anthropic"
    quota_codes = frozenset({"billing_error", "enforced_spend_limit_reached"})
    CACHE = {"type": "ephemeral"}  # each request repeats the conversation, so the repeated part is cached

    def codes(self, error):
        return {getattr(error, "error_code", None), getattr(error, "type", None)}

    def send(self, request):
        turns = []
        for m in request.messages:
            if m.role == "assistant":
                rebuilt = [{"type": "text", "text": m.text}] if m.text else []
                rebuilt += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments or {}} for c in m.calls]
                if m.native or rebuilt:  # a turn that held only reasoning is empty once that is dropped
                    turns.append({"role": "assistant", "content": m.native or rebuilt})
                continue
            block = {"type": "tool_result", "tool_use_id": m.call_id, "content": m.text} if m.role == "tool" else {"type": "text", "text": m.text}
            if turns and turns[-1]["role"] == "user":  # all results of one turn belong in one message
                turns[-1]["content"].append(block)
            else:
                turns.append({"role": "user", "content": [block]})
        options = {"output_config": {"effort": self.llm.effort}} if self.llm.effort else {}
        return self.client.messages.create(
            model=self.llm.model, max_tokens=request.max_output_tokens, messages=turns,
            system=[{"type": "text", "text": request.system, "cache_control": self.CACHE}], cache_control=self.CACHE,
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in request.tools], **options)

    def read(self, answer, seconds):
        usage = answer.usage
        cached, written = getattr(usage, "cache_read_input_tokens", None), getattr(usage, "cache_creation_input_tokens", None)
        status = {"end_turn": "complete", "tool_use": "complete", "stop_sequence": "complete", "refusal": "refused"}.get(answer.stop_reason, "incomplete")
        return self.finish(Completion(
            text="\n".join(b.text for b in answer.content if b.type == "text"), status=status, model=answer.model, request_id=answer.id, seconds=seconds,
            calls=tuple(ToolCall(b.id, b.name, b.input if isinstance(b.input, dict) else None) for b in answer.content if b.type == "tool_use"),
            # Anthropic counts cached tokens apart from the rest of the input.
            usage=Usage(input=usage.input_tokens + (cached or 0) + (written or 0), output=usage.output_tokens, cached_input=cached, cache_write=written),
            native=[block.to_dict(mode="json") for block in answer.content]))


def _object(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _seconds(value):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):  # absent, or a date
        return None
