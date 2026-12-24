"""What the archiver uses: one client for the whole run, whichever backend is behind it.

It limits how many requests run at once, retries temporary failures, and stops for good when trying again cannot help. It never changes
the provider, backend, model or account.
"""
import dataclasses
import logging
import random
import threading
import time

from ..logs import event
from .api import AnthropicAPIBackend, OpenAIAPIBackend
from .cli import AnthropicCLIBackend, OpenAICLIBackend
from .contract import RETRYABLE, LLMError

MAX_WAIT = 120  # seconds; if the provider asks for more, waiting is left to the operator


def check(settings) -> tuple:
    """Everything that can be checked without a request. Returns warnings, and raises LLMError if the settings cannot work."""
    llm, warnings = settings.llm.require_complete(), []
    facts = settings.models.get(llm.model)
    if facts and facts.provider != llm.provider:
        raise LLMError("invalid_configuration", f"{llm.model} is a model of {facts.provider}, not {llm.provider}")
    if llm.effort:
        supported = (facts.api_efforts if llm.backend == "api" else facts.cli_efforts) if facts else None
        if supported is None and llm.backend == "cli":
            # Claude Code quietly lowers an effort that the model lacks, so an unknown combination cannot be let through.
            raise LLMError("unsupported_capability", f"it is not known which efforts {llm.model} supports in the {llm.provider} CLI. "
                           "Leave out the effort, or add the model to [models] in the settings")
        if supported is None:
            warnings.append(f"It is not known whether {llm.model} supports effort {llm.effort}. The provider will reject it if not.")
        elif llm.effort not in supported:
            raise LLMError("unsupported_capability", f"{llm.model} does not support effort {llm.effort} with the {llm.backend} backend; "
                           f"it supports {', '.join(supported)}")
    if settings.limits.cost_usd is not None:
        if llm.backend == "cli":
            raise LLMError("invalid_configuration", "limits.cost_usd works only with the api backend, because a subscription reports no cost")
        if not facts or facts.input_usd is None or facts.output_usd is None:
            raise LLMError("invalid_configuration", f"limits.cost_usd is set, but [models] has no prices for {llm.model}, so it could never take effect")
    return tuple(warnings)


def build_backend(settings):
    llm = settings.llm.require_complete()
    if llm.backend == "api":
        return {"openai": OpenAIAPIBackend, "anthropic": AnthropicAPIBackend}[llm.provider](llm)
    if llm.provider == "openai":
        return OpenAICLIBackend(llm, settings.services.openai_cli_url)
    return AnthropicCLIBackend(llm, settings.services.anthropic_cli_url)


def connect(settings, backend=None):
    """Check the settings and the sign-in, and return (client, access). Nothing here uses credit or allowance."""
    warnings = check(settings)
    backend = backend or build_backend(settings)
    access = backend.preflight()
    access = dataclasses.replace(access, warnings=(*warnings, *access.warnings))
    llm = settings.llm
    event("model_ready", provider=llm.provider, backend=llm.backend, model=llm.model, effort=llm.effort, timeout_seconds=llm.timeout_seconds,
          max_retries=llm.max_retries, max_concurrency=llm.max_concurrency, authentication=access.kind, client=access.detail)
    return Client(llm, backend, settings.models.get(llm.model)), access


def describe(llm, access) -> str:
    """The lines shown before collection starts."""
    lines = [f"Model:    {llm.provider} / {llm.backend}, {llm.model}, effort {llm.effort or 'not set (default of the model and backend)'}",
             f"Requests: {llm.timeout_seconds} s time limit, {llm.max_retries} retries, {llm.max_concurrency} at a time",
             f"Sign-in:  {access.kind.replace('_', ' ')} ({access.detail})"]
    return "\n".join([*lines, *(f"WARNING:  {w}" for w in access.warnings)])


class Client:
    def __init__(self, llm, backend, facts=None, sleep=time.sleep):
        self.llm, self.backend, self.facts, self.sleep = llm, backend, facts, sleep
        self.slots = threading.BoundedSemaphore(llm.max_concurrency)
        self.halted = None      # the error after which no more requests are made

    def complete(self, request, budget):
        """Send one request, with retries. `budget` belongs to one school: it can end the wait, and it keeps the counts."""
        attempt = 0
        while True:
            try:
                return self._send(request, budget)
            except LLMError as error:
                if error.halts:
                    self.halted = self.halted or error
                wait = _delay(attempt) if error.retry_after is None else error.retry_after
                if error.category not in RETRYABLE or attempt >= self.llm.max_retries or wait > MAX_WAIT:
                    raise
                event("model_retry", logging.WARNING, category=error.category, attempt=attempt + 1, wait=round(wait, 1))
            attempt += 1
            budget.count_retry()
            self._pause(wait, budget)

    def _send(self, request, budget):
        while not self.slots.acquire(timeout=1):
            self._may_continue(budget)
        try:
            self._may_continue(budget)
            started, worked, completion = time.monotonic(), False, None
            try:
                completion = self._priced(self.backend.complete(request))
                worked = True
                return completion
            except LLMError as error:
                completion = error.completion and self._priced(error.completion)  # unusable, but still paid for
                raise
            finally:
                budget.count_request(worked, time.monotonic() - started, completion)
        finally:
            self.slots.release()

    def _priced(self, completion):
        return dataclasses.replace(completion, api_cost_usd=self.cost(completion.usage))

    def _may_continue(self, budget):
        if self.halted:
            raise self.halted
        budget.check()

    def _pause(self, seconds, budget):
        while seconds > 0:  # in short steps, so that a stopped or timed-out run does not wait to the end
            self._may_continue(budget)
            self.sleep(min(seconds, 1))
            seconds -= 1

    def cost(self, usage):
        """Estimated dollars at the configured prices, or None if this is not known or not billed by the token."""
        f = self.facts
        if self.llm.backend != "api" or not f or None in (f.input_usd, f.output_usd, usage.input, usage.output):
            return None
        cached, written = usage.cached_input or 0, usage.cache_write or 0
        at = lambda price: f.input_usd if price is None else price  # noqa: E731
        return ((usage.input - cached - written) * f.input_usd + cached * at(f.cached_input_usd) + written * at(f.cache_write_usd)
                + usage.output * f.output_usd) / 1_000_000


def _delay(attempt):
    """2, 4, 8 … seconds, at most 60, shortened at random so that workers do not all return together."""
    return min(60, 2 ** (attempt + 1)) * random.uniform(0.5, 1)
