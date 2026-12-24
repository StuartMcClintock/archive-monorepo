# Model backends

`collect` can use OpenAI or Anthropic, each in two ways:

| Provider | Backend | What runs | Sign-in | Billing |
|---|---|---|---|---|
| `openai` | `api` | OpenAI Responses API | `secrets/openai_api_key` | per token, to the API account |
| `openai` | `cli` | Codex CLI, `codex exec` | a ChatGPT plan | the plan's allowance, then possibly credits |
| `anthropic` | `api` | Anthropic Messages API | `secrets/anthropic_api_key` | per token, to the API account |
| `anthropic` | `cli` | Claude Code CLI, `claude -p` | a Claude plan | the plan's allowance, then possibly credits |

> **Status:** written from the providers' documentation of December 2026, and never run. In particular, no sign-in, subscription request or container described here
> has been tried. "Check at first use" below lists what to confirm.

## Which backend

Start with `api`. Each request has a known price, a spending limit can be set at the provider, and OpenAI recommends API keys for automation. The `cli`
backend makes sense if you have a plan with allowance to spare. It is slower, because a program starts for every request. It also shares its
allowance with your own use of the plan, and it depends on programs that change often.

Both providers write their plan rules for people using their tools. Read the current terms before running large batches on a plan.

## Commands

Run inside the VM. Replace `<id>` with a school's registry id.

```
docker compose run --rm agent collect <id> --llm-provider openai    --llm-backend api --llm-model gpt-6.1-terra
docker compose run --rm agent collect <id> --llm-provider openai    --llm-backend cli --llm-model gpt-6.1-terra
docker compose run --rm agent collect <id> --llm-provider anthropic --llm-backend api --llm-model claude-sonnet-5-6
docker compose run --rm agent collect <id> --llm-provider anthropic --llm-backend cli --llm-model claude-sonnet-5-6

# With a chosen effort
docker compose run --rm agent collect <id> --llm-provider openai    --llm-backend cli --llm-model gpt-6.1-terra     --llm-effort medium
docker compose run --rm agent collect <id> --llm-provider anthropic --llm-backend api --llm-model claude-sonnet-5-6 --llm-effort medium

# Check the key or sign-in without making a model request
docker compose run --rm agent check --llm-provider anthropic --llm-backend cli --llm-model claude-sonnet-5-6
```

## Settings

| Option | Variable | In `config/local.toml`, under `[llm]` | Default |
|---|---|---|---|
| `--llm-provider {openai,anthropic}` | `ARCHIVE_LLM_PROVIDER` | `provider` | none, required |
| `--llm-backend {api,cli}` | `ARCHIVE_LLM_BACKEND` | `backend` | none, required |
| `--llm-model MODEL_ID` | `ARCHIVE_LLM_MODEL` | `model` | none, required |
| `--llm-effort {low,medium,high,xhigh,max}` | `ARCHIVE_LLM_EFFORT` | `effort` | not set |
| `--llm-timeout-seconds INTEGER` | `ARCHIVE_LLM_TIMEOUT_SECONDS` | `timeout_seconds` | 180 |
| `--llm-max-retries INTEGER` | `ARCHIVE_LLM_MAX_RETRIES` | `max_retries` | 2 |
| `--llm-max-concurrency INTEGER` | `ARCHIVE_LLM_MAX_CONCURRENCY` | `max_concurrency` | 1 |

An option on the command line wins over a variable, a variable over the file, and the file over the default. An empty variable counts as not set. Variables can be
put in `.env`. Only `collect` and `check` read these settings.

### Effort

- Without an effort, none is sent, and the default applies. That default can differ between backends: for `gpt-6.1-terra`, the API uses `medium`,
  while Codex's own model list says `low`. **Set the effort explicitly when you compare backends.**
