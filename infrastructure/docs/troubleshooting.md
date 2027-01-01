# Troubleshooting

`./infra` ends with 1 for errors, 2 for wrong usage, 10 for a sign-in that has expired or is too old, 11 for a missing permission, 12 for other AWS errors, and 20 if a command failed on the
instance. **M** = on your Mac. **E** = on the EC2 instance.

## Before and during provisioning

| Problem | What to do |
| --- | --- |
| The sign-in has expired | `aws login --profile archival`, then repeat. Work on the instance and in CloudFormation goes on without you |
| "AWS refused to deliver" a command, `AccessDenied` | The command did not run. Usually the sign-in is more than 12 hours old. `./infra start` and `connect` can still work then. Sign out of the AWS console in the browser, then `aws logout --profile archival` and `aws login --profile archival`. To see since when you are signed in, look at `creationDate` of a recent event in CloudTrail |
| Signed in to another account | Nothing was done. Check the profile, and `ACCOUNT_ID` in `local.env` |
| `iam:CreateRole` or `iam:PassRole` is refused | See [Permissions](deployment.md#permissions). There is no workaround |
| The instance type or quota is refused | The free plan may exclude it. Choose another x86_64 type with at least 8 GiB that `./infra preflight` lists as Free Tier eligible. Do not upgrade the plan without deciding to |
| A VPC cannot be created | Last resort: `NETWORK_MODE=existing` with your default VPC and one of its public subnets. The security group stays closed, but the instance then shares a network with whatever else is in that VPC |
| `ROLLBACK_COMPLETE` | The creation failed and was undone. The reasons were printed, and `./infra status` shows them again. `./infra destroy` removes the empty stack |
| `DELETE_FAILED` | `./infra status` names the resource. Usually something outside this stack uses it. Run `./infra destroy` again afterwards |
| "the archive volume … exists" | You have a kept archive. Set `EXISTING_DATA_VOLUME_ID`, or pay for a second one with `--new-data-volume` |

## The instance runs, but Systems Manager is not online

Nobody can then confirm the automatic stop. `provision` stops the instance by itself. After `start`, do it yourself: `./infra stop`.

Likely causes: no route to the internet (with `NETWORK_MODE=existing`), a restriction in the account, or a failed first boot. The boot log helps, and only reads:

```sh
# M
aws ec2 get-console-output --profile archival --region us-east-2 --latest --output text --instance-id <id>
```

## Setup failed

`./infra bootstrap` prints the failed step and the end of the log. The complete log on the instance is `/var/log/archival/bootstrap.log`. Every step can be repeated.

| Step | Likely cause |
| --- | --- |
| check the automatic stop | The first boot did not finish: `sudo cloud-init status --long`. Stop the instance, destroy it, and provision again |
| install operating system updates | Ubuntu's mirrors, or another package process. Repeat |
| mount the archive volume | The volume is not what was expected. **It was not changed.** Read the message. Never format it by hand |
| install Docker | Ubuntu's repository has a version that is too old. Isolation depends on it, so there is no override |

## Deploying and running

| Problem | What to do |
| --- | --- |
| "does not pin every image" | Fill in the digests that it names in `images/pins.conf` ([guide](../../images/README.md)), commit, and deploy again |
| A part or the checksum is wrong | Deploy again. The previous release stays in use |
| The build failed | **E** `sudo less /var/log/archival/build-<project>.log`. Often a full system disk: `sudo archival prune`, or a larger `ROOT_VOLUME_GIB` with a new instance |
| "does not keep the designed isolation" | The application's `compose.yaml` changed in a way that `host_core.py` does not expect. Review the change, then update the rules and tests together. Do not bypass it |
| "No usable sandbox", or the `browser` service never becomes healthy | Ubuntu blocks user namespaces for Chromium: `sudo journalctl -k \| grep apparmor`. Give this one container an AppArmor profile that is Docker's default plus `userns,`, through `security_opt` in `compose/<project>.yaml`. It is not included because it could not be tested. Never use `--no-sandbox`, or turn the restriction off for the host |
| The dashboard does not open | **E** `sudo systemctl status archival-dashboard.socket archival-dashboard.service` and `sudo journalctl -u archival-dashboard`. "Port in use" on the Mac: `./infra dashboard --port 8800` |
| Name lookups fail in containers | **E** `/etc/resolv.conf` must list the VPC's DNS server, not 127.0.0.53. `sudo systemctl restart archival-firewall archival-police-firewall` reads it again |
| A connection is blocked that should work | **E** `sudo nft list table inet archival_guard` shows counters. Only ports 80 and 443 to public addresses are open |
| Containers are killed, exit code 137 | Not enough memory. README, "Memory and processors" |
| Police: definitions are too old | **E** `sudo archival refresh-definitions`, which a timer also does twice a day. The scanner loads them within minutes |
| Docker does not start | It needs the firewall and the archive volume: `systemctl status archival-firewall srv-archival.mount docker` |
| The instance stopped during a job | The runtime was used up. Start it, extend it, and start the job again. Archived files are kept |

## Recovering the archive

- **The instance is broken, the volume is fine:** `./infra destroy` keeps the volume. Set `EXISTING_DATA_VOLUME_ID` and provision again. Keys, the attestation and all verification have to be repeated.
- **The stack was deleted in the console:** the volume is kept as well. `./infra costs` shows its ID.
- **From a snapshot:** create a volume from it in the zone you want, encrypted, with the tags `ManagedBy=archive-monorepo-infrastructure` and `Purpose=archive-data`. Then use it like a kept volume.
