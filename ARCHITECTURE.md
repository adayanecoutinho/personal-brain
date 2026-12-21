# Architecture

This document explains how Personal Brain is built and why. Each decision links to its ADR in [docs/adr](docs/adr/).

## Goals and constraints

- **Trust over reach.** For health records, a sourced "I don't know" beats a fluent guess. Every answer must be verifiable.
- **Single user, self-hosted.** One person, one server. No multi-tenancy, no SaaS.
- **Works with the computer off.** The phone must be able to query the memory; no laptop in the loop.
- **Small operational surface.** It runs next to other services on a small VPS, under an existing backup and monitoring setup. No extra database server.
- **Public code, private data.** The repository is a portfolio piece; the data is not ([ADR 009](docs/adr/009-public-code-private-data.md)).

## Components

```mermaid
flowchart TB
    subgraph data[Private data repository on the server]
        MD[records/&lt;domain&gt;/**/*.md<br/>YAML front matter + Markdown body]
        ATT[attachments/<br/>original PDFs and photos]
    end

    subgraph app[personal-brain]
        REC[records.py<br/>parse + validate]
        IDX[index.py<br/>build FTS5, atomic swap]
        Q[search.py<br/>read-only queries]
        SRV[server.py<br/>MCP tools]
        SEM[semantic.py<br/>multilingual-e5-small<br/>only with --semantic on]
    end

    DB[(index.db<br/>SQLite FTS5<br/>+ records_vec with --semantic on)]
    EMB[(embeddings.db<br/>vector cache)]

    MD --> REC --> IDX --> DB
    DB --> Q --> SRV
    SRV <--> CLIENT[MCP client]
    IDX -. embed new or changed records .-> SEM
    SEM <-.-> EMB
    Q -. embed the query .-> SEM
```

With `--semantic off` (the default) the dotted paths do not exist: no model is loaded and no vector table is built.

| Component | Responsibility | Decision |
|---|---|---|
| Data repository | Source of truth. Every change is a commit: history, audit trail and revert for free. | [ADR 002](docs/adr/002-git-repository-as-source-of-truth.md) |
| `records.py` | Parses Markdown + YAML records and rejects anything invalid before it reaches the index. | [ADR 004](docs/adr/004-markdown-yaml-records.md) |
| `index.py` | Builds a fresh SQLite FTS5 index and swaps it in atomically. | [ADR 003](docs/adr/003-sqlite-fts5-index.md) |
| `search.py` | Read-only queries. User input is tokenized and quoted, so it can never be FTS5 syntax. With `--semantic on`, vector results fill the slots the keyword results leave, above a similarity floor (0.848). | [ADR 003](docs/adr/003-sqlite-fts5-index.md), [ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md) |
| `semantic.py` | Only with `--semantic on` (on `serve`, `build` and `eval`; off by default). Runs `multilingual-e5-small` on CPU from a local directory inside the image, never from the network. The vectors go into a `records_vec` table of `index.db`, swapped in with the text. `embeddings.db`, next to the index, caches them by record sha256, so a rebuild embeds only new or changed records. Both are derived: outside git and the backup, and recreated from the records. | [ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md) |
| `server.py` | Exposes `search` and `read_entry` over MCP; with `--writable`, also `add_entry`, `confirm_entry`, `create_upload_link` and `create_download_link`. A refusal is a result with `isError: true` and the text `{"error": "<code>"}`. | [ADR 001](docs/adr/001-python-and-official-mcp-sdk.md), [ADR 006](docs/adr/006-read-only-tools-first.md), [ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md) |
| `writes.py`, `gitrepo.py`, `refresh.py` | Builds and commits records, one writer at a time; keeps each index in step with HEAD. | [ADR 017](docs/adr/017-writes-from-chat.md) |
| `uploads.py`, `attachment_routes.py`, `migrate.py` | One-time upload and download links for originals; one-time migration of Obsidian links. | [ADR 018](docs/adr/018-attachments.md) |

