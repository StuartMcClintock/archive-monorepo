# Deployment and verification

Steps 2 to 4 were run once, on 2026-12-23, on an Apple silicon Mac with Colima, except the checks for CLI
brokers with a real CLI. No provider or website was contacted. Your result can differ. Do each step on the machine that will collect, and stop if a
result differs. Compose settings show intent; these checks show whether your host delivers it.

To use the EC2 instance in [`infrastructure/`](../../infrastructure/README.md), follow that guide for steps 1 to 3, then continue with step 4.

## 1. Prepare

1. Choose a host. A dedicated VM is preferable to a personal computer. On Linux, prefer
   [rootless Docker](https://docs.docker.com/engine/security/rootless/). On a Mac,
   use Colima as described below. Docker Desktop makes it hard to add firewall rules inside its VM.
2. `cp .env.example .env`. Check that every image in [`../images/pins.conf`](../../images/README.md) has a digest:
   `python3 ../images/pins.py check`.
3. `cp config/departments.example.yaml config/departments.yaml` and list a few departments.
   [`python3 -m registry draft`](../registry/README.md) can write the entries. Check each
   site's terms and robots.txt yourself.
4. Choose a provider, backend and model, and set up its key or login as described in
   [llm-backends.md](llm-backends.md). Prefer an API backend for the first pilot: it has fewer parts.
5. Put `ARCHIVE_LLM_PROVIDER`, `ARCHIVE_LLM_BACKEND` and `ARCHIVE_LLM_MODEL` in `.env`, or pass the flags to
   each `preflight` and `collect` command.
6. `cp config/deployment-attestation.example.yaml config/deployment-attestation.yaml`. Leave every
   item false for now.
7. Create the archive directory. On Linux: `sudo install -d -o 10001 -g 10001 data/archive`.
8. Review `requirements/*.txt` against current advisories.

### On a Mac

Colima runs Docker in a Linux VM. Give it only the folders it needs, not your home directory:

```sh
brew install colima docker docker-compose docker-buildx
colima start --profile police-archive --vm-type vz --mount-type virtiofs --cpu 4 --memory 8 \
  --ssh-agent=false --ssh-config=false --mount "$PWD/config" --mount "$PWD/docker" \
  --mount "$PWD/secrets" --mount "$PWD/data/archive:w"
```

Homebrew prints a `cliPluginsExtraDirs` setting to add to `~/.docker/config.json`. If you move the
project folder, update the paths in `~/.colima/police-archive/colima.yaml`.

## 2. Build and load definitions

Run the first line again in every new terminal. Without it, `docker compose` stops and names the missing variable.

```sh
eval "$(python3 ../images/pins.py env --shell)"
docker compose --profile collect --profile anthropic-api build     # Use your LLM profile.
docker compose run --rm clamav-update
```

Schedule `clamav-update` daily from the host. Restart `clamd` afterwards, or let it reload by itself.
Scans are refused once definitions are older than `max_definition_age_hours`.

## 3. Restrict gateway egress on the host

The gateway refuses private addresses in code. `docker/egress-firewall.sh` adds an independent rule, so
that a compromised container cannot reach your network or the Docker host. It matches the fixed
network names in `compose.yaml`. Run it as root where Docker runs, at every boot:

- **Linux:** `sudo sh docker/egress-firewall.sh`, for example from a systemd unit that starts after Docker.
- **Colima:** set this in `~/.colima/police-archive/colima.yaml`, then `colima restart -p police-archive`:

  ```yaml
  provision:
    - mode: ready
      script: sudo sh /path/to/police-archival/docker/egress-firewall.sh
  ```

It needs rootful Docker with iptables. Rootless Docker and Docker Desktop need an equivalent at the VM or
network level. If you cannot restrict egress, use an isolated VM or network segment.

Then, once step 4 has started the gateway, check it. Every line must print `blocked`. Add your router's
address and another device on your network. On Colima, `192.168.5.1` is the VM and `192.168.5.2` is the Mac:

```sh
docker compose exec gateway python -c '
import socket
for host in ("192.168.5.1", "192.168.5.2", "172.17.0.1"):
    try:
        socket.create_connection((host, 22), 5); print("REACHABLE", host)
    except ConnectionRefusedError:
        print("REACHABLE, port closed", host)
    except OSError as e:
        print("blocked", host, type(e).__name__)'
```

## 4. Verify isolation

Start the services with the live phrase set, while the attestation still blocks collection:

```sh
export POLICE_ARCHIVE_LIVE=I-AM-AUTHORIZED-TO-COLLECT
docker compose --profile anthropic-api up -d                     # Use your LLM profile.
docker compose ps
```

**No published ports**: `docker compose ps` must show no `0.0.0.0:` or `[::]:` mapping.

**Collector has no direct egress.** Each line must print `blocked`:

```sh
docker compose run --rm --entrypoint python collector -c '
import socket
for host, port in [("1.1.1.1", 443), ("8.8.8.8", 53), ("host.docker.internal", 22), ("2606:4700:4700::1111", 443)]:
    try:
        socket.create_connection((host, port), 5); print("REACHABLE", host)
    except OSError as e:
        print("blocked", host, type(e).__name__)
try:
    socket.getaddrinfo("example.com", 443); print("EXTERNAL DNS RESOLVES")
except OSError:
    print("blocked dns")'
```

If external DNS resolves, names could be used to leak data; upgrade Docker or block it at the host.
Also test the bridge address of `collect_internal` (from `docker network inspect`) against a port that
is open on the host. If it is reachable, see Docker's `isolated` gateway mode for internal networks.

**Gateway cannot reach private networks.** Use the address of your router or another local device:

```sh
docker compose exec gateway python -c '
import socket
for host in ["169.254.169.254", "<router-address>", "host.docker.internal"]:
    for port in (80, 443):
        try:
            socket.create_connection((host, port), 5); print("REACHABLE", host, port)
        except OSError as e:
            print("blocked", host, port, type(e).__name__)'
```

**Processor has no network**: this must print only `lo` (and inert tunnel devices, if any):

```sh
docker compose exec processor python -c 'import socket; print(socket.if_nameindex())'
```

**Hardening is in effect**, for each running service:

```sh
docker inspect --format '{{.Name}} ro={{.HostConfig.ReadonlyRootfs}} caps={{.HostConfig.CapDrop}} priv={{.HostConfig.Privileged}} net={{.HostConfig.NetworkMode}} sec={{.HostConfig.SecurityOpt}} user={{.Config.User}} mounts={{range .Mounts}}{{.Destination}}:{{.RW}} {{end}}' $(docker compose ps -q)
```

**Credentials are only in their broker**: this must print an empty list for `gateway` and `processor`, and
for the collector (use `run --rm --entrypoint python collector`):

```sh
docker compose exec gateway python -c '
import pathlib
print([str(p) for p in map(pathlib.Path, ("/run/secrets", "/auth")) if p.exists()])'
```

**CLI backends only.** Run this for the broker you use. The first two lines must say `blocked`, the third
must contain `403`, and the fourth `200`. For Anthropic, change the names and use `api.anthropic.com`:

```sh
docker compose exec llm-openai-cli python -c '
import socket
for host in ("1.1.1.1", "host.docker.internal"):
    try:
        socket.create_connection((host, 443), 5); print("REACHABLE", host)
    except OSError as e:
        print("blocked", host, type(e).__name__)
for host in ("example.com", "chatgpt.com"):
    s = socket.create_connection(("llm-openai-egress", 8082), 10)
    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode()); print(host, s.recv(100))'
```

Then confirm that `docker inspect` shows only `/auth` as writable for that broker, and that the CLI
reports your plan login:

```sh
docker compose exec llm-openai-cli codex login status
docker compose exec llm-anthropic-cli claude auth status
```

The proxy's host list for Codex comes from its public behavior, not from OpenAI's documentation. If Codex
needs another host, it fails; review the host before adding it in `network/egress_proxy.py`.

**Scanner detects the EICAR test file.** This sends the harmless industry test string through the real
scanner client. It must print `infected`:

```sh
docker compose run --rm --entrypoint python collector -c '
import asyncio, pathlib
from datetime import timedelta
from police_archive.documents.scanner import ClamdScanner
p = pathlib.Path("/data/quarantine/eicar-test.bin")
p.write_bytes(b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*")
try:
    print(asyncio.run(ClamdScanner(pathlib.Path("/run/clamd/clamd.sock"), timedelta(hours=72)).scan(p)).status)
finally:
    p.unlink()'
```

Then `docker compose stop clamd` and run it again: it must raise `ScannerError`. Start it again.

## 5. Attest and pilot

1. Set each item in `config/deployment-attestation.yaml` to true only if its check passed, with your
   name and today's date. `llm_cli_broker_is_isolated` matters only for CLI backends. It expires after 90 days. Repeat step 4 after changing Docker, the host, an
   image or `compose.yaml`.
2. Set `POLICE_ARCHIVE_LIVE` in `.env` and run `docker compose run --rm collector preflight`.
3. Pilot with one department and small limits, for example `max_files: 5`, `max_pages: 5` and
   `workers: 1`. Add `--limits`, because `run.no_limits` in `config/collection.yaml` lifts them. The first live run is also the first test of the LLM provider integration.
4. Read `summary.md`, the manifest, the logs and the quarantine records. Compare the results with the
   website by hand before adding departments.

To stop everything: `docker compose --profile '*' down`. Avoid `-v`, which deletes quarantine, definitions and CLI logins.
Unset `POLICE_ARCHIVE_LIVE` when you are not collecting.
