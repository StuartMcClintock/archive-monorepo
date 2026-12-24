# Archival Project: Vision and MVP

## Long-term vision

Build a scalable digital archive of publicly accessible information that has lasting historical, educational, or research value but is at risk of disappearing as websites change, institutions close, and older records are removed.

The goal is not to archive the entire internet. Instead, the project should prioritize information with high long-term value relative to the cost of discovering, collecting, and preserving it. Potential areas include educational documents, historical real estate listings and photographs, and public institutional records such as police call logs.

Over time, the archive should make it possible to discover and compare records across institutions, locations, and time periods, including records that are no longer available at their original sources.

## Current MVP: U.S. K–12 educational curricula

Build an agent that can independently discover, retrieve, and archive publicly available curriculum materials and course plans from K–12 schools in the United States.

The objective is to preserve a historical record of what schools teach, what courses students can take, and how educational programs and requirements change over time.

### Scope decisions (December 2026)

- **Quality first, then cost, then coverage.** Start by making what is archived complete and correct. Once that is established, reduce the cost per institution while maintaining quality, so that the archive can cover as many institutions as possible.
- **Today forward.** The archive starts with what is published now. Its historical record builds up through repeated collection, not by backfilling past versions from sources such as the Wayback Machine.
- **Recurring crawl.** Institutions are revisited over time, so each record must support later versions, change detection, and materials that disappear from their source.
- **Privately maintained, possibly released later.** The archive will be preserved and maintained by its owner over many years. It may be released publicly decades from now, when much of this information may no longer be available elsewhere. Storage, formats, and documentation should be chosen to last that long.

### Target institutions

- Public schools, including charter schools.
- Private schools, including religious and independent schools.
- School districts and other educational organizations that publish curriculum materials on behalf of schools.
- Elementary, middle, and high schools across the United States.

The project should ultimately support nationwide coverage. Existing national school directories, such as the NCES Common Core of Data (CCD) and Private School Universe Survey (PSS), may provide useful starting points for identifying institutions.

### Target materials

Prioritize documents and webpages that describe the education offered by an institution, including:

- Course catalogs and program-of-studies guides.
- Curriculum guides, maps, and frameworks.
- Course descriptions, syllabi, and publicly available course plans.
- Subject- and grade-level learning objectives, instructional sequences, and scope-and-sequence documents.
- Course prerequisites, graduation requirements, and academic pathways.
- Archived or superseded versions of these materials, when the institution still publishes them.

Materials may be published directly by a school or centrally by its district or governing organization. A district-wide curriculum may apply to multiple schools, while another document may be specific to an individual school or program. These distinctions should be preserved.

### Intended agent capabilities

The agent should be capable of:

- Locating official institutional websites and relevant online sources.
- Navigating different website structures and identifying relevant materials.
- Retrieving information published in a variety of formats, including webpages, PDFs, office documents, and scanned materials.
- Determining whether a retrieved item is relevant to the archival objective.
- Preserving the content in a consistent, machine-readable form without unnecessarily discarding information.
- Retaining the original source material where possible, along with enough provenance to establish which institution, source, and time period it belongs to.
- Distinguishing between missing, inaccessible, ambiguous, and successfully archived materials rather than inventing information or treating every unsuccessful search as evidence that no curriculum exists.

The agent should handle a variety of institutions and publication formats without requiring a custom implementation for every individual website.

## Archival principles

- **Fidelity:** Preserve original source material and avoid silently losing meaningful text, tables, images, or document structure during conversion.
- **Standardization:** Organize archived information consistently so that documents can be searched, compared, and processed across institutions.
- **Provenance:** Retain source URLs, institutional associations, retrieval dates, and publication or academic years when available.
- **Historical continuity:** Retain distinct historical versions and account for school closures, renamings, reorganizations, and shared district materials.
- **Durability:** Keep the archive readable, verifiable, and understandable for decades, without depending on a particular vendor, tool, or model.
- **Efficiency:** Prioritize valuable material and avoid unnecessary storage, duplicate content, and computational expense, but not at the cost of completeness or correctness.
- **Responsible collection:** Focus on public institutional materials, respect applicable access and usage restrictions, and avoid collecting private student records or other sensitive personal information.

## MVP success criteria

The MVP should demonstrate that the agent can:

1. Given a school or district, discover and retrieve relevant curriculum or course-plan materials without being provided their exact document URLs.
2. Operate across a representative variety of public and private schools, grade levels, and website designs.
3. Process both straightforward and more difficult document formats while retaining enough information to reconstruct or verify the source.
4. Produce consistently organized, searchable archival records with traceable sources.
5. Report what was found, what was not found, and any collection or extraction limitations.
6. Demonstrate a repeatable approach that can be expanded to many more schools without relying on extensive manual intervention.
7. Revisit an institution and correctly record what is new, changed, unchanged, or no longer available, without overwriting earlier versions.

Nationwide completeness, minimal cost per institution, a public-facing search interface, and expansion into other archival domains are not prerequisites for the first MVP. The initial goal is to establish a reliable foundation for collecting and preserving educational materials at scale.

## Implementation philosophy

This document defines the desired outcome rather than prescribing an implementation. The choice of programming languages, agent frameworks, models, scraping tools, file formats, databases, and storage infrastructure should be driven by experimentation and the needs of the project.

The MVP should remain narrowly focused on educational curricula and course plans, while avoiding unnecessary design decisions that would prevent the approach from being adapted to other categories of archival material in the future.
