# Deployment

Everything here happens **inside the isolated VM**. No step has been tried yet, so expect to fix small things, most likely library versions, the browser
sandbox and file permissions.

To use the EC2 instance in [`infrastructure/`](../../infrastructure/README.md) as the VM, follow that guide for steps 1 to 4. It has 2 CPUs and 8 GB of memory, so it applies lower limits.

## 1. Prepare the VM

- Linux on x86-64 or ARM, 8 CPUs, 32 GB of memory and 200 GB of disk is a comfortable start. Container limits add up to about 25 GB.
- Docker Engine 26 or later with the Compose plugin
- The firewall and isolation described in `SECURITY.md`
- A normal user to own the files. Membership in the `docker` group is equivalent to root, so use this VM for nothing else.

Copy the whole repository in, because the image pins are in `images/` at the top, but without `data/raw/`, `data/archive/`, `data/state/`, `.env`, or `secrets/`. Including `data/registry.sqlite` (about 600 MB) saves
building it again.

## 2. Configure

```
cp .env.example .env                  # set ARCHIVER_UID and ARCHIVER_GID from `id -u` and `id -g`
mkdir -p data/archive data/quarantine data/state data/reports/collection evaluation
touch secrets/anthropic_api_key secrets/openai_api_key secrets/brave_api_key
chmod 600 secrets/*_api_key           # then add the keys with an editor
cp config/local.example.toml config/local.toml   # optional; also uncomment ARCHIVER_CONFIG in .env
```

Choose a provider, a backend and a model in `config/local.toml` or `.env`. A key is needed only for the `api` backend of the provider you chose. For
the `cli` backend, follow `llm-backends.md` after step 4.

## 3. Build and run the tests

Docker images are pinned by digest in [`images/pins.conf`](../../images/README.md). Run the first line again in every new terminal. Without it, `docker compose` stops and names the missing variable.

```
eval "$(python3 ../images/pins.py env --shell)"
docker compose config --quiet
docker compose build
docker compose build agent registry test
docker compose run --rm test
```

The tests use no network, keys or real documents. Fix any failure before continuing.

## 4. Start the services

```
docker compose up -d --wait           # the first start downloads virus signatures and can take several minutes
docker compose run --rm registry stats         # or `registry update` first, to build the database here
docker compose run --rm agent check
```

`check` must print only `PASS`. It confirms that every service answers, that the agent has no direct route to the internet, and that the proxy
refuses private addresses. If a model is configured, it also checks the key or sign-in, without making a request that costs anything. Otherwise that
line says `SKIP`.

## 5. Verify the security controls by hand

```
# The converter and scanner have no way out. Both must fail.
docker compose exec converter python -c "import socket; socket.create_connection(('1.1.1.1', 443), 5)"
docker compose exec converter python -c "import socket; print(socket.gethostbyname('example.com'))"

# The browser has no direct route. Must fail.
docker compose exec browser python -c "import socket; socket.create_connection(('1.1.1.1', 443), 5)"

# A public name that resolves to a private address. Must print 403.
docker compose exec browser python -c "
import urllib.request as u
o = u.build_opener(u.ProxyHandler({'http': 'http://egress-proxy:3128'}))
try: print(o.open('http://10.0.0.1.nip.io/', timeout=10).status)
except Exception as e: print(getattr(e, 'code', e))"

# Services do not run as root, and cannot write to their own image.
docker compose exec browser sh -c 'id -u; touch /app/x'
docker compose exec converter sh -c 'id -u; touch /app/x'
```

Then:

- **Browser and its sandbox:** render a page. It works only if Chromium's sandbox started.
  ```
  docker compose exec browser python -c "
  import json, urllib.request as u
  r = u.Request('http://127.0.0.1:8080/render', json.dumps({'url': 'https://example.com/'}).encode())
  print(u.urlopen(r, timeout=110).read()[:300])"
  ```
- **Scanner:** the tests use a stand-in for ClamAV. Send the harmless [EICAR test string](https://www.eicar.org/) through the real one, and confirm that it is found.
- **Host:** from a container, try the VM's bridge address (`ip addr show docker0`) and any service it runs. All must fail.
- **Converter:** put a text PDF, a scanned PDF, a Word file and an old `.doc` through it, and read the results.

## 6. First collections

1. Choose one school that you know well: `docker compose run --rm registry search "name" --state TX`
2. `docker compose run --rm agent collect <id>`
3. Read the report. Compare it with what you find on the site yourself.
4. Run the same school again. Documents should be `unchanged`, with no new versions.
5. To compare models, repeat with other `--llm-provider`, `--llm-backend` and `--llm-model` options (`llm-backends.md`).
6. Continue with `EVALUATION.md` before collecting more widely.

`Ctrl-C` lets each school finish its current step, then writes manifests and the report. A second one stops at once, and the next run marks those
schools as interrupted.

## Inspect results

- **Report:** open `data/reports/collection/<batch>/index.html`. It uses no scripts and works offline. Links to originals assume that `data/archive` and
  `data/reports` stay in the same `data` folder.
- **One school:** `docker compose run --rm agent show <id>`, or read `manifest.json` in its folder
- **Across schools:** the database at `data/state/archive.sqlite`, for example:
  ```
  SELECT code, count(*) FROM failure GROUP BY code ORDER BY 2 DESC;
  SELECT classification, count(*) FROM document WHERE relevance != 'rejected' GROUP BY 1;
  ```
- **Security events:** `data/state/security.jsonl`
- **Proxy log:** `docker compose logs egress-proxy`

## Lock dependencies

After the tests and a first collection succeed, record exactly what worked:

- Python packages: run `pip freeze` in each image, or generate hashes with `pip-compile --generate-hashes`, and install with `--require-hashes`.
- Images: already pinned in `images/pins.conf`. Its [guide](../../images/README.md#review-and-update) describes the monthly review.
- Tika: set `TIKA_SHA512` in `.env`.

Commit these files. Repeat for each monthly rebuild.

## Settings that depend on each other

- `files.max_file_bytes` ≤ `StreamMaxLength` and `MaxFileSize` in `clamd.conf`, and `MAX_FILE_BYTES` for the converter
- `services.converter_timeout_seconds` ≥ `JOB_SECONDS` × (schools at once ÷ converter `JOBS`, plus one). The defaults suit two schools at once.
- `services.browser_timeout_seconds` > the browser's `JOB_SECONDS`
- `llm.max_concurrency` limits model requests over all schools. With the default of 1, two schools take turns, which slows each of them.
- With the `cli` backend, `llm.max_concurrency` ≤ the inference container's `JOBS`

## Backups

Stop collections, then copy `data/archive/` and `data/state/` together. Keep copies in at least two places. Once a year, compare files with the checksums in
their `metadata.json`.
