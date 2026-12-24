# Security

The instance downloads and opens files that nobody has vetted. The purpose of this setup is that a successful attack reaches a machine with nothing of
yours on it, instead of your Mac. **None of it has been verified on a real instance.** Use the [checklist](deployment.md#part-2-verify-the-instance).

## Layers

| Layer | What it does | What it cannot do |
| --- | --- | --- |
| Separate machine | Holds no credentials, files or network of yours. Your Mac opens the connections, through AWS | Protect what you copy back |
| Security group | Nothing in. Only TCP 80 and 443 out | Tell websites apart, or see containers |
| Host firewall, [`host/firewall.sh`](../host/firewall.sh) | Containers cannot reach the metadata service, private addresses, the host, or ports other than 80 and 443. Nobody can open a connection to the host | Tell websites apart |
| Docker networks | Only proxies and gateways have a route out. Parsers and scanners have none | Withstand a flaw in the kernel or in Docker |
| The applications | Which sites, redirects and addresses are allowed. Robots.txt, scanning, quarantine | Work if their own container is taken over |

Port 80 stays open because Ubuntu's signed packages and some school websites need it. The police gateway uses HTTPS only.

### Metadata service

The address 169.254.169.254 hands out credentials for the instance's role. Containers are kept from it in three independent ways: a token is required, and its reply may
not travel the extra hop into a container (`HttpPutResponseHopLimit: 1`); the host firewall drops the packets; and the applications' proxies refuse the address. On the host, only root may
ask, which the Systems Manager agent needs.

### Containers

The Compose files of the applications already set non-root users, read-only file systems, no capabilities, no new privileges, limits, and no network for document processing. Nothing of
that is changed. Before each deployment and start, `archival` checks the merged configuration and refuses it if any service has a published port, the Docker socket, a
host path outside its own project, a secret that is not its own, or an unexpected way out. `archival verify` checks the same on the running containers.

Changes made for this host: smaller limits, paths on the archive volume, `restart: on-failure` instead of `unless-stopped`, and quarantine on the archive volume.
UID 1000, which some containers use, belongs to an account without login or sudo.

## Permissions

| Who | May |
| --- | --- |
| You, on the Mac | Create and delete this stack, and use Systems Manager. See [deployment.md](deployment.md#permissions) |
| The instance's role | Let the Systems Manager agent register and exchange messages. No S3, EC2, IAM, Parameter Store or logs |
| The applications | Nothing in AWS. They have no AWS credentials and cannot reach the instance's |
| The future storage pipeline | Nothing yet. Give it its own role with write access to its own bucket, separate from collection |

## Where secrets are

| Place | Holds |
| --- | --- |
| Git, template, user data, stack outputs, releases | None. Tests and the release filter look for the obvious ones |
| `/etc/archival/<project>/secrets/` on the instance | Provider keys, each readable only by the user of the container that needs it |
| Docker volumes on the system disk | CLI sign-ins, if you use those backends |
| Systems Manager command history, 30 days | The source code of each deployment and the output of `./infra` commands. No secrets, but anyone who can read the history of your account can read the code |

Typing a key in `./infra connect` sends it through the encrypted session. If you have turned on session logging in Systems Manager, turn it off before.

## The dashboard

`archival-dashboard.service` starts at the first visit and listens on 127.0.0.1 only. Whoever may open a Systems Manager session to the instance may see it, and so may any program on your
Mac while `./infra dashboard` runs. It reads files that websites had a hand in, so systemd gives it a temporary user, no network, and a read-only view of the police folder without quarantine
and without keys. It refuses requests under another host name, which stops websites that point their own name at it. Check the limits with `sudo systemd-analyze security archival-dashboard`.

## Risks that remain

- **The two projects are not isolated from each other by a strong boundary.** They share a kernel, a Docker daemon and a disk. An escape from one container reaches both
  archives and all keys on the instance. This is accepted for the first version. Separate instances solve it (README, "Separate instances later").
- **Root on the instance can do everything there:** change archives, use the keys, disable the automatic stop, and use the role of the instance. The role allows little. Keys need a spending
  limit at the provider for this reason. Suspect a compromise? `./infra stop`, revoke the keys, and do not reuse the instance.
- **Archives could be altered by a compromised collector.** The checksums are stored beside the files. Only a copy elsewhere protects against that, and there is none yet.
- **Data can leave through allowed ways:** requests to approved sites, DNS lookups by the proxies, and text sent to model providers.
- **Chromium's sandbox** needs user namespaces, and the seccomp profiles of both projects' browser containers permit them. Ubuntu 24.04 may block them. Never solve that with `--no-sandbox` or by turning
  off the restriction for the whole host.
- **Most of what curriculum installs is not pinned** by hash, as its own guide explains: Python and Debian packages, Chromium, Tika and models. Its
  Docker images are pinned, like those of the police project.
- **Collected files can harm whoever opens them.** A clean scan only means that no known pattern was found.
- **Updates** are installed daily by Ubuntu, except Docker, which only `./infra bootstrap` updates. Run it at least monthly, and rebuild the images.
- **Anyone who can sign in to your AWS account** as you can open a root terminal on the instance.

If a check fails and you cannot explain it, do not collect. Nothing in these scripts turns a protection off.
