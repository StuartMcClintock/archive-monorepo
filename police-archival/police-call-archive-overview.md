# Police Call Archival Project

## Purpose

The Police Call Archival Project aims to preserve publicly available historical records of calls for police service in the United States. Police departments and other law enforcement agencies publish these records in many different formats and through many different websites. Some maintain extensive historical datasets, while others publish only recent daily or weekly logs and eventually remove older records.

The project seeks to prevent the loss of this information by collecting it systematically, preserving it in durable form, and documenting where it came from, when it was collected, and what period it covers.

The archive is intended to support future historical research, public-interest research, and analysis of patterns in police activity. It is not intended to serve as a real-time police monitoring service or a system for tracking named individuals.

## What the project collects

The collection focuses on publicly published records of requests for police service and related dispatch activity, including:

- Daily, weekly, monthly, and annual calls-for-service logs.
- Historical computer-aided dispatch (CAD) records that agencies release publicly.
- Downloadable calls-for-service datasets on government open-data portals.
- Combined call and incident logs when they contain relevant calls-for-service information.

Since December 2026, it also covers other published records that show the life of a community and how it was policed: public meetings, what residents said, police news, police accountability, local newsletters, and property and other notices. The [README](README.md#scope) lists what belongs to each. A survey of 400 departments showed that these are widely published and at risk of being lost.

A call for service is not necessarily evidence that a crime occurred. The archive should preserve the terminology and distinctions used by the publishing agency, rather than treating all calls, incidents, reported crimes, and arrests as equivalent.

Original source files are the authoritative archival materials. Where feasible, the project also preserves machine-readable derivatives, while documenting their relationship to the originals. Records should remain organized by the agency that published them, with date coverage and source information retained.

## Ultimate goal

The long-term objective is a broad, durable, continuously maintained historical archive covering as many United States police departments and other relevant law enforcement agencies as feasible.

Ultimately, the project should be able to:

- Identify relevant agencies and officially published sources across the country.
- Recover as much accessible historical material as possible and document the limits of that recovery.
- Revisit sources regularly so that newly published and revised records can be preserved before they disappear.
- Adapt to differences in publication schedules, file formats, agency naming conventions, and website structures.
- Maintain reliable provenance, integrity information, version history, and an understandable record of collection gaps.
- Support long-term storage, restoration, and, where appropriate, research and archival access.
- Grow to include additional publicly available historical sources where their provenance, collection permissions, privacy implications, and safety can be established.

Nationwide coverage is an aspiration, not a guarantee that every agency publishes call logs or that all past records can be recovered. The project should distinguish unavailable records, unsupported sources, collection failures, and confirmed coverage rather than presenting missing data as complete.

Future research interfaces, structured incident-level normalization, historical visualization, and additional access arrangements may be useful, but they are not prerequisites for building a valuable archive. Any future release or access policy should account for sensitive information and agency-applied redactions.

## Minimum viable product (MVP)

The MVP is a small, working archival system that demonstrates reliable collection across multiple independently operated official police or municipal websites.

It will:

- Accept a manually supplied list of police departments and their official starting websites.
- Discover relevant published calls-for-service records and historical datasets without requiring a separate scraper written for each department.
- Follow approved official sources and direct links to explicitly approved third-party document or public-data hosts.
- Collect accessible historical files and support subsequent runs that identify new or changed records.
- Preserve original files and machine-readable versions when safe, feasible conversion is available.
- Organize output by department and date coverage, and retain provenance, integrity information, collection status, and logs that a person can inspect locally.
- Support configurable parallel collection across independent departments.
- Run collection and document processing in restricted Docker environments, with downloaded files treated as untrusted.
- Demonstrate correctness initially using synthetic local fixtures, then through separately authorized testing against a limited set of real departments.

The MVP is successful when it can reliably demonstrate the above behavior, report meaningful gaps and failures, and produce an archive that is straightforward to inspect and hand off to future long-term storage infrastructure.

### Outside the MVP

- Autonomous nationwide discovery of agencies.
- Full coverage of every document format or interactive data portal.
- Real-time dashboards, police scanner feeds, and alerts.
- Automated public-records requests, authentication, or access to nonpublic systems.
- News from the press, individual police reports, and arrest-only logs.
- A universal incident-level data schema, individual-person search, or enrichment of agency-redacted data.
- Public-facing search or visualization tools.
- Production scheduling, distributed infrastructure, and direct cloud uploads.

## Relationship to the broader archival effort

This project is independent of the school curriculum archival project. Each has its own subject-specific agent workflow, collection rules, local archive layout, and operational isolation. The police archival system is intended to use a hardened Docker environment; the curriculum project is planned for a dedicated virtual machine.

Both projects can eventually use a common, separate persistence pipeline that packages completed collections, compresses them, verifies their integrity, and stores them durably in Amazon S3. That pipeline should not need to understand police or curriculum content, and the collection agents should not need access to its cloud credentials.

Shared security practices and reusable hardening or document-safety tooling may be valuable, but establishing a generic collection framework is not an MVP objective.

## Guiding principles

1. **Preservation first.** Prioritize retaining source materials and their provenance over extracting or interpreting every individual record.
2. **Historical rather than operational use.** Collect published historical and closed-call records; do not create a live monitoring or individual-tracking service.
3. **Inspectability.** A person should be able to understand what was collected, where it came from, what failed, and what remains missing.
4. **Integrity.** Preserve changed versions without silently overwriting prior captures, and distinguish original records from derived representations.
5. **Responsible collection.** Respect source restrictions, reasonable rate limits, privacy, and agency-applied redactions.
6. **Security by design.** Treat web content, links, and files as untrusted; minimize the privileges of collection agents and isolate parsing and conversion.
7. **Incremental expansion.** Validate the process on a limited set of agencies before expanding geographic coverage or adding more complex sources.
