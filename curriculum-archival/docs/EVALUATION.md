# Evaluation

A run's own status cannot show what it missed. This compares collected schools with answers that a person prepared by looking at the sites.

## Measures

| Measure | Question | Calculation |
|---|---|---|
| Discovery recall | How much of what exists was found? | your materials that were archived ÷ all your materials |
| Precision | How much of what was archived belongs? | documents you judged relevant ÷ documents you judged |
| Classification accuracy | Is the type right? | found materials with your classification ÷ found materials |
| Extraction completeness | Did the text survive? | your phrases found in the extracted text ÷ all your phrases |
| Collection success rate | Did the run reach the right result? | materials found where some exist, or `no_relevant_materials` where none do |
| Time, cost, manual interventions | What does it take? | from the manifests, plus your own count |

Each is reported overall and by group, with the counts behind it. Recall comes first, because a material that is missed today may be gone later.

## Steps

1. **Choose schools.** The same seed always gives the same schools.
   ```
   docker compose run --rm agent sample /evaluation/round1.json --per-group 5 --seed 1
   ```
   There are six groups: public high, middle and elementary schools; charter schools; public schools with no website in the registry; and private
   schools. That makes 30 schools.

2. **Prepare answers before collecting,** so that the results do not influence you. Spend up to 45 minutes on each school's and district's sites. For each
   material, record in `materials`:
   - `title`, and every address in `urls` that leads to it
   - `classification`, one of the types in `archiver/tools.py`
   - three to five `phrases` copied from different places, including a table, a second column and a late page

   Set `reviewed_on` when the school is done, even if you found nothing. Schools without it are skipped. `tests/example_answers.json` shows the format.

3. **Collect.** `docker compose run --rm agent collect --file /evaluation/round1.json`

4. **Judge what was archived.** For each document in the report, add its `document_id` to `judgments` with `relevant` true or false. If you see a real
   material that you missed in step 2, add it to `materials` too. Count each time you had to step in under `manual_interventions`.

5. **Score.** `docker compose run --rm -T agent evaluate /evaluation/round1.json > evaluation/round1-scores.json`

## Reading the results

- Five schools per group is enough to find problems, but not to compare groups or claim a precise rate. Read `count` and `of`, not just the value.
- For each missed material, find the cause in the manifest: never reached the page, saw the link and passed over it, could not download it, or ran out of
  budget. Each calls for a different fix.
- Suggested bar before collecting widely: recall of at least 0.85, precision of at least 0.90, extraction completeness of at least 0.95, and no school
  wrongly reported as having nothing. These are starting points for you to adjust.
- After changing the model, instructions or limits, repeat the same schools. Use a fresh seed now and then, so that changes are not tuned to one sample.
- Sites change. If weeks pass between preparing answers and collecting, check that missed materials still exist.
- Once quality is steady, lower cost by adjusting one limit or setting at a time, and confirm that recall holds.
