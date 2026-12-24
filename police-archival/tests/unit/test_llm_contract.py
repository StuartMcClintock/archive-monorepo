"""The LLM configuration contract. These names and values are shared with another repository."""

from __future__ import annotations

import contextlib
import io
import unittest
from typing import Any

from police_archive.cli import build_parser
from police_archive.config import load_settings
from police_archive.llm.contract import (
    CONTRACT_VERSION,
    OPTIONS,
    LlmConfig,
    LlmConfigError,
    LlmFileSettings,
    billing_warnings,
    llm_arguments,
    resolve_llm,
)
from tests.unit.test_config import ROOT

# Written out in full on purpose. If this test fails, the contract changed: do not update the
# expectation without changing the contract version and the other repository.
CONTRACT = {
    "provider": ("--llm-provider", "ARCHIVE_LLM_PROVIDER", ("openai", "anthropic"), None, None),
    "backend": ("--llm-backend", "ARCHIVE_LLM_BACKEND", ("api", "cli"), None, None),
    "model": ("--llm-model", "ARCHIVE_LLM_MODEL", (), None, None),
    "effort": (
        "--llm-effort", "ARCHIVE_LLM_EFFORT", ("low", "medium", "high", "xhigh", "max"), None, None,
    ),
    "timeout_seconds": ("--llm-timeout-seconds", "ARCHIVE_LLM_TIMEOUT_SECONDS", (), 1, 180),
    "max_retries": ("--llm-max-retries", "ARCHIVE_LLM_MAX_RETRIES", (), 0, 2),
    "max_concurrency": ("--llm-max-concurrency", "ARCHIVE_LLM_MAX_CONCURRENCY", (), 1, 1),
}
BASE = {"provider": "openai", "backend": "api", "model": "fixture-model"}


def resolve(
    arguments: dict[str, Any] | None = None,
    environment: dict[str, str] | None = None,
    **file: Any,
) -> LlmConfig:
    return resolve_llm(arguments or {}, environment or {}, LlmFileSettings.model_validate(file))


