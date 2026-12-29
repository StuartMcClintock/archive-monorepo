# Finding websites and mapping records

Two agents work before the collector. Neither can approve anything, and neither talks to another agent: each leaves
files that you add to the [registry](../registry/README.md), where you decide.

```
registry: missing agencies --> finder --> offline import --> EC2 checks --> offline review
registry: departments.yaml entry     --> scout  --> map of records    --> your review in the registry
registry: updated entry              --> collector
```

> **Status:** tested only against synthetic websites, searches and model answers. No live search, website or model has
> been used yet.

| | Finder | Scout |
| --- | --- | --- |
| Question | What is this agency's official website? | Where does this department publish which records? |
| May open | Results of its own web searches, without scripts | The department's approved hosts, through the gateway |
| Never | Downloads files, names an address, sees the archive or the approved list | Keeps files, leaves the approved hosts |
| Leaves | `data/finder/results/<run>.json` | `maps/<department-id>.json` in the archive |
| Budget | `finder` in `config/collection.yaml`, per agency | `scout` in `config/collection.yaml`, per department |

`run.no_limits` lifts neither budget. Both skip what an earlier run settled, so you can repeat a command after an
interruption. `--again` includes everything.

## 1. Find missing websites

The finder needs a key for a web search. Each search counts against your plan there.