- `[models]` in `config/default.toml` lists which efforts each known model accepts with each backend. An effort that is not listed is refused before collection.
- For a model that is not listed, the `api` backend passes the effort on and shows a warning. The `cli` backend refuses it, because Claude Code silently
  lowers an effort that a model lacks. To use one, look it up and add the model to `[models]`.
- Model ids can differ between a provider's API and its CLI, and a plan may not include every model.

## Setting up `api`

1. Create a key for this project only, and set a monthly spending limit at the provider.
2. Put it in `secrets/openai_api_key` or `secrets/anthropic_api_key` (see `secrets/README.md`).
3. Run `check`. It confirms that a key is present, but the first request is what shows whether it works.

Only the chosen provider's key is read. Optional: `limits.cost_usd` stops a school at an estimated cost.

## Setting up `cli`

The CLIs run in their own containers, never in the agent's and never on your computer.

```
agent ── infer network ── inference-openai or inference-anthropic ── llm network ── llm-proxy ── provider
```

An inference container accepts the text of one request and returns one answer. It has no archive, documents or API keys, and its proxy allows only the
provider's addresses. It runs one provider's CLI with fixed options, which no request can change. This keeps page text away from anything the CLI could do with it.

1. Choose the versions to install, and set them in `.env`. `gpt-6.1-terra` needs Codex 0.159.0 or later. The Claude Code settings used here need 2.1.285 or later.
   ```
   CODEX_VERSION=<version>
   CLAUDE_CODE_VERSION=<version>
   ```
2. Build and start the one you need:
   ```
   docker compose --profile cli-openai build && docker compose --profile cli-openai up -d --wait
   docker compose --profile cli-anthropic build && docker compose --profile cli-anthropic up -d --wait
   ```
3. Sign in once, with the CLI's own procedure. Each command prints an address to open in a browser on any computer.
   ```
   docker compose exec inference-openai codex login --device-auth       # choose ChatGPT; device sign-in may first need to be allowed in your ChatGPT settings
   docker compose exec inference-anthropic claude auth login            # choose the Claude account, not the Console
   ```
4. Run `check` with your options.

The sign-in stays in a Docker volume (`login-openai` or `login-anthropic`). Treat it like a password: leave it out of backups and snapshots that you share, and remove it by
signing out (`codex logout`, `claude auth logout`) or deleting the volume. Never copy a sign-in from your own computer.

Claude sign-ins end after a while even if they are in use. `docker compose exec inference-anthropic claude auth status --text` shows when.

`inference-openai` accepts one request at a time, because OpenAI says not to share one sign-in between jobs that run at once. `inference-anthropic` also starts with one.
To allow more, set `ANTHROPIC_CLI_JOBS` in `.env` and raise `max_concurrency` to match.

## Subscriptions and charges

**Being signed in with a plan does not guarantee that nothing more is charged.**

- **ChatGPT:** after the included usage, Codex can use credits that the account already holds.
- **Claude:** if usage credits are turned on for the account, use beyond the allowance is billed to them.

The archiver cannot see, prevent or limit this. It shows a warning at the start of each run. To rule out extra charges, turn off credits and automatic top-ups in the account's own settings.

What the archiver does ensure:

- API keys and variables that would change the account or server are never passed to a CLI. If the inference container has any, it refuses to work.
- The sign-in is checked with `codex login status` or `claude auth status` before every request. Anything other than a plan is refused. For Claude, each answer must also confirm that no API key was used.
- It never switches provider, backend, model or account, never signs you in or out, and never works around a limit.

When an allowance, quota or credit runs out, no more requests are made. Archived documents are kept, the batch ends with exit code 1, and the ids to collect again are printed.
Collecting a school again starts its exploration over, but recognizes what is already archived.

## What was used, and what it cost

`docker compose run --rm agent show <id>` and the batch report include:

