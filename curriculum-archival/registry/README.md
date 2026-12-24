# Institution registry

A local database of U.S. K–12 schools and education agencies, built from public NCES data. It tells the curriculum archive which institutions exist, how they relate, and where to start looking. It does not store curriculum documents.

It is one SQLite file, `data/registry.sqlite`. The code needs Python 3.9 or later and nothing else.

## What is in it

| Kind | Records | School year | Source |
|---|---:|---|---|
| Public schools, including charters | 102,124 | 2025-26 | Common Core of Data (CCD) |
| Local agencies: districts, charter agencies, service agencies | 19,724 | 2025-26 | CCD |
| State agencies, including the Bureau of Indian Education and the Department of Defense | 60 | 2025-26 | CCD |
| Private schools | 22,510 | 2023-24 | EDGE locations of schools in the Private School Universe Survey (PSS) |

Records include closed, inactive and planned institutions. Filter on `is_operating = 1` for active ones.

**Read the limitations in `data/reports/validation.md` before relying on coverage.** The most important one: private schools are incomplete, so a private school missing here may still exist.

## Query it

From Python, in the project folder:

```python
from registry import Registry

with Registry() as r:
    r.search("lincoln high", state="NE")          # by name or city
    r.search(state="VT", kind="local_agency")     # every operating agency in Vermont
    r.search("academy", state="TX", offers="9")   # schools offering grade 9
    r.get("4808940")                              # by NCES, state or registry ID
    r.schools_of("4808940")                       # a district's schools
    r.history("4808940")                          # one description per release
    r.source("4808940")                           # the original NCES values
    r.sql("SELECT ...")                           # anything else; read-only
```

`search` returns at most 50 results unless you pass `limit`. It returns operating institutions unless you pass `operating=None`. Names are stored as reported, and some states abbreviate ("AUSTIN H S"), so search on distinctive words.

From the command line (add `--json` to `search` and `schools` for machine-readable output):

```
python3 -m registry search "austin" --state TX --offers 9
python3 -m registry show 4808940
python3 -m registry schools 4808940
python3 -m registry sql "SELECT state, count(*) AS n FROM institutions WHERE kind = 'private_school' GROUP BY state"
```

Any SQLite tool can also open the file. Start with the `institutions` view, described in [SCHEMA.md](SCHEMA.md).

### For the archiving agent

- Store `institution_id` with every archived document. It is permanent. The 12-digit NCES school ID is not: it changes when a school moves to another district.
- Start public-school discovery from the agency. Its website is reported more often, and many schools list the district's address as their own.
- A NULL `website` means none was reported, not that none exists. `null_reasons` says why any value is empty.
- For a supervisory union, `schools_of` includes the schools of its member districts.

## Update it

```
python3 -m registry check-updates   # ask NCES whether newer files exist
python3 -m registry update          # download and import releases that are not in the database yet
python3 -m registry validate        # recheck everything; writes data/reports/
python3 -m unittest tests.test_registry   # run the registry's tests; the others need the archiver's packages
```

`check-updates` prints the address of each new file. To add one, copy the matching entry in `registry/sources.json`, then change `url`, `school_year`, `version`, `release_status`, `as_of_date`, `publication`, `folder` and the document links. Keep the old entry. Update the `published` figures from the new release notes, or delete them.

Older years work the same way, in any order: loading an older release never replaces newer information. The 2024-25 CCD directories were imported in a trial and reproduced NCES's year-over-year status table exactly. Releases before 2024-25 have not been tried. If a file's layout differs, the import stops, says why, and leaves the database as it was.

A new kind of source, such as a state directory, needs an adapter function in `adapters.py`.

`python3 -m registry rebuild` recreates the database from `sources.json` and replaces the old one only if everything imports.

### What to back up

`data/raw/` (the original files and where each came from), `data/curated/` and `registry/`. The database can be rebuilt from these.

## Private school survey data

The PSS survey file would add grades, religious orientation, school type, phone and enrollment for the same 22,510 private schools. It is **not included**, because NCES offers it only to people who accept its [Data Usage Agreement](https://nces.ed.gov/ncesglobal/data_usage_agreement.asp). That agreement limits use to statistical purposes and prohibits linking the data with individually identifiable data. Whether a registry like this one qualifies is a question for NCES or a university data librarian.

If you decide you can use it:

1. Open the [PSS data page](https://nces.ed.gov/surveys/pss/pssdata.asp), accept the agreement, and download the 2023-24 text file, `pss2324_pu_csv.zip`.
2. Put it in `data/raw/pss/2023-24/`.
3. Run `python3 -m registry update`, then `validate`.

The importer was written from NCES's published record layout and tested only on made-up rows, so check its first results carefully.

## Mergers and successors

NCES reports closures, new schools and renames, but not which school replaced which. Record those in `data/curated/institution_links.csv` with a link to evidence, then run `update`. The link types are `merged_into`, `succeeded_by`, `split_into`, `same_as` and `shares_administration_with`.
