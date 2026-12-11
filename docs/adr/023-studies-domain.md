# 023. A studies domain for study notes

- **Status:** Accepted
- **Date:** 2026-12-11
- **Amends:** [ADR 011](011-domains-and-scopes.md) (a third domain), [ADR 020](020-tracking-what-was-done.md) (a trackable type outside health)
- **Builds on:** [ADR 004](004-markdown-yaml-records.md) (Markdown with YAML front matter), [ADR 017](017-writes-from-chat.md) (writes and write scopes), [ADR 018](018-attachments.md) (attachments), [ADR 021](021-gateway-backend-mode.md) (gateway backend mode), [ADR 022](022-attachments-through-the-gateway.md) (attachments through the gateway)

## Context

I study from videos, PDFs and online courses. The notes I take end up scattered, and I can't ask an assistant "what did that lesson say about retries?" or "which exercises from that course did I never do?".

A separate agent, "Estudos e Conhecimento", already helps me study. It should write one note per video, PDF or lesson, and an index per course, into the Brain. It reaches the Brain through the MCP gateway (ADR 021). It has no reason to read my health records or my training rules, and it must not be able to.

## Decision

### 1. The `studies` domain

- **A third domain, `studies`.** Records live in `studies/<type folder>/<id>.md`, like every other domain (ADR 011).
- **Event types:**

  | Type | Folder | What it is |
  |---|---|---|
  | `source` | `studies/sources/` | one note per video, PDF, article or lesson |
  | `course` | `studies/courses/` | the index of a course: its parts, in order, and what is left |
  | `tracking` | `studies/tracking/` | the checklist of a `source`, created only by `track_items` (ADR 020) |

- **Attachments** of a studies record go to `studies/attachments/`, as in every domain (ADR 018). Through the gateway they use the three attachment tools of ADR 022, gated by the studies scopes like any other domain.

### 2. No new front matter field

- **The material URL goes in `source`.** `add_entry` stores it as `origin` (ADR 017). The limit stays 200 characters. A longer URL is refused with `invalid_source`, never cut: the agent shortens it (for example without tracking parameters) or puts the full URL in the body.
- **Author, duration and study method go in the body.** They are free text for the reader, not filters. A field that no query uses would only be one more thing to validate.
- **The id is made by the server** (`<date>-<slug>-<4 random>`), and the record enters as `pending`. The agent writes from a video or a PDF, not from something I said, so the review step of ADR 005 matters here too: a pending note is the agent's summary until I confirm it.
- **The date** is the day I studied the material, at the precision I give. The agent never invents it.

### 3. Tracking

- **`source` is trackable.** A lesson often ends with "what to practise". With `track_items`, that list becomes open items, and `open_items` answers "which exercises did I never do?". The checklist goes to `studies/tracking/<id>.md`.
- **Items use the kind `other`.** The kinds of ADR 020 (`medication`, `exam`, `referral`, `other`) stay as they are. A new kind would change the checklist format and its parser for a label that adds nothing to the text of the item.
- **`course` is not trackable.** A course index is a table of contents. What is left of a course is the set of open items of its sources, or the list in the index body. Two checklists for the same exercises would drift apart.
- The rule of ADR 020 holds: the agent proposes the items and waits for my approval before it calls `track_items`.

### 4. Scopes

- **`brain:studies:read` and `brain:studies:write`.** They come from the domain list, like the others. Write needs read (ADR 017).
- **The OAuth consent page** of `brain-public` lists them like the other domains: "studies: ler" and "studies: gravar (exige ler)", unchecked.
- **Domain isolation needs no new code.** Every tool already filters by the domains of the caller's scopes, inside SQL for reads and before any file is written (ADR 011, ADR 017). A token with only studies scopes:
  - gets `not_found` from `read_entry`, `confirm_entry`, `track_items` and `set_item_status` on a health or training record, the same answer as for a missing one;
  - gets nothing from `search` and `open_items` in health or training;
  - gets `insufficient_scope` from `add_entry` in health or training.

  The same holds the other way round, and the deployment's `--domains` still caps every token. `tests/test_studies.py` covers each case, through the gateway app, with a positive control for each refusal.

### 5. The gateway client

- **A separate gateway client for the agent "Estudos e Conhecimento".** It is granted `brain:studies:read` and `brain:studies:write` only. It must never get `brain:health:*`, `brain:training:*` or a scope of another backend.
- **No client code in the Brain.** The gateway signs the token's scopes into the assertion (ADR 021). The Brain reads them from there and gates each call by domain.
- **The gateway exposes the existing tools.** No tool is added. For each `brain_*` tool, the gateway's per-tool scopes must accept the studies scopes:
  - read tools (`brain_search`, `brain_read_entry`, `brain_open_items`): any `brain:<domain>:read`, now including `brain:studies:read`;
  - write tools (`brain_add_entry`, `brain_confirm_entry`, `brain_track_items`, `brain_set_item_status`): any `brain:<domain>:write`, now including `brain:studies:write`;
  - attachment tools (ADR 022): `brain_create_upload_link` and `brain_attach_to_entry` with any `brain:<domain>:write`, and `brain_create_download_link` with any `brain:<domain>:read`, now including the studies scopes.

  On every call the gateway still forwards every `brain:` scope of the token (ADR 021). The Brain checks them again.
- **Writes through the gateway need `brain-gateway` with `--writable`.** The agent writes, so this domain is the first one that needs gateway writes in production. The steps are in [deploy-gateway.md](../deploy-gateway.md#8-the-studies-domain-and-attachments-together-adr-022-and-adr-023).

## Alternatives considered

- **A separate Brain for study notes.** Strong isolation, but a second repository, index and deployment for one person. Scopes already give the isolation, and one Brain lets me ask one assistant across what I am allowed to read.
- **Front matter fields for URL, author, duration and method.** Rejected: `origin` already holds where the text came from, and the others are not filters. They can become fields later if a query needs them.
- **Make `course` trackable too.** Rejected for now (section 3). If a course needs its own checklist later, it is one entry in `TRACKABLE_TYPES` and a new ADR.
- **A new item kind, `practice`.** Rejected for now (section 3).
- **Give the agent the existing gateway client.** That client can read health and training. A separate client keeps the agent at least privilege.

## Consequences

- `DOMAIN_EVENT_TYPES`, `EVENT_TYPE_FOLDERS` and `TRACKABLE_TYPES` gain the studies types. Scopes, the consent page, the OAuth `scopes_supported` list, `--domains` and the eval derive from the domain list and change without code.
- `auth create-client` without `--max-scopes` now includes `brain:studies:read`. An existing `brain-public` client keeps its stored scopes; to use studies from that connector, add them with `auth set-scopes`.
- A deployment that runs with `--domains` must add `studies` to serve it. Without it, a studies token sees and writes nothing there.
- The health and training behaviour does not change. Their types, folders and tests are as before.
- There is no fictional studies record in `examples/records/` yet, and no studies eval case. The tests create their own studies records.