- `model`: provider, backend, requested model, reported model, effort. Codex does not report which model answered, so `reported` is empty for it.
- `usage`: requests, failures, retries, time, tokens, and how many requests did not report usage. `null` means unknown, not zero.
- `estimated_cost_usd`: only for `api`, calculated from the prices in `[models]`. The provider's bill is what counts. Requests that timed out may have been billed without appearing here.
- `api_equivalent_usd`: only for Claude Code, which reports what the tokens would have cost through the API. **It is not a charge.**
- `model_error`: why the model stopped, for example `subscription_exhausted`.

## Switching backends safely

1. Let the current batch finish, or stop it with `Ctrl-C`.
2. Change the settings. Look for leftovers in `.env`, since variables win over `config/local.toml`.
3. Run `check` with the new settings, and read the lines it prints.
4. Collect one school and look at `model` in its manifest.

Documents and earlier manifests are unaffected.

## Troubleshooting

| Problem | What to do |
|---|---|
| `invalid_configuration` | The message names the setting |
| `unsupported_capability` | The model or effort is not available to this account or with this backend. Update the CLI, or choose another |
| `missing_authentication` | Add the key, or sign in with the command in the message |
| `incompatible_authentication` | The CLI is signed in with an API key or another account type, or a listed variable must be removed |
| `authentication_failed` | The key was revoked, or the sign-in expired |
| `subscription_exhausted`, `api_quota` | Wait for the allowance to renew, or look at the account's limits |
| `rate_limited`, `transient` | Lower `max_concurrency`, or try later |
| `timeout` | Raise `timeout_seconds`. High efforts can take minutes |
| `invalid_response` | For the `api` backend, answers may be cut off: raise `limits.max_output_tokens` |
| `security_policy` | The CLI had a tool active, used one, or answered with another model. Do not work around it. Compare the installed version with its release notes |
| `cli_failure`, container not running | `docker compose logs inference-openai` or `inference-anthropic`, then `docker compose logs llm-proxy`. `TCP_DENIED` there means that the CLI needs an address missing from `deploy/squid-llm.conf` |

## Check at first use

1. `check` passes with each backend you plan to use.
2. The addresses in `deploy/squid-llm.conf` are enough. OpenAI does not document the ones that Codex uses.
3. Codex starts under `deploy/codex-requirements.toml`, and does so in a container without user namespaces.
4. Claude Code lists no tools except `StructuredOutput`. Requests fail with `security_policy` if it does.
5. After the first requests, the provider's usage page shows them under the plan and not as API use.
6. From the inference container, other addresses are unreachable. Both must fail:
   ```
   docker compose exec inference-openai node -e "fetch('https://example.com').then(r => console.log('REACHED', r.status), e => console.log('blocked', e.cause?.code))"
   docker compose exec inference-openai python3 -c "import urllib.request as u; print(u.urlopen('https://example.com', timeout=10).status)"
   ```

Repeat these after each CLI update. Anthropic has announced that `claude -p` will later start in "bare" mode by default. That mode ignores plan sign-ins, so the `cli` backend would then
stop with an error until it is adapted.

## Running the tests

```
docker compose run --rm test python -m unittest -v tests.test_llm
```

They need no network, account, key or CLI. They replace the SDKs with stand-ins and the CLIs with a small script. They show that this code does what it is meant to with the answers that
the documentation describes. They do not show that a sign-in works, how a provider bills, or that the containers are isolated.

## Sources

- OpenAI: [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra), [error codes](https://developers.openai.com/api/docs/guides/error-codes),
  [reasoning](https://developers.openai.com/api/docs/guides/reasoning), [Codex models](https://learn.chatgpt.com/docs/models), [Codex configuration](https://learn.chatgpt.com/docs/config-file/config-reference),
  [Codex source](https://github.com/openai/codex)
- Anthropic: [preserved thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking), [Claude Code authentication](https://code.claude.com/docs/en/authentication),
  [model configuration](https://code.claude.com/docs/en/model-config), [environment variables](https://code.claude.com/docs/en/env-vars), [settings](https://code.claude.com/docs/en/settings-reference)
