# Architecture

## Components

| Package | Runs in | Responsibility |
| --- | --- | --- |
| `browser` | browser | Headless Chromium, which makes every request to a source website |
| `gateway`, `network` | gateway | URL, host, address, redirect, robots, pacing and size policy. The browser's only way out |
| `llm` | LLM brokers (client and run-wide limits in collector) | Four backends, credentials, fixed destinations |
| `network.egress_proxy` | CLI egress proxies, gateway | The only way out for a model CLI or the browser |
| `agent` | collector | Tools, prompt, observation, workflow |
| `scout` | collector | Maps which records a website has. Reads the start of a few files, and keeps none |
| `finder` | finder | Searches for missing websites and proposes them |
| `lookup` | lookup | Web search and page opening for the finder |
| `wayback` | wayback | Asks the Wayback Machine to keep public files. See [wayback](wayback.md) |
| `fetch` | collector | Gateway client, HTML parsing, retries |
| `documents` | collector | Signature checks, clamd client, date evidence |
| `processing` | processor (client in collector) | Isolated conversion through a file spool |
| `storage` | collector | Quarantine, archive, index, handoff |
| `orchestration` | collector | Acquisition pipeline, jobs, worker pool |
| `security` | all services | Checks that must pass before starting |

## Path of one file

1. The browser streams it from an approved host, through the gateway; the collector writes it to `quarantine/incoming`
   while hashing. An interrupted transfer is deleted and retried from the start. There is no range
   resume, because the file may have changed between attempts.
2. If the department already holds the same SHA-256, only the check is recorded.
3. Leading bytes, every claimed filename and the declared type must agree on a supported format.
4. clamd must return a clean verdict with fresh definitions.
5. The offline processor parses it. Encryption, macros, embedded objects, suspicious compression, a
   crash or no answer leave it in quarantine. An ordinary parse failure, or a PDF without readable
   text, keeps the original and records that status. Scanned pages are read last, for up to two minutes. If that
   crashes the parser, the file is parsed once more without it.
6. The original (re-hashed from quarantine) and the derivatives are copied into place atomically, and
   the manifest, sources and index are updated in that order.

A crash can leave at most an unreferenced file, which the next run overwrites with the same bytes.
The next run also clears `quarantine/incoming` and repairs the index and sources from the manifests.

## Decisions

- **A real browser, controlled by the gateway.** Many city websites refuse simple HTTP clients or build
  their pages with scripts. The gateway checks an address, asks Chromium to open it, and is the proxy
  through which Chromium connects. Chromium never follows a redirect by itself: the new address goes
  back to the gateway. A robots.txt may also be on a host below `robots_domains`, because some website
  companies redirect there; a page or file may not. Only a page's first request is paced and checked against robots.txt; the scripts,
  styles and data that it loads from approved hosts are not. Images, video, fonts and forms are blocked.
- **The browser does not pretend to be a person.** It keeps Chromium's own user agent, including
  `HeadlessChrome`, and adds `run.user_agent`. Any answer other than 200 is final, and its scripts do not
  run, so a challenge page is not solved. A website that refuses this collector has to be asked.
- **Pages are read after their scripts ran, files as sent.** `fetch_page` returns the page as displayed.
  `download_document` keeps the exact bytes, also for a page that is itself a log.

- **Stateless model turns.** Each turn is a fresh request containing one bounded observation. Cost
  per turn does not grow, and injected page text does not persist in a transcript. The model relies
  on the observation for memory.
- **The application remembers what the model was shown.** A page can have a thousand links, and an observation holds
  60. As in the scout, they stay in view until the model has dealt with them or asks for more, and the best unused links
  of all other pages are always listed beside them. Pages below the police page count as promising whatever they are
  called: in a live run, the collector missed daily call lists because they were below "Resources". With `skip_links`
  the model notes what it does not want. When it wants to finish, or gets stuck, it is first shown the likely records
  that it passed over, each once. Only links shown for the first time count as progress, so an agent still stops as
  `stalled` when three turns in a row brought nothing new.
- **A memory between runs** (`storage/memory.py`). `memory.json` holds pages and decisions, never page text. Pages with
  records are opened in every run, without the model, but a backfill does not open them again within three days. A page without any is opened again after 30 days, and the wait
  doubles while nothing on it is new. A link skipped as a duplicate or as another town's never comes back, one of
  an excluded kind only if more is collected than then, and any other once. What is new comes first: known files may
  use a fifth of the time for exploring, known files and pages together a third, and second looks a fifth. The memory
  is saved after each turn. After a run that was cut short, links that the model may not have come to stay open.
- **A queue between the model and the downloads** (`storage/queue.py`). In the trial runs, 95% of the time went into
  downloads and only 4% into the model, so running both at once would gain little. But a long series kept the model from
  seeing the rest of the website. Now most files are only queued, and are downloaded once the model is done, or its
  time is up. Downloads have no time limit: in a run of 44 departments, a limit of two hours for both left 13,000 files
  waiting, and the largest department would have needed ten runs. A link that does not show its type is still tried at once,
  until its page has offered one file, because it can lead to a folder.
