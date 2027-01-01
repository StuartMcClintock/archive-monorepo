# Security model

Assume that every website, document and model response is hostile. The goal is that a successful
attack on one component gains little. Containers reduce risk; they do not remove it.

## Trust boundaries

| Component | Network | Credentials | Can write |
| --- | --- | --- | --- |
| browser | gateway only | none | nothing |
| gateway | internet, browser, collector | none | nothing |
| LLM broker, API | internet, collector, finder, reviewer | one API key | nothing |
| LLM broker, CLI | collector, finder, reviewer, its egress proxy | one plan login | that login |
| CLI egress proxy | internet, its CLI broker | none | nothing |
| collector | gateway and broker only | none | archive, quarantine, jobs |
| processor | none | none | results only |
| clamd | none | none | its socket |
| finder | broker and lookup only | none | its own results |
| lookup | internet, finder | search keys | nothing |
| reviewer | broker only | none | verdicts about call logs; reads the archive |
| verifier | dedicated outbound network | none | verification reports only |
| wayback | dedicated outbound network | Internet Archive key | its own list of submissions; reads the archive |
| clamav-update | internet | none | definitions |

Only one LLM broker needs to run: the one you selected. API brokers contact provider URLs fixed in code.
CLI brokers have no direct route out; their proxy allows only the provider's hosts. None carries
collection traffic or shares a network with the gateway.

AWS credentials do not belong anywhere in this deployment.

## Controls and where they are enforced

| Threat | Enforced by |
| --- | --- |
| Unapproved destination or redirect | Gateway, from its own copy of the configuration, at every hop. It also applies `own_subdomains` and `meeting_services`. Only the collector's code knows whether the official website linked to a host at such a service, so a collector that is taken over could read those of other towns |
| SSRF, DNS rebinding | The gateway's proxy admits approved hosts on port 443 only, resolves once, requires every address to be public, and connects to that address. Chromium verifies TLS for the hostname |
| Browser exploits | Chromium's own sandbox, in a container without a route out, credentials, archive or settings. `seccomp-chromium.json` replaces Docker's profile there, because the sandbox needs user namespaces |
| Collector bypassing the gateway | Internal-only Docker networks. Preflight also refuses a default route |
| Prompt injection | Closed tool list, link ids, policy checks in code. The prompt is not a control |
| Oversized or endless responses | Limits in the gateway and again in the collector |
| Malware | Signature checks, clamd, quarantine. Any error means no release |
| Parser exploits | Separate no-network container, one limited process per document, output re-verified |
| Path tricks | Names built only from controlled values; relative paths validated; symlinks refused |
| A wrong or hostile website is found | Offline import keeps proposals pending. EC2 checks public HTTPS destinations. `--approve-official` requires a matching .gov registration. `approve --all` skips the review and all these checks, if you choose it |
| Misled finder | No route to the collector, gateway or archive. The lookup service opens only what a search returned, or what that redirects to, at public addresses and without scripts |
| Key or login theft | Each credential exists only in its broker or the lookup service; callers name one of four known agents, and cannot choose the prompt, tools, executable, arguments or URL |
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
- **The browser is exposed.** Chromium runs scripts from websites, and is the largest target here. If it
  is taken over, it can still only reach approved hosts, those below the departments' own domains, and
  those below `meeting_services` and `robots_domains`, but without pacing or robots.txt, and it can
  falsify what later pages contain. To allow its sandbox, its container may create user namespaces,
  which exposes more of the kernel. Rebuild its image often: `docker compose build --no-cache browser`.
- **The gateway has internet access** and handles messages from the browser. If compromised it could reach
  whatever the host lets it reach, which is why the host firewall rules in the deployment guide matter.
- **Some interrupted downloads go unnoticed.** Chromium reports a broken transfer as complete. The size is
  checked when the website declares it. If it does not, only a later parse error shows the damage.
- **Host services.** On some setups a container on an internal network can still reach services on the
  host's bridge address. The deployment guide includes a test.
- **Scanning.** ClamAV misses new and targeted malware. "Clean" means only "no known signature".
- **HTML parsing in the collector.** Pages are parsed there for links, in pure Python and with size
  limits, but not in the no-network container.
- **Model CLIs.** They are large agent programs that read hostile text while holding a login they must be
  able to read. Codex has no switch that provably removes every tool. The restrictions are described in
  [llm-backends.md](llm-backends.md), and are untested against the real programs. API backends have a
  much smaller attack surface.
- **The finder reads unknown websites.** It parses their HTML in its own container. What it leaves is text from
  strangers: the registry strips control characters, but a convincing false website can still convince a reviewer.
- **Submissions to the Wayback Machine** are public and hard to take back. Only categories that you list are sent, as
  addresses, by a job that you start yourself. Call logs have a [review](wayback.md#call-logs-and-privacy) first,
  which can be wrong.
- **Verification reports.** The verifier has read-only access to finder results and no access to the
  registry, archive or search keys. Its public HTTPS client validates DNS answers at each hop.
  A compromised instance could still forge observations. Keep automatic approvals off when in doubt.
- **Subscription charges.** The application cannot see or cap paid credits on a plan.
- **Personal data.** Masking is pattern-based and does not recognize names. Link labels, headings and
  a short excerpt from each page are sent to the LLM provider. The scout also sends up to 3,000 characters
  from the start of up to 10 files per department, with the same masking, so names in them reach the provider.
  Files whose link, page or first words are about named people, such as arrest logs, are not sent. The map holds
  the model's description, and never the text.
- **The review of call logs sends their whole text to the LLM provider**, with the names and addresses in it, because
  these are what it looks for. Only logs that a pattern already shows to be private are not sent. The answer is a
  checklist without free text, so neither the verdicts nor the log of the job repeat any of it. A text that
  tries to talk the model into "safe" can succeed, as far as no pattern objects.
- **Text recognition.** To read a scan, the processor draws its pages with PDFium and reads them with
  Tesseract. Both are native code that handles hostile files, in the container without network, in a process that
  can start neither programs nor threads. A file that crashes them is parsed
  again without them.
- **Approved sites can turn hostile.** Approval covers everything on that hostname.
- **Dependencies.** Locked hashes stop silent replacement, not a flawed release.
- **XML.** Word files are read with the interpreter's Expat, and refused if they declare a document type. `openpyxl` uses hardened parsing when `defusedxml` is installed. It could not be locked
  offline and is worth adding; until then, protection comes from the interpreter's Expat, the archive
  inspection and process limits.
- **No disk quota.** Docker volumes are not size-limited here. The application enforces
  `max_total_bytes`; use a dedicated filesystem for a hard limit.

## Dependencies and images

Chromium comes from Debian when the image is built, signed but without a fixed version.
`requirements/{gateway,collector,processor}.txt` are real, hash-locked files. They were resolved
offline on 2026-12-23 from package metadata already cached on the development machine, so they are
genuine but may not be the latest releases. No advisory check was possible. `pytest` and `ruff` are
unlocked for the same reason.

To update: edit the `.in` file, run the `uv pip compile` command shown at the top of the `.txt` file,
review the changes and advisories, and run the tests.

Base images are pinned by digest in [`images/pins.conf`](../../images/README.md), which both projects share.
`compose.yaml` cannot use an image without a digest. Review the pins and rebuild at least monthly, and
repeat the deployment checks after any change to an image, Docker or the host.
