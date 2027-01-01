# Police call archive

Preserves call logs, minutes, news and other records of community life and policing that US police
departments and municipalities have already published, before the pages that hold them disappear.
Original files are kept byte for byte, with provenance, checksums, version history and an honest
account of what is missing. Project background is in
[police-call-archive-overview.md](police-call-archive-overview.md).

**Status: MVP, tested only against synthetic data.** The containers, ClamAV and the isolation checks have
been run once on one Mac, with fake websites and a fake model. No real website, LLM provider, model CLI or
real malware has been involved. Read [docs/deployment.md](docs/deployment.md) before going live.

## Scope

Collected, in seven categories:

| Category | What belongs to it |
| --- | --- |
| `calls` | Calls for service, dispatch and CAD records, datasets, incident logs, blotters, citations |
| `meetings` | Minutes, transcripts, agendas and packets of every public body on the website, not only the police board |
| `residents` | Surveys, listening sessions, task forces, comment letters, service requests such as 311 |
| `news` | News releases, crime alerts, accounts of unsolved cases |
| `accountability` | Use of force, complaints, stops, reviews of shootings and pursuits, oversight, and the use of drones, plate readers, cameras and military equipment |
| `newsletters` | Newsletters, and regular reports of a town manager |
| `notices` | Sheriff's sales, found property and stray livestock, code enforcement |

Not collected: lists of people such as arrest logs and jail rosters, case and crash reports, policy manuals,
annual reports, crime totals, plans, budgets, ordinances, jail compliance and staffing reports, scanner audio,
live feeds, or anything behind a login. The code refuses lists of people. For the rest, the model decides by
its instructions, so a few unwanted files can slip in.

`run.categories` sets what to collect, and `--category` replaces it for one run. An incremental run rechecks only
files of those categories. Many of these records name private people. Decide how to handle that before you publish.

The collector does not discover departments, bypass access
controls, normalize incidents, search for people, compress files or upload to the cloud. Agency redactions are
preserved as published.

PDF, CSV, JSON, XLSX, DOCX, text and web pages are saved. Scanned PDFs go through text recognition (OCR), in English,
for up to two minutes per file. `extraction_detail` in the manifest says how sure it was
(`ocr_confidence`), how many pages were left (`scanned_pages_not_read`), and how many could not be parsed
(`pages_with_errors`). Old Word files (`.doc`), images, audio and
video are reported as unsupported.

A source that needs JavaScript or an unsupported format is recorded as unsupported, not worked
around.

## Finding departments

[`registry/`](registry/README.md) is a local database of 19,645 US law enforcement agencies, built from FBI,
Census Bureau and .gov data, with an official website for many of them. It prints entries to review for
`departments.yaml`. It needs only Python 3.9 or later, and the collector never uses it.

Two more agents can prepare a collection. The **finder** searches the web for missing websites, and the
**scout** maps which records a department publishes, and where. Both only propose, and you decide:
[docs/discovery.md](docs/discovery.md).

```sh
python3 -m registry update                       # once: download the sources and build
python3 -m registry search --state TX --website  # largest first
python3 -m registry draft TX2270100              # an entry to review
```

## How it works

```
                 departments.yaml (operator-approved hosts)
                        |                     |
 websites <-- HTTPS -- gateway <-- fetch -- collector -- observation --> LLM broker --> provider
                                             |     |               (holds one key or login)
                                    scan via |     | jobs / results
                                       clamd-+     +-- processor (no network, parses documents)
                                             |
                                          archive/  -->  handoff/*.json for a future uploader
```

Each department runs as an independent job with its own state, budgets, timeout and logs:

1. **Revisit** (incremental only): recheck known files with ETag, Last-Modified and SHA-256.
2. **Seed**: open the configured starting pages, registered collection pages, and the pages on which earlier runs
   found records or did not get done. The model sees only links that no earlier run decided on.
3. **Decide**: the model sees one bounded JSON observation and picks from nine fixed tools.
4. **Act**: deterministic code validates and performs each choice, then returns to 3. Files go into a queue, so the
   model gets to see the whole website before a long series is downloaded.
5. **Second look**: once the model is done, open dull pages of earlier runs whose time has come, and return to 3 if
   they have new links. Links that were skipped as "not a record", or passed over, come back once.
6. **Download**: work through the queue without the model, in the order of `storage/queue.py`: call logs and notices,
   which vanish first, before minutes, and very large files last. If a link led to a page, return to 3.
   If an earlier run left files in the queue, this step also comes first.

The model refers to links by id (`L12`), never by URL, so it cannot invent a destination. It cannot
approve a domain, name a file, or set a date that is not written on the page. The workflow is a small
explicit state machine in [`agent/workflow.py`](src/police_archive/agent/workflow.py); LangGraph
would have added a dependency without removing any code. More detail:
[docs/architecture.md](docs/architecture.md).

