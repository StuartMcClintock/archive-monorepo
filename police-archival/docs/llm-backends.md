# LLM backends

The model decides which links to open and download. You choose how that model is reached. The shared
option definitions are in [llm-contract.md](llm-contract.md); this page covers this repository.

**Only Codex with a ChatGPT login has run for real.** Claude Code 2.1.358 was run on a Mac with these
options against a fake local model: it offered no tools and answered the three agents of that time correctly. Its login,
billing and Linux binary are unproven until your first run. The API backends have only been tested with
scripted responses.

| Provider | Backend | Compose profile | Authentication | Paid by |
| --- | --- | --- | --- | --- |
| OpenAI | API (Responses) | `openai-api` | `secrets/openai_api_key` | API account |
| OpenAI | CLI (`codex exec`) | `openai-cli` | ChatGPT login in a dedicated volume | ChatGPT plan |
| Anthropic | API (Messages) | `anthropic-api` | `secrets/anthropic_api_key` | API account |
| Anthropic | CLI (`claude -p`) | `anthropic-cli` | Claude login in a dedicated volume | Claude plan |

## Before using a subscription

- **It can still cost money.** ChatGPT plans can automatically spend credits you already have once
  included limits run out. Claude plans can continue on paid usage credits if you have turned them
  on. This application cannot disable or cap either, and shows a warning at startup. Check
  <https://chatgpt.com/settings/usage>, or Settings > Usage on claude.ai, before a run.
- **The providers prefer API keys for automation.** OpenAI's documentation recommends API keys for
  automation and describes ChatGPT login on trusted private runners as an advanced option. Anthropic
  says plan logins are for ordinary use of Claude Code, and does not allow a product to route other
  people's requests through them. Neither explicitly addresses a personal tool like this one. Use only
  your own login, for your own runs, and read the current terms first.
- **Limits are shared** with your other use of the same plan. That includes `claude -p` with a plan login,
  [according to Anthropic](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)
  in December 2026.

## Set up an API backend

1. Create a key for this project only, with a spending limit.
2. Save it as described in [secrets/README.md](../secrets/README.md).
3. Start that broker: `docker compose --profile openai-api up -d` (or `anthropic-api`).

Outside Compose, a broker also accepts `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` from its environment.
It refuses to start if the other provider's key is present, or if both the variable and the file are.

## Set up a CLI backend

