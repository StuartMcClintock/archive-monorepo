# Architecture

## One run

```
registry record ─► prepare ─► agent (LangGraph) ─► status and manifest ─► report
                   │           think ⇄ act
                   │                  └─ tools: search, survey, read, render, archive, review, finish
                   └─ load the registry's websites, and fetch earlier documents again
```

1. **Look up** the school, its district and any supervising agency in the registry.
2. **Prepare**, without a model. The websites in the registry become the first official sites. If an address now redirects to another
   domain, the new one is accepted only when the page shows the school's or district's name and place. Documents archived in earlier runs
   are fetched again, so changes are caught even if the agent does not come across them.
3. **Explore.** One model chooses tools until it calls `finish` or reaches a limit.
4. **Conclude**, without a model. Rules decide the status, and a manifest is written.

### Archiving one document

scope check → download to quarantine → identify by contents → check for decompression bombs → virus scan → copy the original into the archive →
extract text → save Markdown, JSON and metadata.

The original is stored before extraction starts, so a failed conversion never loses it. `reprocess` repeats extraction later.

## Statuses

| Status | Meaning |
|---|---|
| `success` | Relevant materials were archived, nothing failed, and the agent reported no gaps |
| `partial` | Materials were archived, but a document failed, a gap is known, or the agent did not finish |
| `no_relevant_materials` | At least five official pages were read, and nothing relevant was found |
| `inaccessible` | No official site could be found or read, or materials were found but none could be saved |
| `budget_exhausted` | A limit was reached. Anything already archived is kept |
| `failed` | An error stopped the run |

`success` means that the agent believes it is done, not that everything was found. Only evaluation measures that.

## Modules

| Module | Responsibility |
|---|---|
| `runner.py` | Worker pool, one school's run, reprocessing |
| `agent.py` | Instructions and the LangGraph loop |
| `tools.py` | The agent's eleven tools |
| `llm/` | Interchangeable model backends; the only code that knows about Anthropic and OpenAI |
| `scope.py` | Which sites are official, what may be viewed or archived |
| `netguard.py`, `fetch.py` | URL rules, downloads, redirects, retries, robots.txt |
| `pages.py`, `filecheck.py` | Reading HTML, ranking links, identifying files |
| `services.py` | Clients for the browser, converter, scanner and search |
| `archive.py`, `state.py` | Files on disk, SQLite |
| `manifest.py`, `reports.py`, `evaluate.py` | Results |
| `services/` | The browser and converter containers, and the one that runs Codex or Claude Code |

## Design choices

- **The model judges; code decides.** The model picks leads and describes documents. It cannot choose file paths, set a status, widen what
  counts as official, or exceed a budget.
- **Dates carry their evidence.** Each school year is stored with where it was seen: `source_url`, `filename`, `link_text`, `document_text`, or
  `model_judgment` when nothing confirms it.
- **Each school stands alone.** District documents are saved under every school they apply to, with the reason. Nothing is shared between schools.
- **Folders keep their first name.** A renamed or reclassified school stays where it is, and the registry ID in the folder name identifies it.
- **Web pages are compared by visible text**, because tokens in their code change on every visit. Other files are compared by checksum.
- **Rejecting deletes nothing.** A document that proves irrelevant is marked `rejected` and left out of the counts.
- **Two independent network checks.** The code checks each URL, and the proxy checks the address it resolves to.
- **The model backend is replaceable.** The agent sees one interface. The API backends use each provider's own tool calls. The CLI backends ask for
  a JSON decision that names the tools to use. Either way the archiver checks the arguments and runs the tools itself.
- **Converters run in a separate container with no network**, because parsing hostile files is the riskiest step.

## Decisions for you

1. **API or subscription.** You decided on `claude-sonnet-5-6` and `gpt-6.1-terra`. Their prices in `config/default.toml` come from the providers'
   documentation of December 2026, so update them when they change. Which backend to use is open. See "Which backend" in `llm-backends.md`.
2. **Web search.** Decided: the Brave Search API. Without a key, schools with no website in the registry cannot be found. That is about 30% of
   operating public schools and every private school.
3. **robots.txt.** The archiver obeys it. Google Drive and Docs may disallow automated downloads of files that schools publish there, and those would
   be recorded as `robots` failures. You can list hosts in `network.robots_exempt_hosts`. That is a judgment about terms of service and
   courtesy, so nothing is exempt by default. Check how often it matters in your first evaluation.
4. **Identifying yourself.** The user agent names the project but gives no contact. Adding a web page or a dedicated email address would
   let site owners reach you, and would be visible to every site visited.
5. **Hosting platforms.** `network.hosting_platforms` lists where schools' files may be hosted. Look for `out_of_scope` in early runs and add what is missing.
6. **Copyright.** Curriculum documents may be protected. Private preservation and later publication raise different questions, so get advice before any release.

## Limits of this version

- Private school records have no website or phone, so confirmation relies on the name plus the city or ZIP code. Similar names in one city can be confused.
- Content behind sign-ins, inside ZIP files, in video, or in viewers that offer no download is not collected. Interactive catalogs are saved one page at a time.
- Extraction does not measure its own accuracy. Tables, columns and scans are where errors are most likely.
- Signs of student records are found by simple patterns and flagged for a person. Nothing is removed automatically.
- Old versions that a site no longer links to are not looked for elsewhere.
- Very long conversations drop older tool results, and with them the model's record of its earlier reasoning. Links stay searchable with `find_links`.
- Deferred, as agreed: model routing, several agents, distributed execution, sharing between schools, district archives, scheduling, web archives, public search.
