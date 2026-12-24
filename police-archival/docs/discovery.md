# Finding websites and mapping records

Two agents work before the collector. Neither can approve anything, and neither talks to another agent: each leaves
files that you add to the [registry](../registry/README.md), where you decide.

```
registry: agencies without a website --> finder --> proposed websites --> check and approval in the registry
registry: departments.yaml entry     --> scout  --> map of records    --> your review in the registry
registry: updated entry              --> collector
```

> **Status:** tested only against synthetic websites, searches and model answers. No live search, website or model has
> been used yet.

| | Finder | Scout |
| --- | --- | --- |
| Question | What is this agency's official website? | Where does this department publish which records? |
| May open | Results of its own web searches, without scripts | The department's approved hosts, through the gateway |
| Never | Downloads files, names an address, sees the archive or the approved list | Downloads files, leaves the approved hosts |
| Leaves | `data/finder/results/<run>.json` | `maps/<department-id>.json` in the archive |
| Budget | `finder` in `config/collection.yaml`, per agency | `scout` in `config/collection.yaml`, per department |

`run.no_limits` lifts neither budget. Both skip what an earlier run settled, so you can repeat a command after an
interruption. `--again` includes everything.

## 1. Find missing websites

The finder needs a key for a web search. Each search counts against your plan there.

| Search | Key | Free each month | After that, on 2026-12-24 |
| --- | --- | --- | --- |
| [Brave](https://brave.com/search/api/) | `secrets/brave_api_key` | $5 of credit, about 1,000 searches. Needs a card, so set a usage limit there | $5 per 1,000 |
| [Tavily](https://docs.tavily.com/documentation/api-credits) | `secrets/tavily_api_key` | 1,000 searches, no card | Stops, or $8 per 1,000 if you turn on pay-as-you-go |

Set one or both, and leave the other file empty. `--search brave` or `--search tavily` chooses for one run, and
`finder.search` in `config/collection.yaml` for all. Without a choice, the finder uses the one that has a key, and Brave
if both have one. It never changes to the other one by itself: when a plan is used up, the run stops, and repeating
the command with the other one goes on with the agencies that are left. To compare the two, repeat a small batch with
`--again`; each result file names its search. `finder.search_ceiling` limits the searches until the lookup service restarts, and the model costs extra.

```sh
mkdir -p data/finder/results                                          # On Linux, results/ owned by uid 10010
python3 -m registry check --state TX                                  # first, so that dead addresses count as missing
python3 -m registry missing --state TX --limit 50 > data/finder/agencies.json
docker compose --profile anthropic-api up -d                          # the model broker, as for the collector
docker compose run --rm finder find-websites --live $LLM              # In zsh, write ${=LLM}
python3 -m registry add-proposals data/finder/results/<run>.json
```

`add-proposals` opens each proposed website again from your computer, and does not rely on what the finder claims:

- It **drops** a website that does not answer or leads to an unrelated one.
- It **approves** one only if the site answers, names the place and the state, and is a `.gov` domain that CISA's list
  shows as registered to that city, county or agency, with no other agency of that name in the state.
- Everything else stays **proposed** until you decide. A proposed website appears in no `draft`.

## 2. Decide

```sh
python3 -m registry review --state TX
python3 -m registry approve TX1391000                  # all proposals of this agency, except outside hosts
python3 -m registry approve TX1391000 <url>            # one of them. An outside host always has to be named
python3 -m registry reject TX1391000 <url>             # also for a wrong website from an official list
```

Open the addresses yourself. The notes come from websites and the model, so treat them as claims. Decisions are kept in
`registry/findings.csv`; commit it. The finder is not offered a rejected website again.

## 3. Map a department

Put reviewed `draft` entries into `config/departments.yaml` and restart the gateway, as for a collection. Then:

```sh
docker compose run --rm collector scout --live --department <id> $LLM
python3 -m registry add-maps data/archive/maps/<id>.json
python3 -m registry maps                               # departments that keep only recent records come first
python3 -m registry maps --kind use_of_force
python3 -m registry review
```

Scout one batch ahead of the collector. Approved call log pages and the police page become the first starting pages of the
next `draft`, ahead of the homepage.

A map lists calls for service, crime statistics, annual reports, use of force, stop data, policy manuals, complaints,
surveillance technology, military equipment and other regular records. **The collector still collects only call records.**
The rest tells you what a later collector could be built for. Records about named people, such as arrest logs and jail
rosters, are refused by the code.

- `oldest` and `newest` are read from link labels by ordinary code. They describe the labels, not the files.
- `nothing_found` and `no_access` mean "look again later", not "publishes nothing". `partial` was interrupted.
- `keeps_only_recent` is the model's reading, or a phrase such as "last 30 days" on a page with call logs.

Before you scout many departments, scout some whose records you already know, and compare. For example, take
departments that the OpenPoliceData project lists with calls for service.

## On the instance

```sh
sudo archival set-secret police brave_api_key          # or tavily_api_key, or both
sudo archival edit police agencies                     # paste the output of "missing"
sudo archival find police -- --live                    # add --search tavily or --search brave to choose
sudo archival scout police -- --live --department <id>
sudo archival findings police                          # lists results and maps; add a name to print one
```

`find` and `scout` have the same conditions as `collect`: built, tested, verified and authorized, and one job at a time.
Copy the printed JSON into a file on your computer for `add-proposals` or `add-maps`. An instance that was set up
before this feature needs `./infra bootstrap` once, for the new folder and the empty key files.
`archival verify` looks only at running containers, so it does not test the finder's.
