# LLM configuration contract

**Version 1.0**

This contract defines how an operator selects and limits a language model. It is independent of any
repository's domain, architecture and commands. Repositories that implement it share these names,
values and rules, and no code.

## Options

| Field | Flag | Environment variable | Accepted values | Default |
| --- | --- | --- | --- | --- |
| `provider` | `--llm-provider` | `ARCHIVE_LLM_PROVIDER` | `openai`, `anthropic` | none, required |
| `backend` | `--llm-backend` | `ARCHIVE_LLM_BACKEND` | `api`, `cli` | none, required |
| `model` | `--llm-model` | `ARCHIVE_LLM_MODEL` | a model identifier | none, required |
| `effort` | `--llm-effort` | `ARCHIVE_LLM_EFFORT` | `low`, `medium`, `high`, `xhigh`, `max` | provider or model default |
| `timeout_seconds` | `--llm-timeout-seconds` | `ARCHIVE_LLM_TIMEOUT_SECONDS` | integer, 1 or more | 180 |
| `max_retries` | `--llm-max-retries` | `ARCHIVE_LLM_MAX_RETRIES` | integer, 0 or more | 2 |
| `max_concurrency` | `--llm-max-concurrency` | `ARCHIVE_LLM_MAX_CONCURRENCY` | integer, 1 or more | 1 |

In a configuration file, the same fields sit under `llm`:

```yaml
llm:
  provider: openai
  backend: cli
  model: "<model-id>"
  effort: medium
  timeout_seconds: 180
  max_retries: 2
  max_concurrency: 1
```

## Backends

| Provider | Backend | Access | Authentication | Billing |
| --- | --- | --- | --- | --- |
| `openai` | `api` | Official OpenAI API | `OPENAI_API_KEY` | API account |
| `openai` | `cli` | Official Codex CLI, `codex exec` | Existing ChatGPT login | Subscription allocation |
| `anthropic` | `api` | Official Anthropic API | `ANTHROPIC_API_KEY` | API account |
| `anthropic` | `cli` | Official Claude Code CLI, `claude -p` | Existing Claude login | Subscription allocation |

## Rules

1. **Precedence** is flag, environment variable, configuration file, documented default. Each field is
   resolved separately. An environment variable that is empty or blank counts as not set.
2. **Provider, backend and model must be chosen explicitly.** If one is missing, the command fails and
   names the settings to supply.
3. **Every command that needs a model accepts all seven flags.** Other commands work without any LLM
   configuration or credentials.
4. **Models are strings.** There is no closed list. API and CLI identifiers are not assumed to be
   interchangeable.
5. **Effort is never substituted.** If it is omitted, none is sent. If it is known to be unsupported,
   or if the backend would silently change it, the command fails.
6. **One configuration applies to the whole run.** There is no routing, model selection or fallback to
   another provider, backend, model, account or credential.
7. **API and CLI modes are separate.** API mode never starts a CLI. CLI mode never uses, or passes on,
   an API key.
8. **Invalid configuration, missing executables and wrong authentication stop the command** before the
   work begins.
9. **Concurrency is global.** `max_concurrency` limits simultaneous model requests in the run, however
   many workers there are.
10. **Only transient failures are retried,** with bounded exponential backoff and jitter. A
    provider's retry-after is respected.
11. **When an allocation or quota runs out,** no more requests are sent, completed work is kept, and
    the exit status is not zero.
12. **Credentials never appear** in configuration files, logs or run metadata.

## Error categories

`invalid_configuration`, `unsupported_model_or_effort`, `missing_executable`,
`missing_authentication`, `incompatible_authentication`, `authentication_failure`,
`subscription_exhausted`, `api_quota_exhausted`, `rate_limited`, `timeout`, `transient_failure`,
`invalid_response`, `security_violation`, `cli_failure`.

Only `rate_limited`, `timeout`, `transient_failure` and `invalid_response` may be retried. A repository
may add categories.

## Run metadata

Each run records the provider, backend, requested model, actual model if reported, effort, request
counts (total, successful, failed, retried), total request time, reported token usage, reported cost
information, and any quota-related reason for stopping. Unreported values are null, never zero. Direct
API charges, subscription usage and API-equivalent estimates are kept apart.

## Changing the contract

Any change to a name, accepted value, default or rule needs a new version number and the same change in
every repository that implements it.
