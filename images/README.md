# Docker image pins

[`pins.conf`](pins.conf) lists every image that either project takes from a registry, with the exact version and its SHA-256 digest. A tag such as
`python:3.12` can point to something else tomorrow. A digest cannot. Both projects use the same file, on a Mac or VM and on AWS.

| Pin | Used by |
| --- | --- |
| `PYTHON` | All police images. Curriculum: agent, registry, tests, browser, converter |
| `DEBIAN` | Curriculum: both proxies |
| `NODE` | Curriculum: the containers for Codex and Claude Code |
| `CLAMAV_AMD64`, `CLAMAV_ARM64` | The scanner and its updater in both projects. AMD64 is for the EC2 instance, ARM64 for Apple silicon |

## Use

**Locally**, run this once in each terminal, inside `police-archival/` or `curriculum-archival/`, and again after `pins.conf` changes. The `docker compose` commands in the
guides then work as written.

```sh
eval "$(python3 ../images/pins.py env --shell)"
```

It chooses the ClamAV image for this computer's processor. If Docker runs on a different one, add `--platform amd64` or `--platform arm64`.

**On AWS** there is nothing to set. `./infra deploy` uses the `pins.conf` of the commit that it deploys, so deploying an older commit also brings back its images.

## What enforces it

- Each `compose.yaml` writes `@sha256:` into the image name itself and takes only the digits from a variable. Without them, Compose stops with
  "required variable … is missing". This also holds for plain `docker compose`, and whatever `.env` contains.
- The Dockerfiles have no default base image.
- `python3 images/pins.py check`, and `./infra validate`, fail if any digest is missing or malformed, or if the version is not one that the applications support.
- `./infra deploy` checks the commit before it sends anything. The instance checks the merged Compose configuration, and that each image is for AMD64.
- `infrastructure/tests/test_images.py` checks that both projects follow the same rules, and that no other image is used anywhere.

Nobody is stopped from setting the digits by hand in a terminal or `.env`. The image is then still pinned, but not to the reviewed version.

## Look up a digest

These commands read from the registry. They download no image and start nothing.

```sh
docker buildx imagetools inspect python:3.12.16-slim-bookworm
docker buildx imagetools inspect debian:bookworm-20261218-slim
docker buildx imagetools inspect node:24.24.0-bookworm-slim
docker buildx imagetools inspect clamav/clamav:1.5.5_base
docker buildx imagetools inspect clamav/clamav-debian:1.5.5_base
```

1. Check the platforms. The first three must list both `linux/amd64` and `linux/arm64`, `clamav/clamav` must list `linux/amd64`, and `clamav/clamav-debian` `linux/arm64`.
2. Copy the `Digest:` near the **top**. The digests further down, beside each platform, are for one processor only.
3. In `pins.conf`, put it after the version, in place of `MISSING` or the old digest, so that the line ends in `@sha256:` and 64 digits.
4. Run `python3 images/pins.py check`, and commit the file.

If a version does not exist, choose the nearest one that does with the same first two numbers (for Debian, another date). Never copy a digest from another version or from a chat.

## Review and update

Monthly, and sooner if one of these images has a serious vulnerability:

1. Look for newer versions on the official pages: [Python](https://hub.docker.com/_/python), [Debian](https://hub.docker.com/_/debian),
   [Node.js](https://hub.docker.com/_/node), [ClamAV](https://hub.docker.com/r/clamav/clamav). Read the release notes.
2. Change the version and the digest together. Keep both ClamAV pins at the same version. If the version is unchanged, look its digest up again: official images are rebuilt
   under the same tag when Debian fixes something.
3. Run `./infra validate`, and commit `pins.conf` alone, so that it is easy to undo.
4. Rebuild with `docker compose build`, or `./infra deploy`. Run the tests, and repeat the project's isolation checks. The police attestation has to be renewed.
5. To go back, revert the commit and rebuild.

`pins.py` permits only Python 3.12, Debian bookworm, Node 24 and ClamAV 1.5. Moving beyond those is a compatibility decision: change `ALLOWED` there. The police project's Python
packages are locked for 3.12.

**Malware definitions are not pinned.** The `_base` images contain the scanner without definitions. `clamav-update` downloads those into a volume of their own, several times a day for
curriculum, and whenever you or `./infra up police` run it for police. Updating a pin does not touch them. When you switch one Docker host between the two ClamAV images, delete that volume first, because
the two may use different user IDs. The definitions are then downloaded again.

## Not covered

Digests fix the starting image, not what a build adds to it. Curriculum's Python packages, Chromium in both projects, Tika and document models, and Debian packages in general, are still whatever is current on the day of the build. See
"Lock dependencies" in [its guide](../curriculum-archival/docs/DEPLOYMENT.md#lock-dependencies). The police project's Python packages are locked by hash.