| Search | Key in `secrets/` | Free, on 2026-12-24 | When that is used up |
| --- | --- | --- | --- |
| [Tavily](https://docs.tavily.com/documentation/api-credits) | `tavily_api_key` | 1,000 searches a month | Stops, unless you turn on pay-as-you-go |
| [Exa](https://exa.ai/pricing) | `exa_api_key` | $10 a month, about 2,500 | Stops, unless you turn on auto recharge |
| [You.com](https://you.com/pricing) | `youcom_api_key` | Once: $10, and $90 more for a verified account, about 20,000. Ends after 60 days | Stops, unless you turn on auto top-up |
| [Serper](https://serper.dev/) (Google's results) | `serper_api_key` | 2,500, probably once | Stops |
| [Brave](https://brave.com/search/api/) | `brave_api_key` | $5 a month, about 1,000. Needs a card | **Can charge your card**, so set a usage limit there |

Set at least one, and leave the other files empty. Then choose with `--search` for one run, or with `finder.search` in
`config/collection.yaml` for all:

- **`free`** uses those in `finder.free_searches` that have a key, one after the other. It goes on to the next one when an
  allowance is used up, a key is refused, or three searches in a row fail. The output says when and why. The next run
  starts with the first one again, so a monthly allowance is used as soon as it is back.
- **A name**, such as `exa`, uses only that one. When its plan is used up, the run stops, and repeating the command with
  another one goes on with the agencies that are left.
- **`auto`**, the default, uses one that has a key, in the order Brave, Tavily, Exa, You.com, Serper.

Have one account for each search. The program cannot see your plan, so check there that nothing can charge you.
Each result names the search that found it, and each result file has the number of searches and model tokens. To compare
searches, repeat a small batch with `--again`. `finder.search_ceiling` can limit the searches of all together until
the lookup service restarts. It is off (`null`), so only the provider's own limit ends a long run. The model costs extra.

```sh
mkdir -p data/finder/results                                          # On Linux, results/ owned by uid 10010
python3 -m registry missing --state TX --limit 50 > data/finder/agencies.json
docker compose --profile anthropic-api up -d                          # the model broker, as for the collector
docker compose run --rm finder find-websites --live $LLM              # In zsh, write ${=LLM}. --workers 4: four at a time
python3 -m registry add-proposals data/finder/results/<run>.json
```

`add-proposals` is offline. It saves the original batches in `data/registry/finder/` and rebuilds the SQLite
`finder_proposal` table from them. It adds eligible websites to `registry/findings.csv` as **proposed**.
A shared host such as `sites.google.com`, an invalid address or an unknown agency stays in the raw table.
A pending proposal never appears in a collection draft. Reimporting a run preserves decisions.
If a source file is missing, the import stops. Use `registry update` separately to fetch federal sources.

The optional `registry check` command contacts listed websites from your computer. It is separate from both
finder imports. The [EC2 workflow](#on-the-instance) below keeps all proposed website requests off your Mac.

## 2. Decide

```sh
python3 -m registry review --state TX                  # grouped by what the EC2 check saw
python3 -m registry review --result match              # or redirect, unclear, failed, unchecked
python3 -m registry approve TX1391000                  # all proposals of this agency, except outside hosts
python3 -m registry approve TX1391000 <url>            # one of them. An outside host always has to be named
python3 -m registry reject TX1391000 <url>             # also for a wrong website from an official list
python3 -m registry approve --all                      # everything that is proposed, without review
python3 -m registry approve --all --result match       # only the good matches. --state TX also works
```

`approve --all` does not ask again, and takes failed and unchecked websites too. It leaves rejected ones and outside
hosts alone. Each note then starts with "Approved in bulk", and the registry shows a website that did not pass the check
as `unconfirmed` or `unchecked`. Commit `registry/findings.csv` first, so that Git can undo it. Nothing is collected
until you add an entry to `departments.yaml`.

Review evidence in an isolated environment. Treat titles and model notes as untrusted. Commit decisions in
`registry/findings.csv`. The finder is not offered a rejected website again.

## 3. Map a department

Put reviewed `draft` entries into `config/departments.yaml` and restart the gateway, as for a collection. Then:

```sh
docker compose run --rm collector scout --live --department <id> $LLM
python3 -m registry add-maps data/archive/maps/<id>.json
python3 -m registry maps                               # departments that keep only recent records come first
python3 -m registry maps --csv > data/series.csv       # one row for each series of records
python3 -m registry review
```

Scout one batch ahead of the collector. Approved call log pages and the police page become the first starting pages of the
next `draft`, ahead of the homepage.

The scout looks for records that will matter to historians and that the Wayback Machine probably does not have: first
those that show the life of the community, as call logs do, then those about the department itself. Only call logs are a
fixed kind. **There are no other categories, on purpose:** the scout names and describes each series in its own
words, so that it can also find what nobody expected. `maps --csv` lists them all. The seven categories of the collector
(see the [README](../README.md#scope)) were derived from such a list, of 400 departments. Records about named people, such as arrest logs and jail rosters, are
refused by the code.

To describe a series, the scout reads the start of one typical file: the first 3 pages of a PDF, or 200 rows of each sheet. The
file takes the same way as in a collection, through the gateway, the malware scan and the offline processor, and is
then deleted. Scanned PDFs go through text recognition (OCR), in English. `scout.max_files` sets how many files per
department, and `0` turns this off.

Maps from before December 29, 2026 can miss series on long pages: an agent that did not find its way through the links
ended as `stalled`, which `stop_reason` in the JSON says. `scout --again --department <id>` repeats one.

What to look at in `maps --csv`, and in the JSON files, which hold more:

| Column | Meaning |
| --- | --- |
| `described_from` | What the description rests on: `file`, `scanned_file` (expect misread words), `page`, or only the `link` |
| `example_url`, `oldest_url`, `newest_url` | A typical file, and both ends of the series. The model names them. Otherwise the dates in the link labels decide, and the JSON says `"chosen_by": "dates"` |
| `example_file` | Whether that file was read, or why not |
| `other_urls`, `notes`, `other_descriptions` | Whatever did not fit elsewhere. A better description never deletes the earlier one |

A finding without examples or details is kept, and so is every file that the scout opened (`files_opened` in the JSON).
Old Word and Excel files and images cannot be read. They are listed as `unsupported_type`.

- `archive_gap` is the model's estimate from how the website offers the records. Nobody looked in the Internet Archive, so
  check a sample there before you decide on a type.

- `oldest` and `newest` are read from link labels by ordinary code. They describe the labels, not the files.
- `nothing_found` and `no_access` mean "look again later", not "publishes nothing". `partial` was interrupted.
- `keeps_only_recent` is the model's reading, or a phrase such as "last 30 days" on a page with call logs.

Before you scout many departments, scout some whose records you already know, and compare. For example, take
departments that the OpenPoliceData project lists with calls for service.

## On the instance

```sh
sudo archival set-secret police tavily_api_key         # and any of the others
sudo archival edit police agencies                     # paste the output of "missing"
sudo archival find police -- --live --search free --workers 4
sudo archival scout police -- --live --workers 4
sudo archival findings police                          # lists results and maps; add a name to print one
```

`find` and `scout` have the same conditions as `collect`: built, tested, verified and authorized, and one job at a time.
After the finder finishes, leave the instance running. From the repository root on your Mac, download the result
files with `./infra pull-findings police`. This verifies each file and leaves the registry unchanged. Keep the JSON
files for the full record, including agencies where the finder found nothing.

**1. Import the proposals offline.** From the repository root on your Mac, run this once for all batches.

```sh
(cd police-archival && python3 -m registry add-proposals data/finder/results/*.json)
```

**2. Verify on EC2.** The first deployment of this version needs the new host tools, Compose configuration and
gateway image. Use `./infra update police` from your Mac after committing, then follow the normal attestation and
`sudo archival authorize police` procedure on EC2. Confirm there is no running police job. From the EC2 terminal run

```sh
sudo archival check-findings police -- --live --workers 4
sudo archival jobs
sudo archival logs police
```

The verifier reads the same run files that were downloaded. It contacts only public HTTPS addresses, checks
robots.txt and redirects, and uses no search or model credentials. It saves one report per finished batch
in `/srv/archival/police/verifications/`. An interrupted batch restarts on the next run. Completed batches are
skipped. Each report has the SHA-256 of its input, the run ID, the ordered agencies and URLs, and short
observations. No page bodies are transferred. Failed checks leave their proposals available for review, with a
reason such as `dns_failure`, `timeout`, `transport_error` (often a bad certificate), `robots_disallowed` or `http_404`.

**3. Bring the reports back.** From the repository root on your Mac, after the verification job finishes, run

```sh
./infra pull-findings police --checks
cd police-archival
python3 -m registry add-verifications data/verifications/*.json
python3 -m registry review
```

The last two commands run offline. A mismatched batch, URL, agency or checksum stops the import. Reports
update pending finder entries only. For optional automatic approvals, add `--approve-official` to
`add-verifications` **only with reports you trust from your instance**. The checksum binds a report to its
input and does not authenticate the author. Approval also requires a direct response at the original
homepage, matching place and state evidence and a unique match to the cached CISA .gov registration.
`--approve-official` never approves redirects, failures and uncertain matches.

If a website leads to another host that names the right state, that address is added as a proposal of its own. A shared
host or a placeholder page is not added.

### Scout many departments

`registry sample` prints a complete `departments.yaml` with agencies of all sizes and states, in mixed order, so that the
first ones are a fair pilot. Large ones are over-represented on purpose. It uses only websites that a check confirmed,
and leaves out departments that already have a map.

```sh
# M, in police-archival
python3 -m registry sample --count 400 > data/sample.yaml    # --include <ORI> puts one first
# E. Replace the whole file, then let the gateway read it
sudo archival edit police departments
sudo archival compose police -- restart gateway
sudo archival scout police -- --live --limit 20 --workers 8  # the pilot
sudo archival scout police -- --live --workers 8             # the rest. Departments with a map are skipped
# M, in the repository root
./infra pull-findings police --maps
(cd police-archival && python3 -m registry add-maps data/maps/*.json)
(cd police-archival && python3 -m registry maps --csv > data/series.csv)
```

**Never run `collect` without `--department` while the sample is in `departments.yaml`.** It would collect from all of them.
`archival verify` checks running services. It does not probe the short-lived finder or verifier containers.
