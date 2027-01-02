# AWS infrastructure

One EC2 instance on which both archival applications can run, away from your Mac. You manage it with `./infra` from the top folder of this
repository.

> **Status:** written without contacting AWS or Docker. The scripts for your Mac have run only against a fake AWS CLI, whose answers were written by
> hand. The stack was created for the first time on 2026-12-24. The setup of the instance has not been completed yet. Expect to fix small things, and treat every security statement here as a claim until you
> have worked through the checklist in [docs/deployment.md](docs/deployment.md#part-2-verify-the-instance).

- [docs/deployment.md](docs/deployment.md): permissions, first setup, and the verification checklist
- [docs/security.md](docs/security.md): what protects what, and the risks that remain
- [docs/troubleshooting.md](docs/troubleshooting.md): failures and recovery

## Quick start

Everything in this block runs **on your Mac**, in the top folder of this repository. Check the image versions in [`images/pins.conf`](../images/README.md), then review and commit `images/`, `infra` and `infrastructure/`,
because only committed files are sent to the instance.

```sh
# Local only. No AWS.
./infra validate
python3 -m unittest infrastructure.tests.test_commands      # runs ./infra against a fake AWS CLI
cp infrastructure/config/local.env.example infrastructure/config/local.env
./infra plan

# Reads from AWS, changes nothing.
aws login --profile archival
aws sts get-caller-identity --profile archival              # put the account ID into local.env
./infra preflight

# CREATES RESOURCES. CHARGES BEGIN. Asks twice.
./infra provision
./infra status

# Sends code to the instance and builds images there. Charges for the running instance continue.
./infra deploy curriculum
./infra test curriculum                                     # synthetic data, no network
./infra up curriculum
./infra verify curriculum

# When you are done
./infra stop
```

Real collection is not part of this. It needs the full checklist first, and starts only in a terminal on the instance.

## Architecture

```
your Mac ── HTTPS ── AWS Systems Manager ── HTTPS, opened by the instance ── EC2 instance (no inbound rule, no SSH, no key pair)
                                                                              │
  system disk, 30 GiB, replaceable        host: Docker, firewall, automatic stop, "archival" command
    images, releases, keys                 ├─ curriculum-archiver: its own networks, volumes and keys
  archive volume, 20 GiB, kept             └─ police-archive:      its own networks, volumes and keys
    /srv/archival/curriculum, police                │
                                                    └─ only through each application's proxy or gateway ── internet, ports 80 and 443
```

| Decision | Reason |
| --- | --- |
| One CloudFormation stack | One thing to create, look at and delete. The archive volume is in it, but is kept when the stack is deleted |
| Own VPC with one public subnet | Nothing else is in it, and it is free. A private subnet would need a NAT gateway or endpoints, which cost money all the time |
| 30 + 20 GiB instead of 20 + 30 | The curriculum images hold PyTorch, document models, Java, Chromium and ClamAV, so 20 GiB for the system looked too tight. Both sizes are guesses |
| Applications unchanged | Differences are in [`compose/`](compose/): limits for this instance, paths on the archive volume, and no restart after boot |
| Docker from Ubuntu's repository | No other publisher has to be trusted. Setup stops if the version is older than 26, which both projects need for isolation |
| Code sent through Systems Manager | The instance gets no GitHub access, and no S3 bucket is needed. `git archive` of one commit, in parts, checked by SHA-256 |
| Image pinned at creation | The latest Ubuntu image is looked up once. A later update cannot replace the instance because Canonical published a new one |
| Automatic stop on the instance itself | Works without permissions, sessions or a paid service |

### Files

```
infra                      the command (top folder)
images/                    Docker images by digest, for both projects
infrastructure/
  cloudformation/main.yaml all AWS resources, and the automatic stop
  config/                  defaults.env, and your local.env (not in Git)
  compose/                 settings added to each application's compose.yaml
  scripts/                 what runs on your Mac. infra_core.py holds the decisions
  host/                    what runs on the instance. host_core.py holds the decisions, archive_data.py manages collected data,
                           dashboard.py shows it
  tests/                   offline tests
```

## Requirements

**On your Mac:** AWS CLI 2, the Session Manager plugin, Git, and Python 3.9 or later. Nothing else has to be installed.

**AWS account:** permission to create the resources below, including an IAM role. [docs/deployment.md](docs/deployment.md#permissions) lists the
permissions. Your account is a Project account on a free plan, limited to us-east-2. Not known, and impossible to find out by reading only:

- whether it may create IAM roles and pass them to EC2, VPCs, and CloudFormation change sets
- whether `m7i-flex.large` starts on this plan. It is listed as Free Tier eligible, which means that credits pay for it, not that it is free
- whether the billing and Free Tier APIs answer. `./infra costs` works without them, but shows less

If something is refused, the scripts stop and name it. They never fall back to something less safe, and nothing here needs a paid plan as far as known.

## What is created

| Resource | Charged | When the stack is deleted |
| --- | --- | --- |
| EC2 instance `m7i-flex.large`, on demand | while running | deleted |
| Public IPv4 address, automatic | while running | released |
| System disk, 30 GiB gp3, encrypted | always, also while stopped | deleted |
| **Archive volume, 20 GiB gp3, encrypted** | always, also while stopped | **kept, and still charged** |
| VPC, subnet, internet gateway, route table, security group | no | deleted |
| IAM role and instance profile | no | deleted |

Not created: NAT gateway, load balancer, VPC endpoint, Elastic IP, S3 bucket, database, Secrets Manager, CloudWatch logs or alarms, snapshots.

## Costs

`./infra plan` calculates an estimate from the `PRICE_` settings. **Those prices were written from memory and not checked.** Compare them with
the [AWS price list](https://aws.amazon.com/ec2/pricing/on-demand/), and correct them in `local.env`. With them, the estimate is:

| | Estimate |
| --- | --- |
| While running | $0.10 per hour, $0.40 for a full start of 4 hours |
| Storage, always | $4.00 per month |
| 20 full starts in a month, with storage | about $12 |
| Never stopped | about $78 per month |

- **Estimated** costs come from `./infra plan`. **Usage charges, credits and what you pay** come from `./infra costs --billed`, which asks first, because
  the Cost Explorer API charges about $0.01 for each request.
- Billing data is often a day late, and AWS Budgets and its notifications depend on it. They can tell you about a mistake, but cannot stop it. The automatic stop can.
- Model providers bill separately. Set a spending limit there.
- **The archive depends on the free plan.** When its credits or its period run out, AWS may close the account and later delete what is in it. Check the terms of your plan, watch
  `./infra costs`, which shows the end date if the API answers, and copy the archive elsewhere in time. At the estimates above, $100 lasts about 8 months with 20 full starts a month,
  or about 5 weeks if the instance never stops.

## Settings

All are in [`config/defaults.env`](config/defaults.env), with explanations. Put changes in `config/local.env`. The files are read as data and never executed.

| Setting | Default | To change it later |
| --- | --- | --- |
| `INSTANCE_TYPE` | `m7i-flex.large` | `./infra provision --update`; restarts the instance |
| `DATA_VOLUME_GIB` | 20 | `./infra provision --update`, then `./infra bootstrap`; can only grow |
| `MAX_RUNTIME_MINUTES`, `STOP_GRACE_MINUTES`, `MAX_EXTENDED_RUNTIME_MINUTES` | 240, 15, 720 | `./infra bootstrap` |
| `CONTAINER_MEMORY_PERCENT`, `MIN_FREE_DISK_MIB` | 85, 2048 | `./infra bootstrap` |
| `DEPLOY_REF`, `PROJECTS` | see file | next `./infra deploy` |
| `ROOT_VOLUME_GIB`, network settings | 30, own VPC | `./infra destroy`, then `provision` with the kept volume |

Limits for single containers are variables in `compose/*.yaml`. Set them on the instance with `sudo archival edit <project> env`.

## Daily use

**M** = on your Mac. **E** = on the EC2 instance, after `./infra connect`.

| Where | Command | Effect |
| --- | --- | --- |
| M | `./infra start` | Starts the instance. **Charges begin** |
| M | `./infra send-departments police <file>` | Adds the departments of a local list to those on the instance, and removes none. Not during a job |
| M | `./infra dashboard` | The police archive in your browser, view only |
| M | `./infra pull-findings police` | Download and verify all police finder result files. Leaves the registry unchanged |
| M | `./infra status`, `runtime`, `jobs`, `disk-usage`, `logs <project>` | Read only |
| M | `./infra update <project>` | After a commit: everything from deploying to `verify`, and `bootstrap` if the host tools changed. Refuses while a collection runs. Afterwards only `sudo archival authorize` is left |
| M | `./infra up <project>` | Starts the services, but no collection. Updates malware definitions first. Police: with the model broker that its settings select |
| M | `./infra extend 2h` | Moves the automatic stop, by minutes, hours or days: `90m`, `2h`, `6d`. **Costs more** |
| M | `./infra down <project>` | Ends its jobs and services. Keeps data |
| M | `./infra stop` | Ends jobs cleanly, then stops the instance |
| E | `sudo archival collect <project> -- <options>` | **Real collection**, in the background |
| E | `sudo archival scout police -- <options>` | Maps where departments publish records, in the background. Contacts real websites, and reads a few files without keeping them |
| E | `sudo archival find police -- <options>` | Searches the web for missing department websites, in the background. `--search free` uses the free searches in turn, and `--search <name>` one of them |
| E | `sudo archival check-findings police -- --live --workers 4` | Verify finder homepages from an isolated container, without search or model keys |
| E | `sudo archival wayback police -- --live` | [Submit public addresses to the Wayback Machine](../police-archival/docs/wayback.md). A collection starts this by itself, unless you add `--no-wayback` before `--` |
| E | `sudo archival review-call-logs police -- --live --workers 4` | [Judge which saved call logs hold private details](../police-archival/docs/wayback.md#call-logs-and-privacy), before any goes to the Wayback Machine. Also during a collection |
| M | `./infra pull-findings police --checks` | Download verification reports to `police-archival/data/verifications/` |
| M | `./infra pull-findings police --maps` | Download the scout's maps to `police-archival/data/maps/`. A later map replaces an earlier one |
| M | `./infra wayback migrate`, `export`, `snapshot`, `restore` | [Index, back up or restore local Wayback history](../police-archival/docs/wayback.md#history-and-recovery) |
| M | `./infra wayback backup --github OWNER/REPO` | Export, commit and push Wayback history to the specified private repository. Use `restore --github OWNER/REPO` on a new Mac |
| M | `./infra wayback fingerprint` | [Publish a fingerprint of the record of submissions](../police-archival/docs/wayback.md#proving-that-it-was-you) on the branch `wayback-fingerprints`. `run` does this once a day and at its end |
| M | `./infra wayback list`, `count`, `run`, `show` | [Submit to the Wayback Machine from your Mac](../police-archival/docs/wayback.md), so that the instance can be off |
| M | `./infra pull-findings police --submissions` | Download the record of submissions to the Wayback Machine to `police-archival/data/wayback/`. Replaces your copy only if it continues it |
| E | `sudo archival findings police [name]` | Lists what these two left, or prints one file |
| E | `sudo archival stop-jobs` | Ends collections cleanly |
| E | `sudo archival collect <project> --then-stop -- <options>` | Also stops the instance, 5 minutes after the last job is done. For `scout` and `find` too |
| E | `sudo archival then-stop`, `then-stop --cancel` | The same for a job that is already running, or not after all |
| E | `sudo archival --help` | Everything else |

When the sign-in expires or is too old, commands end with code 10 and tell you how to sign in again. Expect that after 12 hours. What was already running on the
instance goes on. Repeat the command, or look at `./infra status`.

### Bring finder results back to your Mac

After the finder finishes, run `./infra pull-findings police` from the repository root while the instance is online.
It uses the Session Manager plugin to copy the JSON files from `/srv/archival/police/finder/results/` to
`police-archival/data/finder/results/` (ignored by Git). It checks each SHA-256 checksum and run ID before saving
any new files. Run it again to pick up later runs. Identical files are left alone. If a local file differs,
inspect it and move it aside before retrying. The command leaves all files on EC2 in place.

Both [registry imports](../police-archival/docs/discovery.md#on-the-instance) run offline. Use
`sudo archival check-findings police -- --live` on the instance to visit proposed websites with the same
network controls as the finder. The verifier reads finder results through a read-only mount and writes
reports to a separate directory. Use `./infra pull-findings police --checks` to bring those reports back.

### Automatic stop

Each start gets 4 hours. 15 minutes before the end, jobs are interrupted as if with Ctrl-C. Then the instance powers off, which stops it and
keeps both disks. No session has to be open. An extension applies to the current start only, up to 12 hours in total.

A timer on the instance does this, and a second, simpler one powers off at 12.5 hours whatever happens. Containers cannot reach either. Limits:

- They cannot help if the instance never gets as far as starting them. `provision` checks them, and stops an instance that it cannot reach.
- An attacker with root on the instance could disable them.
- A reboot starts a new 4 hours.

An independent stop on the AWS side would cover these cases, for example an EventBridge Scheduler rule that calls `StopInstances`, or a CloudWatch alarm. It would probably cost
nothing or a few cents per month, but needs another IAM role, and the free plan may not allow it. It is not included. Until then, look at `./infra status` when you finish.

## Deploy an application

The commit must exist in your local clone. It does not have to be pushed. Files that Git does not track are never sent, and a commit that contains
something like a key, an archive or `.env` is refused.

```sh
# Mac
./infra update police                        # after a commit: stop, deploy, build, test, start and verify
./infra deploy curriculum                    # the commit in DEPLOY_REF, normally HEAD
./infra deploy police --ref 1a2b3c4
```

`deploy` sends the files, checks the merged Compose configuration against the intended isolation, and builds the images. It starts nothing. Each
deployment has to be tested, verified and authorized again.

**Images.** The commit must contain a digest for every image in [`images/pins.conf`](../images/README.md), except the ARM64 scanner. Otherwise nothing is sent. The same rule holds for both projects, and there is
no setting for it here. The build stops if an image is not for x86_64.

To go back, deploy the earlier commit. Its images come back with it.

### Settings and keys on the instance

```sh
# EC2
sudo archival edit curriculum env            # model provider, backend, model
sudo archival edit curriculum local          # config/local.toml
sudo archival edit police env
sudo archival edit police departments        # starts as the synthetic example. For many, see below
sudo archival set-secret police anthropic_api_key     # asks for the key without showing it
```

**Many departments.** On the Mac, `registry sample` writes every department that has an approved website and no scout map yet. The second command
adds those that the instance does not have, and removes and changes none:

```sh
# Mac
(cd police-archival && python3 -m registry sample --count 20000 > data/remaining.yaml)
./infra send-departments police police-archival/data/remaining.yaml
```

The application checks the whole new list before it replaces the old one, which stays as `departments.previous.yaml`. From then on,
`collect` without `--department` or `--continue` means all of them.

Use keys made for this project only, with a spending limit. They are stored on the encrypted system disk, readable only by the container that
needs them, and are gone when the instance is deleted. Never paste a key into a `./infra` command: Systems Manager keeps a history of commands.
AWS Secrets Manager would cost a monthly fee for each secret and give the instance's role more permissions, so it is not used.

**Subscriptions (CLI backends).** Both applications support them in separate containers, and this setup keeps that. Sign in on the instance as
each project's `docs/llm-backends.md` describes, never by copying `~/.codex` or `~/.claude`. Unresolved: whether the providers' terms allow unattended
use on a server, whether the sign-in works from a data center address, and how long it lasts. Start with API keys.

```sh
# EC2, for example. First set CLAUDE_CODE_VERSION with: sudo archival edit curriculum env
sudo archival build curriculum llm-proxy inference-anthropic
sudo archival up curriculum --profile cli-anthropic
sudo archival compose curriculum -- exec inference-anthropic claude auth login
```

For police, first copy the CLI's Linux binary to `/opt/archival/current/police/police-archival/vendor/` and set its checksum. Later deployments keep
it, and build every CLI that has both.

**Models of police.** They have names, one is the default, and any other can be used for one run. All that are built stay ready side by side, so
changing needs no restart.

```sh
# EC2
sudo archival models police                          # the list, and which are ready
sudo archival models police claude                   # make it the default
sudo archival find police --model codex -- --live    # another one for this run. Also for scout and collect
sudo archival edit police models                     # add or change one: name = provider backend model effort
```

A new entry for the same provider and backend works at once. For another one, run `sudo archival build police` and `sudo archival up police`.

## Collect

Only after the [checklist](docs/deployment.md#part-2-verify-the-instance), for both the instance and the project.

```sh
# EC2. Curriculum also needs its school registry once. This downloads files from NCES.
sudo archival compose curriculum -- run --rm registry update

sudo archival authorize curriculum
sudo archival collect curriculum -- nces:sch:<number>
sudo archival collect police -- --live --mode backfill --department <id>
sudo archival jobs
sudo archival logs curriculum
```

`collect` refuses to start without a build, tests, verification and authorization for this exact commit, with little disk space or runtime left, or beside another
job. The police application's own live switch and attestation still apply. You can bypass `archival` with plain Docker commands. Don't.

With `--then-stop`, before the `--`, the instance stops by itself when no job has been running for 5 minutes, also if the job failed or ran out of
credits. The archive stays on its volume, and `./infra start` brings the instance back. Ending jobs yourself, updating and restarting cancel it. The
normal time limit still applies as a backup, so extend it for a long run.

A start can last up to 10 days, if `MAX_EXTENDED_RUNTIME_MINUTES=14400` is in `config/local.env`. Each start still begins with the normal limit,
so a forgotten instance stops after hours and not after days. Malware definitions are updated twice a day while the scanner runs, because
police refuses files when they are older than three days. `sudo archival status` says so if an update failed.

Jobs do not continue after a stop. Start them again: both applications recognize what they already have. For police, this goes on with every department that
the latest run did not finish, whatever ended it, with the same mode, workers, categories and work limits:

```sh
# EC2
sudo archival collect police --then-stop -- --live --continue
```

Options before the `--`, such as `--no-wayback`, are not remembered. `--continue <run>` names an earlier run. A department that made no progress in two runs in a
row is left out and named.

## Look at results safely

`./infra dashboard` shows the police archive in your browser: how many documents the Wayback Machine has because of this project and of which category, how much of that list is done, how far the running collection is and roughly how long it still takes, pulls, what deserves a check, which months are covered, search, extracted text and downloads. In a pull of thousands of departments, lists show the newest 200, and the page of a department has all of it. Once the manifests pass 70 MiB, files are shown by department only. It
is view only. Its page "Live" shows what each department of the running collection is doing, whether that uses credits, and
how much is queued. It updates itself every 10 seconds. Choose a department to follow its agent step by step, and to see its queue, what it skipped and why, and
what did not work. The agent's reasons come from a fixed list: free text of a model is never logged. It has no address on the internet: the page is on the instance itself, and Systems Manager brings it to your Mac.
Pages have no scripts, and show text only. **An original that you download is a file from a website**, so open it with care. Curriculum is not in it yet.

If you submit to the Wayback Machine from your Mac, use the same `./infra dashboard` command. When it connects, it checks
that the Mac's record starts with the entire instance record by comparing the size and SHA-256 of that part. If the Mac has
continued the record, the overview and Wayback Machine page read it on each refresh. The Mac serves those changes on
the usual local port and uses a second loopback port for the tunnel. Nothing is uploaded. If the check fails, the command
reports that those two pages show the instance alone.
If the connection to AWS ends, for example because the instance restarts, the page says why as far as it knows, and connects again while you have it
open. Until then it shows only one line of what it saw before. This needs the submission record on your Mac. Without one, repeat the command.

The page "Status" shows the collector and the Wayback job side by side, each with a bar, about how long it still takes, and one word about its health:

| | Collector, on AWS | Wayback Machine job, from your Mac |
|---|---|---|
| Working | It wrote to its log lately | At least 2 addresses a minute in the last hour |
| Recovering | – | For an hour after a session cooldown, one capture at a time and at most one per minute |
| Waiting | For the plan limit of the model | For the daily limit, or for the service to come back |
| Slow | – | Fewer, or a third of the time was lost. It says how long the Internet Archive held it up, and why |
| Needs attention | Silence, model errors, little space, many departments that got stuck, or a stop that comes too early | No results, or half of the addresses fail |
| Stopped, Finished | How it ended, and how to go on | The same |
| Off, Unknown | The instance is off, or there is no connection to it. Neither is a fault | – |

The Mac reads its own files for its job, and asks the instance for the rest, so each job shows its own latest news. The page also opens while the instance
is off, once this Mac has a record of submissions. If the connection ends, it stays open with what was last seen of the collector.

Archived originals are untrusted, even after a clean virus scan. In a terminal on the instance, look at them as text:

```sh
# EC2
sudo ls /srv/archival/police/archive/runs/
sudo less /srv/archival/police/archive/runs/<run>/summary.md
sudo archival compose curriculum -- run --rm agent show <id>
```

- Use `less`, not `cat`: text can contain codes that control your terminal. `./infra logs` removes them.
- Prefer manifests, summaries and extracted text. Only the dashboard's download button copies a document to your Mac. That is a decision to open an
  untrusted file: a separate VM is safest.
- Archives can contain personal information. Treat what you copy out of a terminal the same way.

## Pulls and old data

Each police pull has an ID that starts with its date and time in UTC, such as `20261224T063718Z-ac8216d8`. Every file records the pull that saved it. If a
file changes on the website, the next incremental pull saves it as a new version beside the old one, so earlier pulls stay complete.

```sh
# EC2
sudo archival pulls police                       # every pull: date, time, result
sudo archival pulls police <id>                  # the files that one pull saved
sudo archival periods police --dry-run           # which period each file covers, and why. Without --dry-run, the records are updated
sudo archival model-report police                # which model and effort found more, from run.model_experiment. Also during a collection
sudo archival data police                        # the current archive, and what was set aside
sudo archival data police set-aside              # start again with an empty archive. Named after its latest pull
sudo archival data police restore <name>         # bring it back. The current archive must be empty
sudo archival data police delete current         # or delete <name>. Asks first, and cannot be undone
```

This is for starting over, not for every pull: police skips what it finds in the current archive. `data` works for curriculum too, and refuses while a
container uses the archive. Quarantine is not touched. What was set aside still uses space on the archive volume.

## Disk space

`./infra disk-usage` shows both disks and each folder. Every two minutes, the instance checks for `MIN_FREE_DISK_MIB` of free space on each. Below that, it
ends running jobs, and starts no new ones. Both applications share the archive volume, so one can use up the other's space. `max_total_bytes` of the
police application is 180 GB, for a volume of 200 GiB. On a smaller volume, the check here comes first.

- **Archive volume full:** raise `DATA_VOLUME_GIB`, then `./infra provision --update` and `./infra bootstrap`. Nothing is lost. AWS limits how often a volume can change.
- **System disk full:** `sudo archival prune` on the instance removes finished jobs, the build cache and replaced images, but never volumes.

## Archive data

| | Survives stop | Survives `destroy` |
| --- | --- | --- |
| `/srv/archival`: both archives, quarantine, curriculum state and registry, settings without secrets | yes | **yes** |
| Keys, sign-ins, attestation, images, releases, malware definitions, police staging | yes | no |

A volume is formatted only if this stack created it, it is the right volume, this instance has never used it, and it holds nothing but zeros or the random filler of a new AWS volume. Every other case is an error. If the volume is missing, Docker does not start,
so nothing can be written in the wrong place.

**There is no backup.** One volume in one zone holds the only copy until the planned S3 pipeline exists. That pipeline should get its own IAM role, not this one.
To back up by hand, stop the instance and create an EBS snapshot, which is charged per GB and month.

### Destroy, and use the archive again

```sh
# Mac
./infra destroy                              # shows what goes and what stays, then asks
# put EXISTING_DATA_VOLUME_ID=vol-… into local.env, as it tells you
./infra provision                            # a new instance with the same archive
```

`./infra delete-archive-volume <id>` is the only command that deletes archive data. It needs the ID and two typed sentences.

## Memory and processors

The defaults assume one application at a time. The curriculum project's guide suggests
32 GB because ClamAV, Chromium and the document converter can all use substantial memory.

| | Limits |
| --- | --- |
| All containers together | 85% of memory, so that the host stays reachable |
| Curriculum | converter 4 GiB, clamd 3 GiB, browser 2 GiB, agent 1.5 GiB; one school, one browser job and one conversion at a time |
| Police | clamd 4 GiB, browser 2 GiB and 1.5 vCPUs, collector and processor 1.5 GiB each, gateway 0.5 GiB, model broker 0.5 GiB or 1.5 GiB for a CLI |

For a first police run, start with `--workers 2` and watch `sudo docker stats --no-stream`.
The police browser reached its previous one-CPU limit repeatedly while the two-vCPU host had spare capacity.
On EC2, run `sudo archival edit police env` to override `BROWSER_CPUS`, `BROWSER_MEMORY` and `BROWSER_TABS`.
To compare with the previous limits, use `BROWSER_CPUS=1.0` and `BROWSER_MEMORY=1536m`.
For more than 8 workers, use a machine with 4 vCPUs and 16 GB, and start with `BROWSER_CPUS=3`, `BROWSER_MEMORY=5g` and
`BROWSER_TABS=12`. The run's `summary.md` then shows whether pages had to wait for a free tab.
To compare limits, keep the worker count fixed and compare departments completed per hour of active collection, excluding model plan pauses.

The single limits add up to more than the machine has. That works while they do not all peak together. If they do, the kernel ends one process, and the file is reported as failed.

### Measure

```sh
# EC2, during a synthetic or first small run
sudo docker stats
free -m; vmstat 5
systemctl show archival.slice -p MemoryCurrent -p MemoryPeak
sudo journalctl -k | grep -i "out of memory"
sudo archival disk
```

For throughput, compare documents per hour in the applications' own reports. Move to a larger instance type if processes are killed for lack of memory, if `MemoryPeak` stays near the limit, or if `vmstat` shows
constant waiting. A larger type may not be allowed on the free plan. Try `--alongside`, which runs both applications, only after that.

### Separate instances later

Each application already has its own folders, networks, keys and release. To separate them, provision a second stack with another `STACK_NAME`, deploy one application to each, and copy
its folder in `/srv/archival` over. The applications do not change. `provision` refuses a second instance today, as protection against duplicates, so `refuse_duplicates` in `scripts/provision.sh` has to be adapted.
Do this before relying on the isolation between the two projects: see [docs/security.md](docs/security.md#risks-that-remain).

## Tests

```sh
# Mac. No AWS, Docker or network.
./infra validate                                          # files and decision logic
python3 -m unittest infrastructure.tests.test_commands    # simulated ./infra runs
```

The second one really runs the scripts, with a `PATH` that contains only a fake `aws` and basic tools. It shows how they react to prepared answers, not
that AWS gives such answers. Nothing tests the host setup before a real instance does.
