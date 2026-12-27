# Agency registry

A local database of US law enforcement agencies and their official websites. It answers two questions: which
agencies exist, and where to start looking for their call logs. It also keeps what the
[finder and the scout](../docs/discovery.md) propose, and what you decided.

The result is one SQLite file, `data/registry/registry.sqlite`. The code needs Python 3.9 or later, and `curl` for
`check`. It runs on your computer. No container includes it, and the collector and its model cannot read it.

## Sources

| Source | Provides |
| --- | --- |
| [FBI Crime Data Explorer](https://cde.ucr.cjis.gov/) | Every agency in the FBI's list for the 50 states and DC, with its permanent ID (ORI), type and county. No websites |
| [Census Bureau Government Units Listing, 2025](https://www.census.gov/data/datasets/2025/econ/gus/public-use-files.html) | Every county, city and township, with population and, for many, a website |
| [CISA .gov domain list](https://github.com/cisagov/dotgov-data) | Who registered each .gov domain, including several hundred police departments and sheriffs |

No federal source lists websites by police agency. The registry links each agency to the city or county that runs
it, by name, state and county, and uses that government's website.

## Use it

```sh
python3 -m registry update                      # download missing files and rebuild; --refresh downloads all again
python3 -m registry check --state TX            # open listed homepages, largest agencies first
python3 -m registry coverage
python3 -m registry search "reno" --state TX    # --no-website lists what is still to be found
python3 -m registry show TX1391000
python3 -m registry draft TX1391000             # an entry for departments.yaml
```

`check` makes a request to each listed website, with one alternate www spelling if it fails, for 200 websites unless you
pass `--limit`. It saves the results, so repeat it to continue with the next ones.

**Review unfamiliar websites in isolation before approval.** Many Census addresses are
old. In a random sample, some lapsed town domains led to pornography and gambling sites.

## Finder imports

`python3 -m registry add-proposals data/finder/results/*.json` saves guesses locally in one offline rebuild.
`python3 -m registry add-verifications data/verifications/*.json` applies EC2 reports offline.
Neither approves anything by default. `python3 -m registry approve --all` approves everything proposed, without review. The separate `check` command makes direct HTTPS requests from your Mac
for listed sites, validates the resolved addresses and pins a public destination at each redirect.
See [discovery](../docs/discovery.md#on-the-instance) for the isolated verification workflow.

## How far to trust a website

| `match` or certainty | Meaning |
| --- | --- |
| `curated` | Approved in `findings.csv`, with evidence |
| `matched` | One government has this name, in the right state and county |
| `likely` | The name fits, but the county differs or the name is only similar |
| `shared_host` | Other governments use the same host. Approving it would approve their pages too |
| `ambiguous`, `none` | Several governments fit, or none. No website is given |

| Check | Meaning |
| --- | --- |
| `confirmed` | The site answers, and its title or address names the place |
| `refused` | The site is there but refused the check. It may refuse the collector too |
| `unconfirmed` | The site answers, but its title does not name the place, or it is a placeholder page. Also an approved finder website that did not pass the EC2 check |
| `unchecked` | Not checked yet |
| `elsewhere` | Leads to an unrelated site. Never offered |
| `unreachable` | No answer over HTTPS. Never offered |

## Coverage

Built on 2026-12-24: 14,796 city and county agencies, of which 11,888 have a listed website. A check of 500 random
ones found 57% confirmed, 8% refused and 35% without a usable website.

The other 4,849 agencies have no website source: universities, state police, tribal agencies, school districts,
transit and similar. Regional departments that serve several towns are mostly unmatched too.

## Add a website

Add a line to `findings.csv` with the ORI, the address, `website`, `approved`, a page that proves it is official, and who
found it. Then run `update`. An approved website outranks all others. A rejected one is hidden, whoever lists it.

The other uses in that file are `police_page`, `records_page` and `outside_host`. Agents only add lines that say
`proposed`, which count for nothing until they are approved.
