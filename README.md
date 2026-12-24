# archive-monorepo

Tools for preserving public U.S. records that have lasting historical value but tend to vanish when websites change,
institutions close, or older files are taken down.

Each project here covers one kind of record. An LLM agent finds the relevant material on official websites, and
ordinary code decides what may be fetched, checks each file, and stores the original with its source, dates and checksum.

## Projects

| Project | What it preserves | Starting point | Status |
| --- | --- | --- | --- |
| [`curriculum-archival/`](curriculum-archival/README.md) | What K–12 schools teach: course catalogs, curriculum guides, syllabi, graduation requirements | A school from the included registry of NCES schools and districts | The registry works. The archiver has **never been run**. |
| [`police-archival/`](police-archival/README.md) | Published police calls-for-service logs, dispatch logs and historical CAD records | Departments and websites that you approve, with an included registry of US agencies to choose from | MVP, **tested only against synthetic data** |

Neither project has collected from a real website yet. The reasoning behind each is in the
[curriculum objective](curriculum-archival/PROJECT_OBJECTIVE.md) and the
[police archive overview](police-archival/police-call-archive-overview.md).

## Shared principles

- **Originals come first.** Files are kept exactly as downloaded. Extracted text is stored beside them, never instead of them.
- **History is not overwritten.** Repeat runs save changed documents as new versions.
- **Gaps are reported.** Missing, blocked, unsupported and failed items are recorded, not passed off as complete coverage.
- **The model proposes and code decides.** The model cannot choose file paths, approve new sites or exceed its budget.
- **Everything downloaded is untrusted.** Files are quarantined, virus-scanned, and parsed in a container with no network access.
- **Collection is restrained.** By default, both projects obey robots.txt. They limit their request rates, and do not go behind logins.

## Getting started

The projects are independent. Each has its own dependencies, configuration, Compose file and archive, so run commands from
inside the project's folder.

**Look up a school.** This part needs only Python 3.9 or later. The database is not in Git, so the first command downloads
the NCES files and builds it (about 600 MB).

```sh
cd curriculum-archival
python3 -m registry update
python3 -m registry search "austin" --state TX --offers 9
```

**Run the police archive's tests.** These need Python 3.12 or later, and use no network or API keys.

```sh
cd police-archival
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements/dev.in
python -m pytest
```

**Collect for real.** Do not start with `docker compose up`. Work through the project's deployment guide first, on an isolated
machine or VM, because collection opens untrusted files and can cost money:

- [Curriculum deployment](curriculum-archival/docs/DEPLOYMENT.md) and [security](curriculum-archival/docs/SECURITY.md)
- [Police deployment](police-archival/docs/deployment.md) and [security](police-archival/docs/security.md)

**Docker images.** Both projects take every image from [`images/pins.conf`](images/README.md), pinned by digest. Nothing builds without one. Run
`python3 images/pins.py check` to check them.

**Run on AWS.** [`infrastructure/`](infrastructure/README.md) describes one EC2 instance that can serve as this machine for both projects, managed from your Mac with
`./infra`. It has **never been deployed**. `./infra validate` and `./infra plan` work without AWS. `./infra provision` creates resources that cost money, and asks first.

## Choosing a model

Both projects use the same `--llm-*` options and `ARCHIVE_LLM_*` environment variables. You must choose all three of these,
because the choice decides who is billed:

| Option | Values |
| --- | --- |
| `--llm-provider` | `openai` or `anthropic` |
| `--llm-backend` | `api` (billed to an API key) or `cli` (Codex or Claude Code, signed in with a subscription) |
| `--llm-model` | Any model ID the provider accepts |

Neither project ever switches provider, backend or model by itself. They share these conventions but no application code, and each keeps its own
copy of the contract ([curriculum](curriculum-archival/docs/llm-contract.md), [police](police-archival/docs/llm-contract.md)).
A change to the shared options belongs in both.

## What stays out of Git

Archives, quarantined files, databases, `.env` files and everything in `secrets/` except its README are ignored, as is `infrastructure/config/local.env`. Back up
archives separately: a clone of this repository does not contain them. They can also include personal information that
an agency or school published, so restrict who can read them.
