# Submitting to the Wayback Machine

Some public files are found but not kept here: meeting packets, and agendas of meetings that have minutes. This
job asks the Internet Archive to keep them, and then the files that this archive did save, so that they exist in
two places. It sends **addresses, never files**: the Internet Archive fetches each one from the website itself.

**A submission is public and hard to take back.** The copy stays when the town removes its own. For this reason
only `meetings`, `news` and `newsletters` are submitted (`wayback.categories` in
[collection.yaml](../config/collection.yaml)). Call logs, complaints and notices often name private people or
their homes. News releases and minutes can name people too, so decide whether these three are right for you.

## Set up, once

1. Create an account at <https://archive.org/account/signup>.
2. Signed in there, open <https://archive.org/account/s3.php>. It shows an access key and a secret key.
3. On the instance: `sudo archival set-secret police internet_archive_key`. Type both as `accesskey:secret`.
4. For tens of thousands of files, first tell the Internet Archive about the plan: `info@archive.org`.

## Run

```bash
sudo archival wayback police                           # what is left, and the totals of all runs
sudo archival wayback police -- --live --limit 5       # try it with five
sudo archival wayback police -- --live                 # all, until a limit or the end
sudo archival logs police --wayback
```

It needs the same authorization as a collection and may run beside one. `--category meetings` narrows it, and
`--then-stop` before the dashes stops the instance when no job is running any more. Run the same command again
to go on: what has an answer is not sent twice, unless the file has changed since.

| Limit | Here | Allowed for one account |
|---|---|---|
| New copies a minute | 5 | 7 |
| New copies a day | 7,200 at most | 30,000 |
| Bytes a day (UTC) | 4.5 GB, of files whose size is known | 5 GB |

Files that nobody kept have no known size, so the Internet Archive itself can end a day early. The run then
stops and says so. These limits are from a
[draft of its documentation](https://docs.google.com/document/d/1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA)
and can change.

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

`sudo archival wayback police` counts these over all runs, by kind. Copy the record to your Mac after each run with
`./infra pull-findings police --submissions`, because the instance has the only other one. It refuses a record that
does not continue your copy.

"Not there" means: no successful copy of this address in the index, which can be some hours behind. The same file
may be there under another address. Every line has the address and the `timestamp`, so anyone can check it.

- `sent`: accepted, without a result yet. The next run asks again.
- `saved`: a new copy. `https://web.archive.org/web/<timestamp>/<url>` shows it after about 12 hours.
- `already_there`: the Wayback Machine had a copy from the last ten years (`wayback.keep_days`).
- `failed`: such as `not-found`. It is not tried again.
- `try_again`: such as a timeout, or a website that refuses the Internet Archive. Three runs try it.

After five refusals in a row by one website, the run leaves out the rest of its files.

## Isolation

The container has a network of its own, reads the archive without being able to change it, and is the only one
with this key. It sends requests to `web.archive.org` only, and uses no model.