1. Download the official **Linux** binary for your CPU architecture, and its published checksum:
   [Codex releases](https://github.com/openai/codex/releases) or
   [Claude Code setup](https://code.claude.com/docs/en/setup). Verify it, then save it as `vendor/codex`
   or `vendor/claude`. Claude Code is at
   `https://downloads.claude.ai/claude-code-releases/<version>/linux-x64/claude`, and its checksum is in
   `manifest.json` in the folder of that version.
2. Put the binary's SHA-256 in `.env` as `CODEX_CLI_SHA256` or `CLAUDE_CLI_SHA256`. The image build
   fails if it does not match.
3. Build: `docker compose --profile openai-cli build` (or `anthropic-cli`).
4. Log in once, inside the container. You do this yourself; the application never starts a login.

   ```sh
   docker compose --profile openai-cli run --rm --entrypoint codex llm-openai-cli login --device-auth
   docker compose --profile anthropic-cli run --rm --entrypoint claude llm-anthropic-cli auth login
   ```

   Choose the ChatGPT or Claude plan, not an API key or Console account. The login stays in its own
   Docker volume. Do not mount or copy your personal `~/.codex` or `~/.claude`.
5. Do the CLI isolation checks in [deployment.md](deployment.md), then set
   `llm_cli_broker_is_isolated: true` in the attestation.
6. Start it: `docker compose --profile openai-cli up -d`.

To log out, use the same command with `logout`, or `auth logout` for Claude, or delete the volume.

The code was written against Codex 0.169.0 and Claude Code 2.1.358. Repeat the checks whenever you
change a binary.

## Commands

Start the matching broker first. Every flag also works on `preflight`, which checks everything and
collects nothing. Use `--mode incremental` in the same way.

```sh
docker compose run --rm collector collect --live --mode backfill \
  --llm-provider openai --llm-backend api --llm-model <model-id>

docker compose run --rm collector collect --live --mode backfill \
  --llm-provider openai --llm-backend cli --llm-model <model-id> --llm-effort medium

docker compose run --rm collector collect --live --mode backfill \
  --llm-provider anthropic --llm-backend api --llm-model <model-id> --llm-effort medium

docker compose run --rm collector collect --live --mode incremental --workers 4 \
  --llm-provider anthropic --llm-backend cli --llm-model <model-id>
```

You can set the same options as `ARCHIVE_LLM_*` in `.env` or under `llm` in `config/collection.yaml`.
Flags win over variables, and variables win over the file. To use a provider's default effort, leave
effort unset in all three places.

### Several at once

`--workers N` works on N departments at a time in `collect` and `scout`, and on N agencies in
`find-websites`. It also allows N model requests at once, unless you set `--llm-max-concurrency` or
`ARCHIVE_LLM_MAX_CONCURRENCY` yourself. Without `--workers`, `run.workers` jobs take turns at the model.
The ceiling is `run.max_workers`. In `collect`, departments that only wait for slow downloads come on top of N.

- A plan's limit is used up faster, not further: the tokens per department stay the same.
- OpenAI advises against sharing one Codex login between simultaneous jobs. If Codex reports
  `authentication_failure` after a parallel run, log in again and use fewer workers.
- Requests to one website or search service keep their pace, and the browser opens `BROWSER_TABS`
  addresses at a time, 4 unless you set it. `summary.md` says how long pages waited for a free tab. If that
  is more than a few seconds, more workers only make the line longer: a page that waits too long fails as a timeout.
- Waiting for a free model slot counts toward a department's `agent_timeout_seconds`.

## Reasoning effort

| Combination | Unsupported effort is found |
| --- | --- |
| Anthropic API | Before the run, from documented rules and the Models API |
| Anthropic CLI | Before the run, from documented rules. Claude Code lowers an unsupported level without saying so, so effort needs a full model ID, such as `claude-<family>-<version>` |
| OpenAI API | At the first model request, which the provider rejects. The run then stops |
| OpenAI CLI | At the first model request, if Codex passes the level through. OpenAI does not document this |

An organization can also cap effort in Claude Code. The application cannot see that.

## Comparing models and effort levels

To see whether a stronger setting finds more, collect the same few departments once with each:

```sh
docker compose run --rm collector collect --live --mode backfill --workers 8 \
  --department <id> --department <id> \
  --compare <model-id>:medium --compare <model-id>:high --compare <model-id>:medium
```

- Each setting starts with an empty archive of its own, in `comparisons/<time>/` below the archive, so none profits from what
  was found before. The real archive, its memory, the dashboard and the Wayback list do not change.
- The settings run one after another, and cost as much as that many normal runs. Model answers vary, so name one setting twice:
  the difference between its two runs is chance.
- `report.md` has the numbers and is printed at the end. It counts what the model chose, **not whether that was right**. Judge
  that with `differences.jsonl`, which has every address that not all settings chose, or not as the same kind.
- After a plan limit that ends the run, or a stop of the computer, the report covers the settings that ended. There is no resuming.
- The folder counts toward `storage.max_total_bytes`. Delete it when you have decided.

## Trying other settings within a run

`run.model_experiment` in the settings file gives a share of the departments another model or effort. The other departments get the
baseline. Everything they find goes to the real archive, as always.

- Chance decides, from the department's id alone. Only departments that no model worked on before take part, and each keeps its
  setting when a run is continued, also if you change the shares. A setting you remove gives way to the baseline.
- A run with another setting than the baseline does not take part. `--no-experiment` turns it off for one run.
- If a setting fails for a reason of its own, such as a plan's limit for one model, the baseline takes over its departments for the rest
  of the run. Those do not count in the comparison. A limit for all models pauses the run as usual.
- Each file in `department-results/` has the model, the effort, who answered how often, and the estimated cost in `llm`. The log of a
  department has the setting in its first line, so a run that was cut off has it too.

`model-report` compares the settings, and writes a folder below `model-reports/` in the archive. It changes nothing else, so you can use it
while a collection is running:

- `report.md`: records, categories, turns, tokens and costs. More records are not better if they are wrong, so judge those too:
- `sample.csv`: the same number of records from each setting, mixed, without saying which setting chose them. Fill in the last column.
  Open `sample-key.csv` only afterwards: it says which number belongs to which setting.
- `departments.json`: the numbers of each department.

Departments differ enormously. With about 600 per setting, expect to recognize a difference of a third in the records, not one of a tenth.

## Isolation

Each combination has its own broker container, which holds one key or login. Provider and backend are
fixed when it starts. A caller can send an observation, a model ID, an effort level, a timeout and which of the
four agents is asking, and the broker supplies the rest. Set `llm.allowed_models` to restrict the model IDs too.

A CLI is a coding agent, so it gets extra restrictions:

- A new process per request, with no shell, no session, an empty working directory and an environment
  built from scratch. API keys and cloud settings are never passed on.
- Website text travels only on standard input, never in an argument.
- The CLI's tools, web search, MCP, plugins, hooks, memory and project instructions are switched off.
- The broker watches the event stream and kills the process group at the first tool event. That ends the
  run, because it means the restrictions failed.
- The container has no route out except a proxy that allows only that provider's hosts. For Codex,
  `api.openai.com` is not among them, so API billing cannot work even by mistake.
- It has no access to the archive, quarantine, documents, AWS credentials or the Docker socket.

**Codex has no single switch that removes every tool.** Version 0.169.0 also still lists `unified_exec` as
enabled after it is told to disable it. The shell tool is off, but the event watch and the container are
what you should rely on. If that is not acceptable to you, use another backend.

The login itself must be readable by the CLI. A CLI that is compromised could misuse it, though only
through its provider's own hosts.

## Which configuration did a run use?

`collect` prints the resolved configuration at startup. Afterwards, look at the Model section of
`runs/<run-id>/summary.md`, or `llm` in `summary.json`:

- `requested_model` is what you asked for. `actual_models` counts what the provider reported. Codex does
  not report a model, so it shows `not reported`.
- A null token count means nobody reported it. It does not mean zero.
- `provider_reported_charge_usd` is always null, because no backend reports a real charge.
- `api_equivalent_estimate_usd` is Claude Code's estimate of the price at API rates. It is not a bill.
- `halted_by` and `quota_termination` say why model access stopped early.

## Switching

Let the current run finish. Stop the old broker, for example `docker compose stop llm-openai-api`. Start
the new profile, run `preflight` with the new flags, then collect. The archive does not depend on the
backend, so the next run continues from what is there. Nothing switches automatically.

## Troubleshooting

`collect` exits 0 on success, 1 if a department failed, 2 for a configuration error, 3 if a check refused
to start, and 4 if model access stopped the run. After 4, archived files are kept; fix the cause and
run again.

| Message | What to do |
| --- | --- |
| `LLM configuration is incomplete` | Set the options it names |
| `broker_unavailable` | Start the profile for this provider and backend |
| `missing_executable` | Rebuild the CLI image with the binary in `vendor/` |
| `missing_authentication` | Log in, as above |
| `incompatible_authentication` | The CLI is using an API key, token or cloud account. Log in with the plan |
| `authentication_failure` | Replace the key, or log in again |
| `unsupported_model_or_effort` | Check the model ID for this backend, or omit `--llm-effort` |
| `subscription_exhausted` | Wait for the limit to reset. Check your credits settings |
| `api_quota_exhausted` | Check billing and spend limits |
| `local_budget_exhausted` | Restart the broker, or raise `llm.broker_token_ceiling`; `null` turns it off |
| `security_violation` | Do not work around it. Read the code after the colon and review the CLI version |
| `cli_failure` | Run the CLI's own status command in the container. Its output is not logged |

## Tests

`python -m unittest discover -s tests -t .` covers all four backends without accounts, keys, installed
CLIs or network access. Stand-in scripts take the place of the CLIs. These tests show how this code
behaves. They do not show that a real login, subscription billing or isolation works.