## Archive layout

```
archive/
  US/<state>/<department-id>/
    department.json  sources.json  coverage.json  memory.json
    queue.json  left-out.json
    <year | year-range | unknown-coverage>/
      originals/     2023-01-05_calls-for-service-log_<document>_v001.pdf
      extracted/     ..._v001.text.txt
      manifest.jsonl one line per preserved version, with all metadata
  runs/<run-id>/     summary.md  summary.json  department-results/  logs/
  handoff/<department-id>/<collection-id>.json
  maps/              what the scout saw on each website
  archive-index.sqlite
```

The name of a file says what it is, such as `2026-10-27_meeting-minutes_...`. `coverage.json` lists the periods and
gaps of the call records, and how many files of each category there are, from when to when. For minutes
and newsletters, a run reports only silences of more than three months.

`sources.json` lists every saved file by its address, and `memory.json` the pages that were opened and the links that
were decided against. Later runs need both, the manifests and `handoff/`, so back them up and never remove them. The
files in `originals/` and `extracted/` can be moved elsewhere once a handoff lists them: the collector does not
fetch them again. Without `memory.json`, the next run explores the website again, and nothing else is lost.

`queue.json` holds files that were chosen but not downloaded yet, for example because the server stopped. The next run
begins with them, also if no model is available. Agendas wait until the pages were read, because of their minutes. A file that fails is tried in three runs. `left-out.json` lists
the files that are not saved here, with address, kind, title and date, so that the
[Wayback Machine](docs/wayback.md) can keep them. If it is lost, the pages have to be read again, so back it up too.

Manifests are authoritative. The SQLite index is a convenience that is rebuilt from them. Coverage is
reported as `partial` or `unknown`, never as complete: the tool can show what it found, not what an
agency never published.

## Configuration

| File | Purpose |
| --- | --- |
| `config/collection.yaml` | LLM selection, workers, budgets, hard limits, storage |
| `config/departments.yaml` | Departments, seed URLs and approved hosts. Copy the `.example` file |
| `config/deployment-attestation.yaml` | Operator sign-off required for live mode |
| `.env` | Archive location, LLM selection, live switch. No secrets |
| [`../images/pins.conf`](../images/README.md) | Docker images by digest, shared with the curriculum project |
| `secrets/openai_api_key`, `secrets/anthropic_api_key` | For API backends; each goes only to its broker |
| `secrets/internet_archive_key` | Only for [submitting to the Wayback Machine](docs/wayback.md) |
| `secrets/<search>_api_key` | Only for the finder, which needs at least one; they go only to its lookup service. See [discovery](docs/discovery.md) |

- **No limits.** `run.no_limits` is on, so pages, files, revisits and turns per
  department are unlimited, and so is `agent_timeout_seconds`, whatever the settings below say. Add `--limits` to a `collect` command to
  apply them, or set it to `false`. Download sizes, storage and request pacing always apply.
  `run.token_ceiling` ends the work on one department after 3 million tokens. What was archived stays.
  `llm.broker_token_ceiling`, for all departments together, is off (`null`), so many departments can
  still use up your plan. The scout and the finder keep their budgets for each
  department or agency, but `finder.search_ceiling`, for all searches together, is off too.
- **Time.** `run.exploring_minutes` (120) always applies, so that one endless website does not hold up a run. Then the
  department downloads its queue, which has no time limit and needs no model, and stops as `time_limit`. The next run
  continues with what was left. A department with thousands of files can take most of a day.
- **Plan limits.** When a Claude subscription reaches its limit, the collector downloads what is queued, waits for the
  reset and goes on, for up to `run.max_pause_minutes` (360) in a row. The wait does not count as exploring.
  A weekly limit lasts longer, so it ends the run. The time limit of the server still applies while the run waits. The
  scout and the finder do not wait.
- **Second looks.** `run.second_looks` sets how often later runs open pages without records again, and when a link that
  was decided against comes back. The log says `second_look_was_right` for each file found that way.
- **What is saved here.** Of the kinds in `run.address_only`, such as minutes, news and newsletters, only the address
  is noted, and `sudo archival wayback police` [submits it](docs/wayback.md). Their text cannot be searched here.
  Meeting files that say their kind and day are noted without asking the model. To save a kind here again, take it
  off the list: the next run offers those files again.
- **Agendas**, if they are saved here, are taken only when no minutes of that day and body were seen. A new one waits 90
  days for its minutes (`run.agendas_without_minutes_after_days`), so a town that removes them sooner loses them.
- **Limits.** `limits` holds the per-department defaults, and a department can override them up to
  `hard_limits`. Raise a hard limit deliberately; if you raise `max_download_bytes`, keep the clamd
  limits in `docker/clamd.conf` above it.
- **Model.** Choose a provider, a backend and a model with `--llm-*` flags, `ARCHIVE_LLM_*` variables
  or the `llm` section. There is no default, because the choice decides who is billed. See below.