- **A slow website does not hold up the others** (`orchestration/slots.py`). One town allowed one request every 15
  seconds, so its 1,714 files took seven hours, while seven of eight workers had nothing to do. After five minutes of
  downloads, a department now steps aside and goes on without a slot, and the next one begins. If the files lead to new
  pages, it is the first to get a free slot. At most as many as there are workers can be aside. With `--limits`, none is.
- **Whole series in one call.** `download_series` takes ranges such as `L12-L40`, because the minutes of a town can be
  hundreds of files. Every link still passes the same checks as a single download. The ids are one string, because
  the CLI backends accept only plain values. A page that is itself a record, such as one news release, is kept without a
  second turn, unless it has a login or links to files not seen before.
- **Link ids instead of URLs.** This removes both invented URLs and data leakage through crafted
  query strings. The cost is that only links on a page, or listed by the operator, are reachable.
- **Three agents, three prompts, one broker.** A request names the agent, and the broker maps that name to a
  prompt and tools of its own. The finder and the scout are separate because the finder has to read websites
  that nobody approved. It shares no network with the collector, and results pass through files that a person
  adds to the registry. See [discovery.md](discovery.md).
- **One broker per provider and backend.** Each holds one credential and is fixed to its backend, so
  falling back to another way of paying is impossible, not just disabled. The collector picks the
  broker from the resolved configuration and sends an observation, model ID, effort and timeout. The
  broker owns the prompt, tools, executable and destination.
- **The model ID comes from the collector.** This is what lets `--llm-model` work without restarting a
  broker. `llm.allowed_models` and `llm.broker_token_ceiling`, if set, limit what a compromised collector could
  spend.
- **Two ways to express a decision, one validator.** API backends use native tool calls. CLI backends
  return JSON in a schema generated from the same tool definitions. `parse_call` validates both, and
  only the application executes anything.
- **Direct provider HTTP instead of vendor SDKs.** The API brokers use the same pinned connector as the
  gateway, which keeps their destinations fixed in code. The SDKs would bring their own HTTP stack, and
  could not be locked or tested offline. Requests follow the Anthropic Messages and OpenAI Responses
  APIs but have not been run against either.
- **Retries, concurrency and totals live in one place** (`llm/session.py`), shared by all departments. A
  failure that no other request could avoid stops model access for the whole run.
- **The collector asks clamd directly.** A compromised parser cannot forge a clean verdict.
- **Periods come from several clues, weighed by fixed rules** (`documents/period.py`): the link's own
  words, the names of the pages opened to reach it, a period stated near the top of the document, and
  the dates of its entries. The model suggests a period and says why, but a suggestion alone is only
  ever a guess. The document's text is read by the collector and never sent to the model. Only the scout sends
  the start of a few files, to describe them.

  Only logs are dated by their entries. Minutes, a release or a newsletter mention many other dates, so for
  these the link's own words are compared with the first lines of the document. A news page begins with its menus,
  so its date is looked for below its title, and there the day on which it was posted counts.

  | `coverage_certainty` | Meaning |
  | --- | --- |
  | `confirmed` | A full period is stated, and the dates of the entries, or the first lines, agree |
  | `likely` | Combined from several clues, or only stated, or only observed in the entries |
  | `uncertain` | Weak or contradictory clues. Stored as `coverage_guess`, never counted as covered |
  | `unknown` | No usable date |

  `coverage_clues` lists what was read, and `found_through` the path. "Confirmed" means that a website
  and its document agree, not that the records are complete. Ambiguous numeric dates are read in US
  order. Fiscal years stay unknown. `police-archive periods [--dry-run]` works out the periods of
  archived files again, offline; the files keep their names and folders, because handoffs refer to them.
- **Immutable handoff files.** Files that later runs rewrite, such as `sources.json`, are excluded
  so that checksums stay valid.

## Outcomes

| Status | Meaning |
| --- | --- |
| `collected`, `unchanged` | Preserved now, or already preserved |
| `quarantined` | Downloaded but refused by a safety step |
| `failed` | Tried and did not succeed; a later run may |
| `unsupported` | Needs a format or feature this tool lacks |
| `access_denied` | HTTP 401/403/407/451 or robots.txt |
| `unavailable` | HTTP 404/410 |
| `pending_domain_approval` | On, or redirected to, a host that neither a person nor a rule has approved |

A department is `completed`, `completed_with_gaps` (finalized safely, something is missing) or
`failed` (timeout, model failure, internal error, or no starting page could be opened).

## Limits of the MVP

- Records behind a search form or a button have no link. They need `dataset_urls`.
- Servers that ignore `Accept-Encoding: identity` and compress anyway are reported as unsupported.
- `http://` links and redirects are requested as `https://`. Sites without HTTPS cannot be collected.
- No legacy Office formats, archives, images, pagination by form submission, or range resume.
- Relevance and gap detection use English keywords plus the model's judgement, and can miss things.
- One run at a time per archive. Total size is measured at the start of a run, then counted.
