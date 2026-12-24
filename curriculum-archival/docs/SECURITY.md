# Security

The system downloads files from thousands of sites that nobody has vetted, opens them with complex parsers, and shows their text to a language
model. This design assumes that some of them are hostile and that some defenses will fail, so no single one is relied on.

**Nothing here has been tested.** The controls exist in code and configuration. Verify them with the steps in `DEPLOYMENT.md`.

## What the repository provides

| Threat | Control | Where |
|---|---|---|
| Requests to private networks, the host or cloud metadata | URL rules on every request and redirect; the proxy checks the resolved address | `netguard.py`, `fetch.py`, `deploy/squid.conf` |
| The same, from scripts, frames and redirects in the browser | Each request is checked, and the browser has no route except the proxy | `services/browser/worker.py`, `compose.yaml` |
| Text that tries to instruct the model | No shell, file or free network tools; archiving limited to official sites; other addresses must have been seen on a page or in a search result | `scope.py`, `tools.py` |
| Malicious documents | Quarantine, type check, ClamAV, then conversion in a container with no network | `tools.py`, `filecheck.py`, `services/converter/` |
| Decompression bombs | Limits while decompressing responses, and on ZIP contents before opening | `fetch.py`, `filecheck.py` |
| Unsafe names and paths | Names rebuilt from letters and digits; every path checked to stay inside its folder | `archive.py` |
| Browser compromise | Chromium's own sandbox, non-root, read-only container, new browser for each page | `browser.Dockerfile`, `seccomp-chromium.json` |
| Exhausted resources | Budgets for each school; memory, CPU, process and time limits for each container and job | `budget.py`, `compose.yaml`, `services/common.py` |
| Leaked credentials | Files readable only by the agent container; removed from log lines; never stored | `config.py`, `logs.py` |
| A CLI that acts instead of answering | Its own container with no archive, documents or keys; every tool turned off; the first sign of a tool ends the request; a proxy that allows only the provider's addresses | `services/inference/`, `deploy/inference.Dockerfile`, `deploy/squid-llm.conf` |
| An unintended bill | No default provider or backend; no switching; the CLI's sign-in is checked before each request | `archiver/llm/`, `services/inference/` |
| Scripts in reports or archived pages | Everything escaped, no JavaScript, a strict content policy; saved pages end in `.html.txt` | `reports.py`, `archive.py` |

If the scanner is unavailable, nothing is archived. If Chromium cannot start its sandbox, it does not start. There is no setting that lets the agent
bypass the proxy.

`data/state/security.jsonl` records blocked addresses, refused redirects and archiving, infected files, and documents that need a privacy review.

## What the VM and firewall must provide

Application code and Compose files cannot guarantee these.

1. **An isolated VM.** No shared folders, clipboard, or credentials from your computer. Containers share the VM's kernel, so the VM is the real
   boundary. Take a snapshot before the first run.
2. **A firewall outside the containers** that drops traffic from Docker's networks to private, link-local and metadata addresses (`10/8`,
   `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`, and IPv6 `fc00::/7`, `fe80::/10`), and to your home or office network. This backs up the
   proxy if it is misconfigured or a name changes its address between check and use.
3. **No services on the VM that containers can reach.** Even an internal Docker network can reach the VM through its gateway address. Block incoming
   traffic from Docker's bridges, except between the containers.
4. **Docker Engine 26 or later.** Earlier versions could pass name lookups from internal networks to the outside, which is a way to leak data.
5. **User namespaces for Chromium.** Some distributions, including Ubuntu 23.10 and later, restrict them with AppArmor. If the browser reports "No
   usable sandbox", allow them for this container's profile. Never add `--no-sandbox`, `--privileged` or `SYS_ADMIN`.
6. **Disk limits and encryption.** Compose does not limit the size of `data/`. Put it on its own volume with a quota, and encrypt it.
7. **Updates.** Rebuild images at least monthly. Chromium, Ghostscript, Tika and Docling all parse hostile input.
8. **Provider spending limits** on each API key, and the credit settings of any account used through a CLI.

Do not mount home folders, publish ports, or give any container the Docker socket.

## Known weaknesses

- Chromium follows redirects without asking our code. For those, the proxy and firewall are the only checks.
- To allow Chromium's sandbox, the browser's seccomp profile permits new user namespaces. That exposes more of the kernel than Docker's default.
- The agent could request an address that a hostile page showed it. The request can carry little information, but it does tell that site that it was visited.
- The model provider receives the text of pages and documents, and the search provider receives school names.
- With the `cli` backend, Codex and Claude Code are large programs that read text from hostile pages. Codex has no documented switch for all of its
  tools. The switches that exist are set, and its events are watched, but a tool that reports no event would go unnoticed. The container is what
  limits the damage: the most it could expose is the sign-in in its own volume, and only to the providers' addresses.
- The volumes `login-openai` and `login-anthropic` hold working sign-ins. Anyone who can read them can use the account.
- ClamAV recognizes known malware. A clean result is not proof. Open originals inside the VM or in a viewer you trust, with macros disabled.
- Files flagged for macros or student records are kept. Review them, then decide whether to delete them.
- The proxy allows any public site on ports 80 and 443, because schools use many hosts.
- Base images are pinned by digest (`images/pins.conf`). Packages, Chromium and models are not until you do so (see `DEPLOYMENT.md`).
