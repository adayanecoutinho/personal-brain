# 025. A documentation site with Starlight on GitHub Pages

- **Status:** Proposed
- **Date:** 2026-12-23
- **Builds on:** [ADR 009](009-public-code-private-data.md) (public code, private data)

## Context

The README had grown into the product page, the evaluation report, the decision summary and the manual at the same time. A reader who wants to know what this is and whether it works had to read all of it. The diagrams had also fallen behind the code: the gateway path of ADR 021 was in none of them.

Three constraints shape the choice:

1. **One copy of each text.** The documentation must stay in Markdown files that read well on GitHub. A second copy for a site would drift.
2. **Not everything in `docs/` belongs on a site.** The runbook and the deploy guides are public, but they are for operating the service.
3. **Nothing to run.** The site must not add a service to the server that holds the records.

## Decision

- **Starlight** (on Astro) builds a static site from `site/`. Dependencies are pinned with a lockfile.
- **The pages are an explicit list** in `site/scripts/sync-content.mjs`: Overview, Demo, Architecture, Key decisions and Quality. The script copies those files into a gitignored folder before each build, because Starlight reads only its own content folder and needs a title in each page. A file that is not on the list is not published.
- **Links are relative in the source files,** so they work on GitHub. The script points a link to a listed page at the site and any other link at GitHub. A link to a missing file fails the build.
- **ADRs stay on GitHub.** The site summarises the main ones and links to them.
- **Technical diagrams are Mermaid,** in the Markdown files, rendered in the browser on the site and by GitHub in the repository. The Overview diagram is an SVG file, with a vertical version for phones.
- **GitHub Pages hosts it.** A workflow builds the site on every pull request and publishes it only from `main`. Only the publishing job can write to Pages.
- **A few numbers are repeated** in the Overview. CI compares the fictional ones with `eval/results.fictional.md`, and every one of them with the Quality page, and fails when they differ.

## Alternatives considered

- **Only the README and the files on GitHub.** Nothing to build. But there is no navigation between pages, no search across them, and the first page has to serve every reader.
- **MkDocs with Material.** It is Python, like the rest of the repository, and does the same job. Starlight was preferred for its defaults (search, light and dark themes, mobile layout) and because its link check and Mermaid support are ready-made plugins. The cost is a Node toolchain in a Python repository.
- **Docusaurus.** Built for versioned documentation of larger projects, and heavier than five pages need.
- **GitHub Wiki.** It is a separate repository, so text and code can't change in the same pull request.
- **Publish the whole `docs/` folder.** No list to maintain, but the operation guides would be on the site, and so would every new file by default.
- **Host it on the project's own server.** It would add a public route to the machine that holds health records, for static pages.

## Consequences

- The README gets shorter: what it is, installation, tools and operation. Each other piece of information lives in one file.
- A new page needs one line in the list and one in the sidebar.
- The repository gains a Node toolchain, used only by `site/`. The service image does not change.
- A Mermaid syntax error does not fail the build. It shows on the page, so a changed diagram has to be opened in a browser.
- Publishing needs GitHub Pages turned on once in the repository settings, by the owner.
- **Reversibility: cheap.** The content stays in Markdown files that GitHub renders. Leaving Starlight means deleting `site/` and its workflow, and changing the link in the README. A move to another generator keeps every page.