class ContractTests(unittest.TestCase):
    def test_mandatory_names_and_values(self) -> None:
        actual = {o.field: (o.flag, o.variable, o.choices, o.minimum, o.default) for o in OPTIONS}
        self.assertEqual(actual, CONTRACT)
        self.assertEqual(CONTRACT_VERSION, "1.0")
        document = (ROOT / "docs/llm-contract.md").read_text()
        for flag, variable, choices, _, _ in CONTRACT.values():
            for text in (flag, variable, *choices):
                self.assertIn(f"`{text}`", document)

    def test_every_provider_and_backend_parses_on_each_llm_command(self) -> None:
        for command in (["collect", "--mode", "backfill"], ["collect", "--mode", "incremental"],
                        ["preflight"]):
            for provider in ("openai", "anthropic"):
                for backend in ("api", "cli"):
                    flags = ["--llm-provider", provider, "--llm-backend", backend, "--llm-model",
                             "fixture-model", "--llm-timeout-seconds", "60", "--llm-max-retries",
                             "0", "--llm-max-concurrency", "3"]
                    parsed = build_parser().parse_args([*command, *flags])
                    config = resolve(llm_arguments(parsed))
                    self.assertEqual((config.provider, config.backend), (provider, backend))
                    self.assertEqual(
                        (config.timeout_seconds, config.max_retries, config.max_concurrency),
                        (60, 0, 3),
                    )

    def test_bad_flag_values_are_usage_errors(self) -> None:
        for flag, value in (
            ("--llm-provider", "google"), ("--llm-backend", "auto"), ("--llm-effort", "none"),
            ("--llm-effort", "minimal"), ("--llm-timeout-seconds", "0"),
            ("--llm-timeout-seconds", "1.5"), ("--llm-max-retries", "-1"),
            ("--llm-max-concurrency", "0"), ("--llm-model", "--dangerous"),
            ("--llm-model", "a b"), ("--llm-model", ""),
        ):
            with (
                self.subTest(flag, value=value),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                build_parser().parse_args(["preflight", f"{flag}={value}"])
            self.assertEqual(caught.exception.code, 2)

    def test_precedence(self) -> None:
        file = BASE | {"effort": "low", "timeout_seconds": 10}
        environment = {"ARCHIVE_LLM_EFFORT": "medium", "ARCHIVE_LLM_TIMEOUT_SECONDS": "20",
                       "ARCHIVE_LLM_MODEL": " "}
        self.assertEqual(resolve(**file).effort, "low")
        config = resolve(None, environment, **file)
        self.assertEqual((config.effort, config.timeout_seconds), ("medium", 20))
        self.assertEqual(config.model, "fixture-model")  # A blank variable counts as unset.
        config = resolve({"effort": "high"}, environment, **file)
        self.assertEqual((config.effort, config.timeout_seconds), ("high", 20))
        self.assertEqual((config.max_retries, config.max_concurrency), (2, 1))
        self.assertIsNone(resolve(**BASE).effort)

    def test_nothing_billable_is_assumed(self) -> None:
        for name in ("provider", "backend", "model"):
            partial = {key: value for key, value in BASE.items() if key != name}
            with self.subTest(name), self.assertRaisesRegex(LlmConfigError, CONTRACT[name][0]):
                resolve(**partial)
        shipped = load_settings(ROOT / "config/collection.yaml").llm
        self.assertEqual((shipped.provider, shipped.backend, shipped.model), (None, None, None))

    def test_bad_environment_and_file_values(self) -> None:
        for variable, value in (
            ("ARCHIVE_LLM_PROVIDER", "OpenAI"), ("ARCHIVE_LLM_MAX_RETRIES", "two"),
            ("ARCHIVE_LLM_MAX_CONCURRENCY", "0"), ("ARCHIVE_LLM_MODEL", "-c"),
        ):
            with self.subTest(variable), self.assertRaisesRegex(LlmConfigError, variable):
                resolve(None, {variable: value}, **BASE)
        for bad in ({"timeout_seconds": 0}, {"timeout_seconds": "180"}, {"max_retries": True}):
            with self.subTest(bad), self.assertRaises(ValueError):
                resolve(**BASE, **bad)

    def test_effort_support(self) -> None:
        def claude(model: str, effort: str, backend: str = "cli") -> LlmConfig:
            return resolve(provider="anthropic", backend=backend, model=model, effort=effort)

        for model in ("claude-opus-4-7", "claude-sonnet-5", "claude-haiku-5-5", "claude-opus-9-1",
                      "claude-fable-5-2", "claude-opus-5-6[1m]"):
            self.assertEqual(claude(model, "xhigh").effort, "xhigh")
        self.assertEqual(claude("claude-opus-4-6", "max").effort, "max")
        for model, effort in (("claude-opus-4-6", "xhigh"), ("claude-haiku-4-5-20251001", "low"),
                              ("claude-sonnet-4-5", "high"), ("claude-opus-4-20250514", "low")):
            for backend in ("api", "cli"):
                with self.subTest(model), self.assertRaisesRegex(LlmConfigError, "not support"):
                    claude(model, effort, backend)
        # Claude Code would lower an unsupported level silently, so an unknown one is refused.
        for model in ("opus", "some-future-name"):
            with self.assertRaisesRegex(LlmConfigError, "cannot be confirmed"):
                claude(model, "medium")
        self.assertEqual(claude("some-future-name", "medium", "api").effort, "medium")
        self.assertIsNone(resolve(provider="anthropic", backend="cli", model="opus").effort)

    def test_a_model_of_the_other_provider_is_refused(self) -> None:
        for provider, model in (("openai", "claude-opus-5-6"), ("anthropic", "gpt-6.3-astra")):
            with self.assertRaisesRegex(LlmConfigError, "does not belong"):
                resolve(provider=provider, backend="cli", model=model)

    def test_billing_warnings(self) -> None:
        for provider in ("openai", "anthropic"):
            base = {"provider": provider, "model": "fixture-model"}
            cli = " ".join(billing_warnings(resolve(**base, backend="cli")))
            self.assertIn("does not guarantee zero additional charges", cli)
            self.assertIn("credits", cli)
            api = " ".join(billing_warnings(resolve(**base, backend="api")))
            self.assertIn("billed to the", api)


if __name__ == "__main__":
    unittest.main()