## Record model

The first folder of a record's path is its **domain** (`health`, `training`, `studies`). Each domain declares its own event types, and every caller has a scope: the set of domains it may read ([ADR 011](docs/adr/011-domains-and-scopes.md)).

```yaml
# records/health/prescriptions/2026-03-12-moisturizer.md
---
id: rx-2026-03-12-moisturizer     # stable, opaque, unique
event_type: prescription          # health: encounter | exam | prescription | medication_use | follow_up
date: 2026-03-12                  # YYYY, YYYY-MM or YYYY-MM-DD: precision is preserved
review_status: confirmed          # pending | confirmed
title: "Prescription: fragrance-free moisturizer"
---
Free Markdown body.
```

Two rules carry most of the domain safety:

1. **`review_status`.** Data written by an AI enters as `pending`. Only the owner moves it to `confirmed` ([ADR 005](docs/adr/005-pending-before-confirmed.md)).
2. **`prescription` vs `medication_use`.** Being prescribed something is not evidence of taking it. They are separate records linked by id.

## Flows

### Query (phases 1–3)

```mermaid
sequenceDiagram
    participant U as Owner
    participant C as MCP client
    participant S as personal-brain
    participant I as index.db
    U->>C: "When was my last blood test?"
    C->>S: search("blood test")
    S->>I: FTS5 MATCH (read-only connection)
    I-->>S: rows ranked by bm25
    S-->>C: id, date, review_status, snippet, source, sha256
    C->>S: read_entry("exam-2026-04-02-blood")
    S-->>C: full record
    C-->>U: Answer citing the source; pending records flagged as unconfirmed
```

### Rebuild

A rebuild loads and validates every record first. If any record is invalid, nothing is written and the current index keeps serving. On success, the new index is written to a temporary file and moved over the old one with `os.replace`, which is atomic on the same filesystem.

### Capture (phase 4)

```mermaid
sequenceDiagram
    participant U as Owner
    participant C as MCP client
    participant S as brain-public (--writable)
    participant R as data repository
    U->>C: Photo of a prescription
    C->>S: create_upload_link("health")
    S-->>C: one-time URL + upload_id
    U->>S: Sends the original through the URL (staged in /data/uploads, no commit)
    C->>S: add_entry(fields, attachments=[upload_id])
    S->>R: one commit: record (pending) + original
    U->>C: "Confirm it"
    C->>S: confirm_entry(id)
    S->>R: commit (confirmed)
```

How a write happens ([ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md)):

| Step | Module | Rule |
|---|---|---|
| Validate fields | `writes.py` | Lists of ADR 011, real calendar dates in the three precisions of ADR 004 (an unknown date is refused), one-line title up to 120 characters, body up to 20 KB, one-line `source` up to 200 characters, at most 5 originals |
| Build the file | `writes.py` | The server makes the id (`<date>-<slug>-<4 random>`) and the path (`<domain>/<event type folder>/<id>.md`). The front matter comes from `yaml.safe_dump`; `review_status: pending` is always set by the server; the input `source` is stored as `origin`, because `source` already means the file path in every result. The text must pass `parse_record` and read back the same fields |
| Commit | `gitrepo.py` | A lock file inside the repository's `.git` folder serializes writers. `git` runs with fixed arguments, no shell, no global or system config, no hooks, author `Personal Brain <brain@localhost>`, message `add <id>` or `confirm <id>`. A failed commit removes the new files and restores a confirmed file |
| Index | `refresh.py` | The writer rebuilds its index after each commit. Both services compare HEAD with the indexed HEAD at most every 30 seconds, on the next tool call, and rebuild when it moved |
| Originals | `uploads.py`, `attachment_routes.py` | Link tokens stored as HMAC digests in `/data/uploads/uploads.db` (not in `auth.db`). The multipart body is parsed as it streams into the uploads volume. Type from the first bytes, 15 MB limit enforced while reading, 200 MB staging cap, 5 open links per user, server-made file names, claim within 30 minutes, hourly purge of files unclaimed after 30 minutes (a failed purge logs `uploads.purge_failed`), a body without its closing boundary is refused. Symlinks and paths that resolve outside `<domain>/attachments` are refused |
| Logs | `events.py` | `entry.*` and `attachment.*` events in the auth format. Because the id contains the date and a slug of the title, the line carries `ref=<16 hex of HMAC-SHA256(TOKEN_PEPPER, "log-ref:" + id)>` instead of the id. A plain hash could be guessed. Unexpected errors become `internal_error`, with no message or traceback |

