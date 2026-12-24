# Security model

Assume that every website, document and model response is hostile. The goal is that a successful
attack on one component gains little. Containers reduce risk; they do not remove it.

## Trust boundaries

| Component | Network | Credentials | Can write |
| --- | --- | --- | --- |
| gateway | internet, collector | none | nothing |
| LLM broker, API | internet, collector | one API key | nothing |
| LLM broker, CLI | collector, its egress proxy | one plan login | that login |
| CLI egress proxy | internet, its CLI broker | none | nothing |
| collector | gateway and broker only | none | archive, quarantine, jobs |
| processor | none | none | results only |
| clamd | none | none | its socket |
| clamav-update | internet | none | definitions |

Only one LLM broker needs to run: the one you selected. API brokers contact provider URLs fixed in code.
CLI brokers have no direct route out; their proxy allows only the provider's hosts. None carries
collection traffic or shares a network with the gateway.

AWS credentials do not belong anywhere in this deployment.

## Controls and where they are enforced

| Threat | Enforced by |
| --- | --- |
| Unapproved destination or redirect | Gateway, from its own copy of the configuration, at every hop |
| SSRF, DNS rebinding | Gateway resolves once, requires every address to be public, connects to that address, and verifies TLS for the hostname |
| Collector bypassing the gateway | Internal-only Docker networks. Preflight also refuses a default route |
| Prompt injection | Closed tool list, link ids, policy checks in code. The prompt is not a control |
| Oversized or endless responses | Limits in the gateway and again in the collector |
| Malware | Signature checks, clamd, quarantine. Any error means no release |
| Parser exploits | Separate no-network container, one limited process per document, output re-verified |
| Path tricks | Names built only from controlled values; relative paths validated; symlinks refused |
| Key or login theft | Each credential exists only in its broker; callers cannot choose the prompt, tools, executable, arguments or URL |
| A model CLI acting on its own | Tools switched off, event stream watched, process group killed at the first tool event, no route out except the proxy |
| Billing by the wrong method | Separate brokers, login type verified before a run, conflicting variables refused, no fallback |
| Sensitive data in prompts or logs | Table bodies removed, contact details masked, log fields from a closed list |

Live mode also requires `--live`, the `POLICE_ARCHIVE_LIVE` phrase, a current operator attestation,
a matching gateway configuration, the selected and authenticated LLM broker, fresh malware definitions, a live processor, and a process
that is non-root, without capabilities, seccomp-filtered and on a read-only root.

## Remaining risks

- **Container escape.** All containers share a kernel. A kernel or runtime flaw defeats this design.
  Use a dedicated VM, or rootless Docker on Linux, to limit the damage.
- **Self-checks are not proof.** Preflight reads what the kernel reports inside the collector. It
  cannot see host firewall rules or a misconfigured network. The attestation is a person's statement.
- **The gateway is exposed.** It handles hostile HTTP and TLS with internet access. If compromised it
  could reach whatever the host lets it reach, which is why the host firewall rules in the deployment
  guide matter.
- **Host services.** On some setups a container on an internal network can still reach services on the
  host's bridge address. The deployment guide includes a test.
- **Scanning.** ClamAV misses new and targeted malware. "Clean" means only "no known signature".
- **HTML parsing in the collector.** Pages are parsed there for links, in pure Python and with size
  limits, but not in the no-network container.
- **Model CLIs.** They are large agent programs that read hostile text while holding a login they must be
  able to read. Codex has no switch that provably removes every tool. The restrictions are described in
  [llm-backends.md](llm-backends.md), and are untested against the real programs. API backends have a
  much smaller attack surface.
- **Subscription charges.** The application cannot see or cap paid credits on a plan.
- **Personal data.** Masking is pattern-based and does not recognize names. Link labels, headings and
  a short excerpt from each page are sent to the LLM provider.
- **Approved sites can turn hostile.** Approval covers everything on that hostname.
- **Dependencies.** Locked hashes stop silent replacement, not a flawed release.
- **XML.** `openpyxl` uses hardened parsing when `defusedxml` is installed. It could not be locked
  offline and is worth adding; until then, protection comes from the interpreter's Expat, the archive
  inspection and process limits.
- **No disk quota.** Docker volumes are not size-limited here. The application enforces
  `max_total_bytes`; use a dedicated filesystem for a hard limit.

## Dependencies and images

`requirements/{gateway,collector,processor}.txt` are real, hash-locked files. They were resolved
offline on 2026-12-23 from package metadata already cached on the development machine, so they are
genuine but may not be the latest releases. No advisory check was possible. `pytest` and `ruff` are
unlocked for the same reason.

To update: edit the `.in` file, run the `uv pip compile` command shown at the top of the `.txt` file,
review the changes and advisories, and run the tests.

Base images have no default, because no digest could be verified offline. Suggested starting points
are `python:3.12-slim-bookworm` (small, current security support, glibc wheels) and the official
`clamav/clamav` image. Pin both by digest in `.env`, rebuild at least monthly, and repeat the
deployment checks after any change to an image, Docker or the host.
