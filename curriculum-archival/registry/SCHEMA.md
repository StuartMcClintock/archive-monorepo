# Registry schema

The full definition is in [schema.sql](schema.sql).

## Rules that apply everywhere

- **Flags** (`is_…`, `offers_…`) are 1 for yes, 0 for a confirmed no, and NULL for unknown.
- **NULL is explained.** `null_reasons` is a JSON object naming every empty column in a directory record and why:

| Reason | Meaning |
|---|---|
| `blank` | The source has the field but it was empty |
| `not_reported`, `missing`, `not_applicable` | The source says so explicitly |
| `not_in_dataset` | The source does not have this field |
| `placeholder: …` | The source held filler such as "No Address" |
| `not_a_web_address: …` | The website field held something else, such as a street address |

- **Nothing is overwritten.** Each release adds rows. `institutions` shows the newest record for each institution. A final release outranks a preliminary one for the same year.
- **Nothing is merged by name.** Two institutions are the same only if NCES gives them the same permanent ID.

## IDs

| Kind | `institution_id` | Built from |
|---|---|---|
| Public school | `nces:sch:0100870` | State code + school number (`SCHID`) |
| Local agency | `nces:lea:0100005` | `LEAID` |
| State agency | `nces:sea:01` | State code (`FIPST`) |
| Private school | `nces:pss:A0100060` | `PPIN` |

`nces_id` is the official ID in the current release. For public schools it is the 12-digit `NCESSCH`, which contains the district and changes if the school moves. Between 2024-25 and 2025-26, 37 schools changed theirs. `institution_identifier` keeps every ID ever seen, including state IDs, with the years it was in use.

## Views to query

| View | One row per | Use it for |
|---|---|---|
| `institutions` | institution | Almost everything: the newest name, address, website, status, grades, location, enrollment and agency |
| `source_values` | institution, source row and field | Original values with NCES's definitions. Always filter by `institution_id` |
| `institution_changes` | change between years | Renames, status and website changes, moves between agencies |
| `yearly_snapshot` | institution and school year | The best directory record for each year |

Columns in `institutions` worth knowing:

- `is_operating`: NCES's own definition, from the start-of-year status. `status_updated` holds any later change. Private schools are 1 because only schools that completed the survey are listed; `operating_basis` tells the two apart.
- `state`: the state or jurisdiction responsible. `location_state` is where the institution is. They differ for Bureau of Indian Education schools (`BI`) and a few others.
- `grades_status`: `reported`, `none_offered`, `not_reported` or `not_in_dataset`.
- `students`: excludes adult education. When it is NULL, `students_status` says whether the count was missing or suppressed.
- `school_year`: the year being described. Public and private records differ.
- `in_latest_release`: 0 if the institution is absent from the newest directory of its kind.

## Tables

| Table | Contents |
|---|---|
| `release` | Each imported file: source address, version, retrieval time, hash, terms |
| `release_document` | Documentation saved with each release |
| `source_field` | Data dictionary: every field in every release. Descriptions are included where NCES publishes them in a workbook (CCD) |
| `source_record` | Every imported row, unaltered, as a JSON array in `source_field` order |
| `institution`, `institution_identifier` | Permanent identity and all known IDs |
| `snapshot` | An institution as described by one directory release |
| `geography`, `school_characteristics`, `enrollment` | Supplementary facts, each with its own release |
| `relationship` | Links between institutions, by release |
| `charter_authorizer` | Authorizers as reported, matched to an agency or not |
| `curated_link` | Mergers and successors added by hand, with evidence |
| `discrepancy` | Problems noticed during import |
| `current_record`, `institution_search`, `meta` | Rebuilt after each update; not for direct use |

For enrollment, only the two school-total rows per school are stored, out of 11 million rows by grade, race and sex. The full file stays in `data/raw/`.

## Relationships

Read each row as "subject *type* object".

| Type | Meaning | Basis |
|---|---|---|
| `administered_by` | Public school → the agency that reports it | Reported |
| `overseen_by` | Local agency → state agency | Reported |
| `component_of` | District → supervisory union or shared administration | Derived from a shared union code within a state |
| `authorized_by` | Charter school → authorizing agency | Derived, only when ID and name both match |

An agency is often not a school district: check `type` for charter agencies, service agencies and state-operated agencies. Private schools have no agency.

Montana's 56 supervisory unions are county superintendents, and NCES does not list their member districts. New York City is one union with 33 component districts, which NCES counts as a single agency in its totals.

## Useful queries

```sql
-- Operating high schools with a website
SELECT institution_id, name, website FROM institutions
WHERE is_operating = 1 AND offers_12 = 1 AND website IS NOT NULL;

-- Regular districts, largest first
SELECT a.institution_id, a.name, a.website, sum(s.students) AS students
FROM institutions a JOIN institutions s ON s.agency_id = a.institution_id
WHERE a.is_operating = 1 AND a.type LIKE 'Regular public school district%'
GROUP BY a.institution_id ORDER BY students DESC LIMIT 100;

-- Where a value came from
SELECT r.title, r.school_year, r.source_url, r.retrieved_at FROM institutions i
JOIN release r USING (release_id) WHERE i.institution_id = 'nces:lea:4808940';
```