- **Hosts** in the departments file match exactly. `example.org` does not include `www.example.org`.
  Two rules in `collection.yaml` open more: `own_subdomains` and `meeting_services`, below.
- **Dataset exports** that a page offers only through scripts can be listed under `dataset_urls`.

Check your files offline with `police-archive validate-config`.

### Approving a new domain

Two rules in `collection.yaml` approve hosts without you, and both can be switched off there:

- `own_subdomains` opens every host below a department's own domains, such as `docs.example.gov` for
  `www.example.gov`. A domain that several departments share, such as `in.gov`, does not count.
- `meeting_services` names companies that publish minutes and agendas. A town's own host at one of them,
  such as `exampletown.portal.civicclerk.com`, opens once the town's own website links to it.

On any other host nothing is opened. If an official page links to a file there, and the file is of a
kind in `run.address_only`, its address is noted for the Wayback Machine without asking that host for
anything. Addresses that expire are not. For all else, the host is recorded for you. To review:

1. Run `list-pending-sources`, which shows the host, an example link and where it was found.
2. Confirm yourself that the agency uses that host. The link text and the recorded reason come from
   the website and the model, so treat them as claims.
3. Add it under `third_party_hosts` with the official `linked_from` page, then restart the gateway.

### Choosing a model backend

| | OpenAI | Anthropic |
| --- | --- | --- |
| `--llm-backend api` | API key, API billing | API key, API billing |
| `--llm-backend cli` | Codex CLI, ChatGPT plan | Claude Code CLI, Claude plan |

Nothing falls back from one to another. A plan login can still lead to extra charges if your account
allows paid credits. Setup, limits and troubleshooting are in
[docs/llm-backends.md](docs/llm-backends.md).

## Running

After completing [docs/deployment.md](docs/deployment.md), start the broker you chose, then collect:

```sh
eval "$(python3 ../images/pins.py env --shell)"   # Once per terminal: the pinned images
docker compose --profile anthropic-api up -d       # or openai-api, openai-cli, anthropic-cli
LLM="--llm-provider anthropic --llm-backend api --llm-model <model-id>"
docker compose run --rm collector preflight $LLM   # In zsh, write ${=LLM}
docker compose run --rm collector collect --live --mode backfill --workers 4 $LLM
docker compose run --rm collector collect --live --mode incremental --workers 4 $LLM
docker compose run --rm collector collect --live --continue $LLM   # what the latest run did not finish
docker compose run --rm collector status --run-id <run-id>
docker compose run --rm collector list-pending-sources
```

Add `--department <id>` to limit a run, or `--category <name>`, which can be repeated. `collect` exits 1 if a department failed, 2 for a usage or
configuration error, 3 if a safety check refused to start, and 4 if model access stopped the run, for
example because a plan limit lasts too long or a quota ran out. Archived files are kept, and `--continue` goes on.

Backfill skips files that are already archived. Only incremental mode detects that an agency replaced
a file at the same URL. Each changed version is kept in full, so a large dataset that is regenerated
daily will grow the archive by its full size every run. HTML pages with changing boilerplate behave
the same way. Watch `max_total_bytes`, and collect such sources less often. Meeting packets take the most space, so
they are left out for now. A department that reaches `max_department_bytes` stops with the reason
`department_storage_limit`, and the next run continues with a new allowance. At `max_total_bytes`, every department
stops with `archive_storage_limit`. What was archived stays. Files over `max_download_bytes` (50 MB) wait until the end
of a department, and are then taken up to `max_large_file_bytes` (250 MB) if storage is left.

## Inspecting results safely

- Start with `runs/<run-id>/summary.md`, then `coverage.json` and `manifest.jsonl`.
- Prefer files in `extracted/`. A clean malware scan does not make an original safe: open originals
  in an isolated viewer, not directly on your computer.
- Original CSV files are unaltered and can contain spreadsheet formulas. View them as text.
- Everything can contain personal information that the agency published. Restrict access accordingly.
- Never open files from the quarantine volume. The `.json` beside each one says why it was refused.

## Tests

```sh
pip install -r requirements/dev.in
python -m pytest                                  # or: python -m unittest discover -s tests -t .
```

Tests use fabricated fixtures and block DNS and IP sockets for the whole process. They cover the
software's decisions; they say nothing about real malware or about a host's isolation.

## Documentation

- [Agency registry](registry/README.md)
- [Finding websites and mapping records](docs/discovery.md)
- [Architecture and decisions](docs/architecture.md)
- [Security model and remaining risks](docs/security.md)
- [Deployment and verification](docs/deployment.md)
- [LLM backends](docs/llm-backends.md) and the shared [LLM configuration contract](docs/llm-contract.md)
- [Persistence handoff format](docs/handoff-format.md)
