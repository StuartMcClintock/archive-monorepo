# Model backend contract, version 1.0

This describes how a command-line program lets its user choose a language model. It is independent of what the program does, and projects that follow it share no code.
"Must" marks a requirement.

## Options

| Option | Environment variable | Configuration key | Values | Default |
|---|---|---|---|---|
| `--llm-provider` | `ARCHIVE_LLM_PROVIDER` | `llm.provider` | `openai`, `anthropic` | none |
| `--llm-backend` | `ARCHIVE_LLM_BACKEND` | `llm.backend` | `api`, `cli` | none |
| `--llm-model` | `ARCHIVE_LLM_MODEL` | `llm.model` | a model id | none |
| `--llm-effort` | `ARCHIVE_LLM_EFFORT` | `llm.effort` | `low`, `medium`, `high`, `xhigh`, `max` | not sent |
| `--llm-timeout-seconds` | `ARCHIVE_LLM_TIMEOUT_SECONDS` | `llm.timeout_seconds` | whole number, 1 or more | 180 |
| `--llm-max-retries` | `ARCHIVE_LLM_MAX_RETRIES` | `llm.max_retries` | whole number, 0 or more | 2 |
| `--llm-max-concurrency` | `ARCHIVE_LLM_MAX_CONCURRENCY` | `llm.max_concurrency` | whole number, 1 or more | 1 |

- **Precedence:** command line, environment, configuration file, default. An empty variable counts as not set.
- Every command that uses a model must accept all options. Commands that use none must work without any of these settings or credentials.
- Provider, backend and model must be chosen explicitly. A program must not default to something that could cost money.
- Provider and backend are independent, so all four combinations must be available.
- The model is free text. A program must not reject one only because it is not on a list.
- The configuration file uses the project's own format, and must not hold credentials.

## Behavior

1. **One configuration per run.** A program must never switch provider, backend, model, effort, account or credentials by itself, and must never fall back from one backend to the other.
2. **Checks come first.** Settings and sign-in are checked before work starts, without using credit or allowance.
3. **Effort is never changed silently.** One that is known to be unsupported is an error. If a backend would quietly alter it, the program must catch that itself.
4. **The timeout** applies to one request, and ends everything the request started.
5. **Concurrency** is a limit on simultaneous requests over the whole run, however many workers there are.
6. **Retries** are extra attempts, made only after `rate_limited`, `timeout` or `transient`. Waits grow, vary at random, have an upper limit, and respect a wait that the provider asks for.

## Backends

**`api`** uses the provider's official SDK and an API key (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or the project's secret store). It never runs a CLI, and reads only the chosen provider's key.

**`cli`** runs the provider's official CLI (`codex`, `claude`) with the user's own subscription sign-in.

- It is a source of answers, not a second agent. Shell, files, web, connectors, plugins, hooks and subagents must be off, and the request must fail if one of them is found active or in use.
- It must be started from a list of arguments, never through a shell. Outside text is passed only on standard input, and must not affect the program, its options, the model, permissions or sign-in.
- It must receive a minimal environment, an empty working folder, and limits on time and output. No conversation is kept.
- The kind of sign-in must be checked by official means. API keys and settings that lead to other billing must be removed or refused.
- A program must not read, copy or change stored sign-ins, sign anyone in or out, or work around limits.
- If the CLI handles untrusted text, it must run in a separate environment, without access to the program's data or other credentials.
- Users must be warned that a subscription can still lead to extra charges.

## Answers

Every backend returns the same form. The program checks answers and runs any tools itself, with the same rules for every backend.

| Field | Meaning |
|---|---|
| text, structured result | what the model produced |
| status | complete, incomplete or refused |
| model | as reported by the provider |
| input, output, cached, reasoning tokens | as reported |
| request or session id | as reported |
| duration | measured |
| cost | see below |

A value that was not reported is null. It must not be guessed, or shown as zero.

## Errors

| Category | Meaning | Retried | Ends the run |
|---|---|---|---|
| `invalid_configuration` | settings wrong or incomplete, or a malformed request | no | yes, unless it concerns one request |
| `unsupported_capability` | unknown model or unsupported effort | no | yes |
| `missing_executable` | CLI not installed | no | yes |
| `missing_authentication` | no key, or not signed in | no | yes |
| `incompatible_authentication` | signed in, but not with a subscription | no | yes |
| `authentication_failed` | credentials refused | no | yes |
| `subscription_exhausted` | allowance used up | no | yes |
| `api_quota` | no quota or credit, or a spending limit reached | no | yes |
| `rate_limited` | too many requests for the moment | yes | no |
| `timeout` | no answer in time | yes | no |
| `transient` | temporary failure | yes | no |
| `invalid_response` | incomplete, refused or malformed answer | no | no |
| `security_policy` | the backend did something forbidden | no | yes |
| `cli_failure` | the CLI or its container failed | no | no |

When an error ends the run, finished work and the state needed to resume are kept, the reason is recorded, and the exit code is not zero. A malformed answer may lead to a new, different
request, a small and fixed number of times.

## Records

- **At the start**, show provider, backend, model, effort, time limit, retries, concurrency, kind of sign-in, and billing warnings.
- **With the results**, record provider, backend, requested and reported model, effort, numbers of requests, successes, failures and retries, total request time, tokens, cost, and what ended the run.
- **Keep costs apart:** money billed to an API account, use of a subscription, and what a subscription's use would have cost through the API. The last is hypothetical, and must be labelled so.
- **Never log** keys, tokens, authorization headers, raw CLI diagnostics, or whole prompts and answers.

## Changes

Adding a value or an option raises the minor version. Renaming, removing or changing the meaning of one raises the major version. Each project should have a test that fails when a name or value changes.