## Security and privacy

| Threat | Mitigation |
|---|---|
| Unauthenticated access to health data | No public exposure before OAuth. Until then, access only through an SSH tunnel or a private network ([ADR 008](docs/adr/008-tunnel-before-oauth.md)). |
| A web page in the owner's browser calling the MCP endpoint (DNS rebinding) | Every HTTP mode checks `Host` and `Origin` on `/mcp`, whatever the bind address: the public mode accepts only the host and origin of `--public-url`, the plain HTTP mode only loopback (or `BRAIN_MCP_ALLOWED_HOSTS`), and the gateway mode only `BRAIN_MCP_ALLOWED_HOSTS` with no origin. A wrong `Origin` gets 403, a wrong `Host` 421. |
| Sensitive terms leaking through logs or URLs | No logging of queries or record content. MCP tool arguments travel in the request body, never in a URL ([ADR 007](docs/adr/007-no-content-in-logs.md)). |
| Query injection into FTS5 | Every user token is quoted; operators in input are treated as text. Covered by tests. |
| Accidental writes through the query path | The query layer opens SQLite in read-only mode. Covered by tests. |
| A client reading another domain's data (for example a training coach reading health records) | Per-caller domain scope enforced in SQL; out-of-scope records look exactly like missing ones ([ADR 011](docs/adr/011-domains-and-scopes.md)). |
| AI hallucinations stored as facts | `pending` status, flagged in every result and in tool descriptions ([ADR 005](docs/adr/005-pending-before-confirmed.md)). |
| Prompt injection turning into a write | Separate write scopes, unchecked by default; `confirm_entry` annotated destructive so clients ask on every call; tool descriptions; every write is a commit that `git revert` undoes ([ADR 017](docs/adr/017-writes-from-chat.md)). |
| Malformed input breaking a record or escaping the folder | The server builds the path and the YAML; input never reaches the path; files are created exclusively ([ADR 017](docs/adr/017-writes-from-chat.md)). |
| Data loss | Git history plus an encrypted off-site backup. A restore drill must pass before real data is migrated. |
| Real data reaching the public repository | Real data never lives here; `.gitignore` blocks data files and CI runs a secret scan on every push ([ADR 009](docs/adr/009-public-code-private-data.md)). |

A known trade-off: when an MCP client uses a record to answer, the retrieved text is sent to that client's model provider. This is accepted by the owner and is the reason the service returns snippets and single records, never bulk exports.

## Evaluation

A fixed set of cases, each with its expected records, runs through `search` on every push ([ADR 013](docs/adr/013-evaluation.md)). It checks:

- retrieval (all expected records in the top 5);
- review status of pending data;
- forbidden event types (a prescription must not show up as use);
- empty answers when nothing exists;
- scope violations, on every case.

The real question set stays on the server; a fictional twin runs in CI. Paraphrase cases are measured but don't gate: they show where keyword search stops.

Hybrid search ([ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md)) is on for `brain-gateway` since 2026-12-21, because it raised the private eval without breaking the rest. Overall hits went from 50% to 79% and MRR from 0.446 to 0.704. Portuguese paraphrases went from 0 of 11 to 8 of 11. Exact-term cases kept their positions, since keyword results always come first.
