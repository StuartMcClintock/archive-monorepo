# Submitting to the Wayback Machine

The archive keeps some records itself and leaves others to the Internet Archive. This job submits the **addresses**
of public files, never files: the Internet Archive fetches each one from the website itself.

| Kinds | Here | Wayback Machine |
|---|---|---|
| Minutes, transcripts, agendas, packets; news releases, crime alerts; newsletters, manager reports; resident surveys, input and requests | address only | yes |
| Complaints, force, stops, reviews, oversight, surveillance | saved | yes |
| Call logs | saved | **no**, unless you ask for it, and then [only reviewed ones](#call-logs-and-privacy) |
| Notices, unsolved cases | saved | **no** |

The first row is `run.address_only` and the last one follows from `wayback.categories` and `wayback.leave_out`, in
[collection.yaml](../config/collection.yaml). Files that were saved before a kind became "address only" stay here.

**A submission is public and hard to take back.** The copy stays when the town removes its own. Call logs, notices
and unsolved cases can tie private people to an address, a call or a debt. Accountability is in both places, because
the owner of a website can ask the Internet Archive to exclude it. News and minutes can name people too, so decide
whether this is right for you, and read the Internet Archive's [terms](https://archive.org/about/terms) first.

## Where it runs

It can run on your Mac or on the instance, but only in **one** place at a time, because the record would split otherwise.

| | On your Mac | On the instance |
|---|---|---|
| Costs | nothing | the instance has to be on, for days |
| Needs | a Mac that is awake, plugged in and online | nothing |
| Starts | by hand | by itself with a collection, if the key is there |
| The Internet Archive sees | your own internet address | the one of the instance |

The Mac needs no container for this. The job opens none of the websites: it sends their addresses to `web.archive.org` as text, and
reads its short answers. The collector does open them, so it stays on the instance.

## On your Mac

Once: `./infra wayback key` puts the key into your Keychain. Get it as described below, in steps 1 and 2. Then remove it from the
instance, so that no collection starts the job there: `sudo archival set-secret police internet_archive_key`, and leave it empty.

```bash
./infra wayback list            # after each collection, while the instance is on: the record and the list
./infra wayback count           # what is left, and the totals of all runs
./infra wayback run --limit 5   # try it with five
./infra wayback run             # all. Ctrl+C stops it, and the next run goes on
./infra wayback show            # the progress in your browser, from a second window
```

`./infra dashboard` also shows saves from this Mac on the overview and Wayback Machine pages.
It checks that your local record includes the instance's history when you connect. If you first brought the record to your
Mac while the dashboard was open, reconnect the dashboard. You can leave the submitting job running.

The Internet Archive refuses new connections for a minute or two after about a dozen of them. The job therefore keeps one open.
If it is still refused, it waits, and the page "Status" says for how long and why.

`list` refuses while a job runs on the instance. `run` keeps the Mac awake, but not with its lid closed. If the connection is
gone, it tries again every 15 minutes. Once a day, and at its end, it [publishes a fingerprint](#proving-that-it-was-you) of the record. The record is in
`police-archival/data/wayback/submissions.jsonl`, which is not in Git: **back it up**. A new list can be fetched during a run.

## History and recovery

The next live run imports earlier submissions into `wayback.sqlite3` beside the log. To do this ahead
of time, stop the previous version of the submitter and run `./infra wayback migrate`. The command
can run again safely. It checks the indexed prefix and imports any new lines. A crash can leave an
incomplete final line. The next writer preserves those bytes and adds a newline before continuing.

The log is still the source for the public fingerprints. SQLite also keeps per-address state,
saved versions, run starts and finishes, and individual refusals. Back up **both** with one export.
The Wayback Machine dashboard shows refusal counts by reason for the last hour, 24 hours, seven
days and all runs. Old logs can recover `too-many-daily-captures` responses. They omit earlier
session and account throttling. The counts are per response, so several hits can affect one URL.

A restart honors pending submission and polling cooldowns separately. With `--limit`, an active
submission cooldown ends the command early. A URL that receives `too-many-daily-captures` is
deferred until 00:05 UTC the next day without spending a retry. Migration removes those charges
from the latest daily refusals. Other URLs remain eligible. The stored times are our retry policy,
not a guarantee of when the Internet Archive will accept the next submission.

### Local exports

Run these commands on the Mac that submits. Once migrated, exports can run during a submission.

```bash
./infra wayback export
./infra wayback snapshot
```

`export` adds new data under `police-archival/data/wayback-history/`. Files under `submissions/`,
`events/` and `runs/` are grouped by UTC day and starting row. Each file is at most 16 MiB.
Another export on the same day creates additional files only when new records exist.
`fingerprints.jsonl` in that directory lists the ranges, file checksums and cumulative hashes.
Keep this directory together. `snapshot` writes a separate consistent SQLite copy to
`police-archival/data/wayback-snapshot.sqlite3`, replacing the previous snapshot. Use the
incremental exports for recovery. They also reconstruct the fingerprinted file.

### Private GitHub backup

The files contain URLs, job IDs and operational details. Keep them out of the code repository.
Create a dedicated **private** GitHub repository, install GitHub CLI, sign in with `gh auth login`
and configure HTTPS Git access with `gh auth setup-git`. Set a Git author name and email on this Mac.
Replace `OWNER/REPO` with that repository's owner and name.

```bash
./infra wayback backup --github OWNER/REPO
```

This checks repository visibility, fetches the `wayback-history` branch if present, exports
new rows, commits the export and pushes that branch without force. The private checkout lives in
`police-archival/data/wayback-private/OWNER/REPO/`. It is independent of the local export.
The command never commits the live database, address list or account key. If Git leaves unfinished
changes, inspect the private checkout before retrying. Keep the existing public fingerprint workflow.

Run the backup command after a collection or daily using your scheduler. For example, a daily
cron entry with Git and `gh` on its PATH could use the following command. The Mac needs to be awake
with credentials available. No schedule is installed by the submitter.

```cron
15 1 * * * cd /absolute/path/to/archive-monorepo && ./infra wayback backup --github OWNER/REPO
```

### Restore on a replacement Mac

Install the Python environment and check out the code with its public fingerprints. Restore
**before** fetching the address list or starting a job. Choose one of these commands.

```bash
./infra wayback restore --github OWNER/REPO
./infra wayback restore    # from data/wayback-history/ copied to the replacement Mac
```

Recovery checks each range and digest, reconstructs the database and original log in a temporary
directory, then checks SQLite integrity and any fingerprints in this checkout. An existing database,
submission record or progress file prevents installation. A backup older than a known public
fingerprint also fails. Keep other copies until recovery succeeds.

The backup covers the local submitter through its last successful export. Set up the Keychain
again with `./infra wayback key`, run `./infra wayback list` to get the latest candidates from the
instance, and check `./infra wayback count` before resuming. Pulling submissions from an EC2
writer transfers its submission file only. Its separate operational events stay on that machine.

## Set up the instance, once

1. Create an account at <https://archive.org/account/signup>.
2. Signed in there, open <https://archive.org/account/s3.php>. It shows an access key and a secret key.
3. On the instance: `sudo archival set-secret police internet_archive_key`. Type both as `accesskey:secret`.
4. For tens of thousands of files, first tell the Internet Archive about the plan: `info@archive.org`.

## Run on the instance

**A collection starts this job by itself**, once the key is set. `sudo archival collect police --no-wayback -- ...` leaves
it out. If the job is running already, it goes on and submits what the collection finds. If it cannot start, the
collection runs all the same and the command says why. To submit without a collection:

```bash
sudo archival wayback police                           # what is left, and the totals of all runs
sudo archival wayback police -- --live --limit 5       # try it with five
sudo archival wayback police -- --live                 # all
sudo archival logs police --wayback
```

It needs the same authorization as a collection and may run beside one. `--category meetings` narrows it, and
`--then-stop` before the dashes stops the instance when no job is running any more. Run the same command again
to go on: what has an answer is not sent twice, unless the file has changed since.

**Order.** The list can be longer than what one account can submit in weeks, so the order decides what gets there. Each
department gets 100 addresses (`wayback.department_round`) before any gets its next 100. Within these, records of
accountability and the voice of residents come first, then minutes, newsletters, news, and at last agendas and packets
(`wayback.order`). What was submitted before counts, so a new run goes on with the same round.

The job reads the list again every 10 minutes, so it also submits what a collection finds meanwhile. It ends when nothing
is left and no collection has been running for 15 minutes. A collection that waits for a plan limit counts as running.
With `--limit` it submits only what is on the list at the start.

| Limit | Here | Allowed for one account |
|---|---|---|
| New copies a minute | 3, and at most one look at the index every 4 seconds | 7 |
| New copies a day | 4,320 at most | 30,000 |
| Bytes a day (UTC) | 4.5 GB, of files whose size is known | 5 GB |

Normally the submitter allows at most two simultaneous captures. When Wayback returns
`user-session-limit`, new captures and index lookups pause for 15 minutes. The submitter
can still check jobs Wayback already accepted. If the status endpoint itself reports a session
limit, those checks pause too. A longer `Retry-After` takes precedence.

For the first hour after the pause, the submitter allows one capture at a time and at most
one per minute. Another session limit in that period raises the pause to 30 minutes, then
60 minutes on each further hit. An accepted job does not erase the earlier limits. SQLite
preserves the deadline and recovery period through restarts. Session limits never cost a URL
a retry. The dashboard reports **Waiting** during the pause and **Recovering** at reduced speed.
A bounded run (`--limit`) stops on a session limit. On the instance, a job with no collection
alongside also stops on a fresh session limit.

Files that nobody kept have no known size, so the Internet Archive itself can end a day early. After either limit
the job waits until shortly after midnight UTC and says so in its log. The instance stays on meanwhile, but
its own time limit still applies: after a stop, start the job again. If the service refuses six requests in a row, the job waits 15 minutes
while a collection is running, or always on your Mac, and otherwise ends. These limits are from a
[draft of its documentation](https://docs.google.com/document/d/1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA)
and can change.

## Submitting what is kept here, too

Each saved file has its address in a manifest, so one command submits all of them:

```bash
sudo archival wayback police -- --category notices --kind unsolved_case   # only counts
sudo archival wayback police -- --live --category notices --kind unsolved_case
```

This works while the website still offers the file. Many towns replace or remove call logs after days, and then the
Wayback Machine cannot fetch them. The archive has the original bytes, address, time of collection, type and checksum
of each one (`originals/`, `manifest.jsonl`), which is what an upload to archive.org as an ordinary item would need. That
is a different service, and nothing here does it yet.

## Call logs and privacy

A call log can name people or show who called an ambulance, and a copy in the Wayback Machine is there for good. So each
saved log is judged first, and `--privacy-level` decides which ones a submission may include:

| `--privacy-level` | Submits | Holds back |
|---|---|---|
| `3`, the default | safe | unclear, private, not reviewed |
| `2` | safe, unclear | private, not reviewed |
| `1` | **everything**, also private logs and those that nobody reviewed | nothing |

**Private** is a log that contains the name, birth date or phone number of a private person, another number that belongs to one
person, such as a license plate, the exact address of a home, or a medical, sexual, domestic or child-related call that points to
one household. Blocks, intersections, businesses and the names of officers are fine. One line is enough, because the Wayback
Machine copies the whole file. **Unclear** means that it cannot be told, or that not everything could be read.

### 1. Review, on the instance

```bash
sudo archival review-call-logs police -- --live --limit 100 --workers 4   # a first try, with logs of many departments
sudo archival review-call-logs police -- --live --workers 4               # all that have no verdict yet
sudo archival review-call-logs police                                     # what is known, without the model
sudo archival logs police --review
```

It can run beside a collection, and uses the same plan. Two checks read the whole text. Patterns find birth dates and social
security numbers, which settle it, and signs such as many exact addresses. Then a model answers a checklist. **Safe** needs both: the
model found nothing, and no pattern saw a sign. A log of more than about 300,000 characters is read in samples, so it is never safe.
The verdicts are in `/srv/archival/police/reviews/verdicts.jsonl`: the checksum of the file, the verdict, which questions led to it
and who decided, but nothing from the log. Stop it at any time, and the next one goes on.

### 2. Check it yourself

The model can be wrong, so look at some before the first submission:

```bash
sudo archival review-call-logs police -- --sample 20
```

This lists up to 20 logs of each verdict in `reviews/samples/`, mixed, from as many departments as possible. Open the addresses in
`sample.csv`, note your own verdict, and only then compare with `sample-key.csv`. The mistake that matters is a log that you find
private and the review found safe.

### 3. Submit

Give call logs a run of their own, because in a longer list they come last:

```bash
./infra wayback list                                          # takes the verdicts along
./infra wayback count --category calls                        # level 3
./infra wayback count --category calls --privacy-level 2
./infra wayback run --category calls --privacy-level 3
```

`sudo archival wayback police -- --live --category calls --privacy-level 3` does the same on the instance. If one address had several
versions, the strictest verdict counts. An address that is a call log for one department and something else for another is held
back in every run, also without `--category calls`.

**What a verdict cannot promise:** it is about the version that was saved. If a town puts a new log at the same address, the Wayback
Machine copies the new one, which nobody has read.

## The record

`/srv/archival/police/wayback/submissions.jsonl` shows what this project added to the Wayback Machine. Before each
submission the job asks the [public index](https://github.com/internetarchive/wayback/tree/master/wayback-cdx-server)
for the oldest copy, and notes the answer and the time (`first_copy_before`, `looked_up_at`). Without an answer
it sends nothing. Lines are only added:

| `status` | `first_copy_before` | Meaning |
|---|---|---|
| `saved` | `none` | **It was not there before, and now is.** This is the number to quote |
| `saved` | a time | It had an older copy, and now has a new one |
| `already_there` | a time | It had one, so nothing was sent |

`./infra dashboard` shows them on the page "Wayback Machine". Its page "Status" has a bar for the whole list over all runs, and
says whether the job is healthy. "Done" means that an
address has an answer, not that it was saved. While a collection runs, the list grows, so the percentage can go down.
The time left is a rough estimate from the last hours. The job notes the numbers for this in `progress.json` beside the
record; losing that file does no harm.

The overview and Wayback Machine page also show the total known size of successfully saved files across all runs.
Each version at an address counts once, including newer copies. Retries, pending submissions and copies already there
contribute nothing. The total uses the source file sizes recorded by the collector (1 GB = 1,000,000,000 bytes).
The dashboard lists saves with unknown sizes separately. For those files we usually kept only the address.
The Internet Archive fetches files itself, so its actual transfer and storage totals may differ.

`sudo archival wayback police` counts these over all runs, by kind. Copy the record to your Mac after each run with
`./infra pull-findings police --submissions`, because the instance has the only other one. It refuses a record that
does not continue your copy.

### Proving that it was you

The Internet Archive does not say who asked for a copy, as far as its documentation tells. So `./infra wayback run`
adds a line with the SHA-256 of the record to [`wayback-fingerprints.jsonl`](../wayback-fingerprints.jsonl), once a day and at its
end. It shows that you had this exact record, with the job number of each submission, by the day others received the fingerprint.
Your own clock and the date of a commit prove nothing, because anyone can set them. So each line gets two dates from others:

- It is pushed to the branch `wayback-fingerprints` on GitHub. Open a pull request for it when it suits you: it collects the lines
  until you merge it, and the next one starts again from `main`. Any way of merging works, and you may delete the branch after.
- The Wayback Machine is asked for a copy of the file as it is in that commit. The output has the address of the copy.

Your open branch and files are not touched, and only this one file is ever pushed. If it fails, for example without a connection,
the submissions go on and it tries again every hour. Saving the copy is tried five times. To publish one at any time:
`./infra wayback fingerprint`. What was published last is in `fingerprint.json` beside the record. The fingerprint does not reveal
any address.

The record only grows, so an old fingerprint can always be checked, with the `bytes` of its line:

```bash
head -c <bytes> police-archival/data/wayback/submissions.jsonl | shasum -a 256
```

This is evidence, not certainty: it shows who had the record, and the Wayback Machine shows that the copies exist. Never edit
either file, and keep a backup of the record, because without it the fingerprints prove nothing.

"Not there" means: no successful copy of this address in the index, which can be some hours behind. The same file
may be there under another address. Every line has the address and the `timestamp`, so anyone can check it.

- `sent`: accepted, without a result yet. The next run asks again.
- `saved`: a new copy. `https://web.archive.org/web/<timestamp>/<url>` shows it after about 12 hours.
- `already_there`: the Wayback Machine had a copy from the last ten years (`wayback.keep_days`).
- `failed`: such as `not-found`. It is not tried again.
- `try_again`: such as a timeout, or a website that refuses the Internet Archive. Three runs try it.

After five refusals in a row by one website, the run leaves out the rest of its files.

## Isolation

It sees that a collection is running by a lock on `.collecting` in the archive, and never contacts it.
On the instance, the container has a network of its own, reads the archive without being able to change it, and is the only one
with this key. It sends requests to `web.archive.org` only, and uses no model.
