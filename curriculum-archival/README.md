# K–12 Curriculum Archive

A long-lived, private archive of what U.S. K–12 schools teach. `PROJECT_OBJECTIVE.md` explains why it exists.

It has two parts:

- **`registry/`**: a local database of every school and district in the NCES directories. See `registry/README.md`.
- **`archiver/`**: an agent that takes one school from the registry, finds its curriculum materials, and preserves them.

> **Status:** the archiver was written without being run. None of its code, tests, containers or security controls has been executed.
> Work through [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) in an isolated VM before relying on any of it, and do not run it on your own computer.

## Use, inside the VM

```
eval "$(python3 ../images/pins.py env --shell)"             # once per terminal: the pinned images
docker compose run --rm registry search "school name" --state TX   # find a school's id
docker compose run --rm agent collect <id> --llm-provider anthropic --llm-backend api --llm-model claude-sonnet-5-6
                                                            # one school, by registry id or NCES id
docker compose run --rm agent collect --file /evaluation/schools.txt     # with the model set in config/local.toml or .env
docker compose run --rm agent show <registry id>            # its latest manifest
docker compose run --rm agent reprocess <id>                # extract text again; downloads nothing
```

A registry id looks like `nces:sch:` or `nces:pss:` followed by a number.

Each batch ends by printing the location of its report. Open `data/reports/collection/<batch>/index.html` in a browser.

## Choosing a model

`collect` needs a provider, a backend and a model. Nothing is chosen by default, because that could cost money that nobody meant to spend.

| | `--llm-backend api` | `--llm-backend cli` |
|---|---|---|
| `--llm-provider openai` | OpenAI API, billed to an API key | Codex CLI, signed in with a ChatGPT plan |
| `--llm-provider anthropic` | Anthropic API, billed to an API key | Claude Code CLI, signed in with a Claude plan |

One choice applies to a whole run, and the archiver never switches to another. The same settings can come from `ARCHIVE_LLM_*` variables or
`config/local.toml`. [docs/llm-backends.md](docs/llm-backends.md) covers setup, sign-in and billing. The other commands need no model.

## Where things are

```
data/archive/TX/public/<school>__<id>/
  manifest.json                      the latest run: status, sites, pages, documents, failures, usage
  runs/                              every earlier manifest
  documents/<type>__<title>__<id>/
    versions/<time>__<checksum>/
      original/                      the file exactly as downloaded, read-only
      content.md, content.json       extracted text
      metadata.json                  source, dates and how they were determined, checksum, scan, extraction
data/state/                          database of runs and documents, and security.jsonl
data/quarantine/                     files being checked; infected/ holds rejected ones
```

Back up `data/archive/` and `data/state/` together. Every fact about a document is also in the JSON files beside it, so the archive can be read
without the database.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how a run works, what each status means, design choices, and **decisions for you**
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): setting up the VM, testing it, running it, inspecting results
- [docs/SECURITY.md](docs/SECURITY.md): what the code enforces, and what the VM and firewall must
- [docs/llm-backends.md](docs/llm-backends.md): API keys or subscriptions, setup, billing, troubleshooting
- [docs/llm-contract.md](docs/llm-contract.md): the option names and rules shared with other projects
- [docs/EVALUATION.md](docs/EVALUATION.md): measuring quality on a sample of schools
