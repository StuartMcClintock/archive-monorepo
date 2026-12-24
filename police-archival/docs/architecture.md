# Architecture

## Components

| Package | Runs in | Responsibility |
| --- | --- | --- |
| `gateway`, `network` | gateway | URL, host, address, redirect, robots, pacing and size policy |
| `llm` | LLM brokers (client and run-wide limits in collector) | Four backends, credentials, fixed destinations |
| `network.egress_proxy` | CLI egress proxies | The only way out for a model CLI |
| `agent` | collector | Tools, prompt, observation, workflow |
| `fetch` | collector | Gateway client, static HTML parsing, retries |
| `documents` | collector | Signature checks, clamd client, date evidence |
| `processing` | processor (client in collector) | Isolated conversion through a file spool |
| `storage` | collector | Quarantine, archive, index, handoff |
| `orchestration` | collector | Acquisition pipeline, jobs, worker pool |
| `security` | all services | Checks that must pass before starting |

## Path of one file

1. The gateway streams it from an approved host; the collector writes it to `quarantine/incoming`
   while hashing. An interrupted transfer is deleted and retried from the start. There is no range
   resume, because the file may have changed between attempts.
2. If the department already holds the same SHA-256, only the check is recorded.
3. Leading bytes, every claimed filename and the declared type must agree on a supported format.
4. clamd must return a clean verdict with fresh definitions.
5. The offline processor parses it. Encryption, macros, embedded objects, suspicious compression, a
   crash or no answer leave it in quarantine. An ordinary parse failure, or a PDF without a text
   layer, keeps the original and records that status.
6. The original (re-hashed from quarantine) and the derivatives are copied into place atomically, and
   the manifest, sources and index are updated in that order.

A crash can leave at most an unreferenced file, which the next run overwrites with the same bytes.
The next run also clears `quarantine/incoming` and repairs the index and sources from the manifests.

## Decisions

- **Stateless model turns.** Each turn is a fresh request containing one bounded observation. Cost
  per turn does not grow, and injected page text does not persist in a transcript. The model relies
  on the observation for memory.
- **Link ids instead of URLs.** This removes both invented URLs and data leakage through crafted
  query strings. The cost is that only links found in static HTML, or listed by the operator, are
  reachable.
- **One broker per provider and backend.** Each holds one credential and is fixed to its backend, so
  falling back to another way of paying is impossible, not just disabled. The collector picks the
  broker from the resolved configuration and sends an observation, model ID, effort and timeout. The
  broker owns the prompt, tools, executable and destination.
- **The model ID comes from the collector.** This is what lets `--llm-model` work without restarting a
  broker. `llm.allowed_models` and `llm.broker_token_ceiling` limit what a compromised collector could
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
- **Dates need evidence.** A proposed period is kept only if a deterministic parser reads the same
  dates in the link text, filename, row or heading. That text is stored as `date_evidence`.
  Ambiguous numeric dates are read in US order. Fiscal years stay unknown.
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
| `pending_domain_approval` | On, or redirected to, a host nobody has approved |

A department is `completed`, `completed_with_gaps` (finalized safely, something is missing) or
`failed` (timeout, model failure, internal error, or no starting page could be opened).

## Limits of the MVP

- The approved-link model needs static HTML. Script-only portals need `dataset_urls`.
- Servers that ignore `Accept-Encoding: identity` and compress anyway are reported as unsupported.
- `http://` links are requested as `https://`. Sites without HTTPS cannot be collected.
- No OCR, legacy Office formats, archives, pagination by form submission, or range resume.
- Relevance and gap detection use English keywords plus the model's judgement, and can miss things.
- One run at a time per archive. Total size is measured at the start of a run, then counted.
