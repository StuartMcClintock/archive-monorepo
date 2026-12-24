"""Limits for one school's run, enforced in code rather than by asking the model to stop."""
import threading
import time


class BudgetExceeded(Exception):
    def __init__(self, limit):
        super().__init__(limit)
        self.limit = limit


class Cancelled(Exception):
    """The operator stopped the batch."""


class Budget:
    COUNTERS = ("tokens", "tool_calls", "pages", "download_bytes", "total_retries")

    def __init__(self, limits, clock=time.monotonic, cancel=None):
        self.limits, self.clock = limits, clock
        self.cancel = cancel or threading.Event()
        self.started = clock()
        self.used = dict.fromkeys(self.COUNTERS, 0)
        self.requests = self.requests_failed = self.requests_retried = self.requests_without_usage = 0
        self.request_seconds = 0.0
        self.input_tokens = self.output_tokens = self.cached_input_tokens = 0
        self.reasoning_tokens = self.cost_usd = self.api_equivalent_usd = None      # None until something reports a value
        self.models, self.model_error = set(), None

    @property
    def seconds(self):
        return self.clock() - self.started

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()
        if self.seconds >= self.limits.seconds:
            raise BudgetExceeded("seconds")

    def spend(self, counter, amount=1):
        """Count something, and stop the run if that passes the limit."""
        self.check()
        self.used[counter] += amount
        if self.used[counter] > getattr(self.limits, counter):
            raise BudgetExceeded(counter)

    def before_model_call(self):
        self.check()
        if self.used["tokens"] >= self.limits.tokens:
            raise BudgetExceeded("tokens")
        if self.limits.cost_usd is not None and (self.cost_usd or 0) >= self.limits.cost_usd:
            raise BudgetExceeded("cost_usd")

    def count_request(self, worked, seconds, completion=None):
        """Record one request to the model. Limits are applied before the next one, so a paid-for answer is never thrown away."""
        self.requests += 1
        self.requests_failed += not worked
        self.request_seconds += seconds
        usage = completion.usage if completion else None
        if usage is None or usage.input is None or usage.output is None:
            self.requests_without_usage += 1  # it may have used tokens that nobody told us about
        if usage:
            self.input_tokens += usage.input or 0
            self.output_tokens += usage.output or 0
            self.cached_input_tokens += usage.cached_input or 0
            self.used["tokens"] += (usage.input or 0) + (usage.output or 0)
            self.reasoning_tokens = _plus(self.reasoning_tokens, usage.reasoning)
            self.cost_usd = _plus(self.cost_usd, completion.api_cost_usd)
            self.api_equivalent_usd = _plus(self.api_equivalent_usd, completion.api_equivalent_usd)
            if completion.model:
                self.models.add(completion.model)

    def count_retry(self):
        self.requests_retried += 1

    def remaining(self):
        """What the model is told, so that it can put the most useful work first."""
        left = {name: max(0, getattr(self.limits, name) - self.used[name]) for name in ("tool_calls", "pages", "tokens")}
        return dict(left, seconds=max(0, int(self.limits.seconds - self.seconds)))

    def report(self):
        """What the run used. None means unknown, which is not the same as zero."""
        reported = self.requests > self.requests_without_usage
        return {"seconds": round(self.seconds, 1), **self.used, "tokens": self.used["tokens"] if reported or not self.requests else None,
                "input_tokens": self.input_tokens if reported else None, "cached_input_tokens": self.cached_input_tokens if reported else None,
                "output_tokens": self.output_tokens if reported else None, "reasoning_tokens": self.reasoning_tokens,
                "model_requests": self.requests, "model_requests_succeeded": self.requests - self.requests_failed, "model_requests_failed": self.requests_failed,
                "model_retries": self.requests_retried, "model_requests_without_usage": self.requests_without_usage,
                "model_request_seconds": round(self.request_seconds, 1), "models_reported": sorted(self.models), "model_error": self.model_error,
                # Billed to an API key, estimated from the prices in the settings.
                "estimated_cost_usd": _rounded(self.cost_usd),
                # Reported by a CLI for a subscription: what the tokens would have cost through the API. It is not a bill.
                "api_equivalent_usd": _rounded(self.api_equivalent_usd)}


def _plus(total, value):
    return total if value is None else (total or 0) + value


def _rounded(value):
    return None if value is None else round(value, 4)
