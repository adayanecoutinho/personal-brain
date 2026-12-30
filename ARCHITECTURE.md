# Architecture

This document explains how Personal Brain is built and why. Each decision links to its ADR in [docs/adr](docs/adr/).

## Goals and constraints

- **Trust over reach.** In health, an invented answer is worse than no answer: a misread dose presented as fact can hurt someone. Every answer must cite the exact record and file it came from, and say when that record is an unreviewed transcription.
- **Single user, self-hosted.** One person, one server. No multi-tenancy, no SaaS.
- **Works with the computer off, from any assistant.** From the phone: "what did the dermatologist prescribe in March, and did I ever do the blood test she asked for?" No laptop in the loop.
- **No third-party app holds the records.** They live on the owner's server. The only stored copy that leaves it is an encrypted backup.
- **Small operational surface.** It runs next to other services on a small VPS, under an existing backup and monitoring setup. No extra database server.
- **Public code, private data.** The repository is a portfolio piece; the data is not ([ADR 009](docs/adr/009-public-code-private-data.md)).

## Context

Thick arrows show the only way in for an MCP client: one connector in the assistant, through [mcp-gateway](https://github.com/adayanecoutinho/mcp-gateway), a separate project that puts one login in front of several MCP servers.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Context diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "15px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 100
    curve: basis
    nodeSpacing: 20
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Context
  accDescr: The owner asks through an MCP client. Calls reach Personal Brain only through mcp-gateway. GitHub only confirms identity, for mcp-gateway. The owner sends and opens originals through links that expire. A scheduled copy of the records goes to an off-site backup.
  owner(["<b>Owner</b><br/>the only user"]):::ext
  client["<b>MCP client</b><br/>Claude, phone and desktop"]:::ext
  gateway["<b>mcp-gateway</b><br/>one connector,<br/>several backends"]:::ext
  brain["<b>Personal Brain</b><br/>search, read<br/>and add<br/>sourced records"]:::core
  github["<b>GitHub</b><br/>login only"]:::ext
  backup[("<b>Off-site backup</b><br/>encrypted, restic")]:::store

  owner == "asks, confirms" ==> client
  client == "MCP,<br/>HTTPS + OAuth" ==> gateway
  gateway == "MCP, HTTP +<br/>signed assertion" ==> brain
  gateway -. "checks identity" .-> github
  owner -- "originals,<br/>HTTPS links<br/>that expire" --> brain
  brain -- "scheduled copy<br/>of the records" --> backup

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#ecfdf5,stroke:#047857,stroke-width:1.5px,color:#064e3b
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
```

</div>

## Services

One service runs in production, `brain-gateway`. The same image has two other modes, which are not in production.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Services diagram">

```mermaid
---
config:
  theme: base
  themeVariables:
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    edgeLabelBackground: "#ffffff"
---
flowchart TB
  accTitle: Services
  accDescr: MCP clients reach mcp-gateway, which calls brain-gateway. brain-gateway queries its search index, commits to one Git data repository and stages uploads. The owner's browser opens the file links. The repository is copied to an off-site backup.
  client["<b>MCP client</b><br/>phone, desktop, web"]:::ext
  browser["<b>Owner's browser</b><br/>opens the file links"]:::ext
  gateway["<b>mcp-gateway</b><br/>separate service"]:::ext
  github["<b>GitHub</b><br/>login only"]:::ext

  subgraph sys["Personal Brain"]
    gwb["<b>brain-gateway</b><br/>Python, signed identity, writes,<br/>hybrid search"]:::sec
    up[("<b>Uploads</b><br/>staged originals<br/>and uploads.db")]:::store
    idx[("<b>Search index</b><br/>SQLite FTS5,<br/>vectors and<br/>embeddings.db")]:::store
    repo[("<b>Data repository</b><br/>Git: Markdown, YAML, originals")]:::store
  end

  backup[("<b>Off-site backup</b><br/>encrypted, restic")]:::store

  client == "MCP over HTTPS + OAuth" ==> gateway
  gateway == "HTTP + X-Gateway-Assertion" ==> gwb
  gateway -. "identity" .-> github
  browser -- "/upload/ and /download/" --> gwb
  gwb --> up
  gwb == "query" ==> idx
  gwb == "one commit per write" ==> repo
  repo -. "rebuilt from the records" .-> idx
  repo -- "scheduled copy" --> backup

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#ecfdf5,stroke:#047857,stroke-width:1.5px,color:#064e3b
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
  style sys fill:#fffbeb,stroke:#b45309,stroke-width:1.5px,stroke-dasharray:6 4,color:#78350f
```

</div>

| Mode | In production | Who can reach it | Tools |
|---|---|---|---|
| `serve --gateway` | Yes, as `brain-gateway` | Only mcp-gateway, on an internal network, with a signed assertion per call ([ADR 021](docs/adr/021-gateway-backend-mode.md)). Its file links are public and carry their own token, valid for 10 minutes ([ADR 022](docs/adr/022-attachments-through-the-gateway.md)) | Read, write and file tools |
| `serve --auth` | No. It ran as `brain-public` until 27 December 2026 | MCP clients, with this project's own OAuth login ([ADR 015](docs/adr/015-oauth-with-github-login.md)) | Read, write and file tools |
| `serve`, without a login | No. It ran as `brain-private` until 27 December 2026 | Local use, on the same computer | Read tools. Over HTTP, `--writable` starts only on a loopback address |

The read tools are `search`, `read_entry` and `open_items`. The write tools are `add_entry`, `confirm_entry`, `track_items` and `set_item_status`. The file tools are `create_upload_link`, `create_download_link` and `attach_to_entry`. Each process rebuilds its own index at start.

Why the other two services were retired, and how to bring them back, is in [ADR 026](docs/adr/026-retire-brain-public-and-brain-private.md). The code of both modes is still in the repository.

## Components

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Components diagram">

```mermaid
flowchart TB
  accTitle: Components
  accDescr: records.py parses and validates the records, index.py builds index.db, search.py queries it and server.py exposes the tools to the MCP client. With writes on, writes.py and gitrepo.py commit records and originals. With hybrid search on, semantic.py embeds records and queries and keeps a vector cache in embeddings.db.
    subgraph data[Private data repository on the server]
        MD["records in {domain}/{type}/*.md<br/>YAML front matter + Markdown body"]
        ATT["originals in {domain}/attachments/<br/>PDFs and photos"]
    end

    subgraph app[personal-brain]
        REC[records.py<br/>parse + validate]
        IDX[index.py<br/>build FTS5, atomic swap]
        Q[search.py<br/>read-only queries]
        SRV[server.py<br/>MCP tools]
        W[writes.py, gitrepo.py<br/>only with<br/>--writable]
        SEM[semantic.py<br/>multilingual-<br/>e5-small<br/>only with<br/>--semantic on]
    end

    DB[(index.db<br/>SQLite FTS5<br/>+ records_vec with<br/>--semantic on)]
    EMB[(embeddings.db<br/>vector cache)]

    MD --> REC --> IDX --> DB
    DB --> Q --> SRV
    SRV <--> CLIENT[MCP client]
    SRV --> W
    W -- "one commit" --> MD
    W -- "one commit" --> ATT
    IDX -. embed new or changed records .-> SEM
    SEM <-.-> EMB
    Q -. embed the query .-> SEM
```

</div>

With `--semantic off` (the default) the dotted paths do not exist: no model is loaded and no vector table is built.

| Component | Responsibility | Decision |
|---|---|---|
| Data repository | Source of truth. Every change is a commit: history, audit trail and revert for free. | [ADR 002](docs/adr/002-git-repository-as-source-of-truth.md) |
| `records.py` | Parses Markdown + YAML records and rejects anything invalid before it reaches the index. | [ADR 004](docs/adr/004-markdown-yaml-records.md) |
| `notice.py` | Writes the notice that says how many records search is missing, within the domains the caller may read. | [ADR 027](docs/adr/027-serve-without-invalid-records.md) |
| `index.py` | Builds a fresh SQLite FTS5 index and swaps it in atomically. | [ADR 003](docs/adr/003-sqlite-fts5-index.md) |
| `search.py` | Read-only queries. User input is tokenized and quoted, so it can never be FTS5 syntax. With `--semantic on`, vector results fill the slots the keyword results leave, above a similarity floor (0.848). | [ADR 003](docs/adr/003-sqlite-fts5-index.md), [ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md) |
| `semantic.py` | Only with `--semantic on` (on `serve`, `build` and `eval`; off by default). Runs `multilingual-e5-small` on CPU from a local directory inside the image, never from the network. The vectors go into a `records_vec` table of `index.db`, swapped in with the text. `embeddings.db`, next to the index, caches them by record sha256, so a rebuild embeds only new or changed records. Both are derived: outside git and the backup, and recreated from the records. | [ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md) |
| `server.py` | Exposes `search`, `read_entry` and `open_items` over MCP; with `--writable`, also the write tools and, with `--uploads`, the file tools. A refusal is a result with `isError: true` and the text `{"error": "<code>"}`. | [ADR 001](docs/adr/001-python-and-official-mcp-sdk.md), [ADR 006](docs/adr/006-read-only-tools-first.md), [ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md) |
| `auth/`, `gateway.py` | The two ways to identify a caller: the assertion signed by mcp-gateway, used in production, or the embedded OAuth server, not in production since 27 December 2026. Both end in the domains the caller may read and write. | [ADR 015](docs/adr/015-oauth-with-github-login.md), [ADR 021](docs/adr/021-gateway-backend-mode.md), [ADR 026](docs/adr/026-retire-brain-public-and-brain-private.md) |
| `writes.py`, `gitrepo.py`, `refresh.py` | Builds and commits records, one writer at a time; keeps each index in step with HEAD. | [ADR 017](docs/adr/017-writes-from-chat.md) |
| `tracking.py`, `byteedit.py` | Checklists of what was done, next to the record they follow; edits that keep every other byte of a file. | [ADR 019](docs/adr/019-attach-to-existing-record.md), [ADR 020](docs/adr/020-tracking-what-was-done.md) |
| `uploads.py`, `attachment_routes.py`, `migrate.py` | Upload links (one file, 10 minutes) and download links (10 minutes) for originals; one-time migration of Obsidian links. | [ADR 018](docs/adr/018-attachments.md) |

### Hybrid search

Off by default, and on in production for `brain-gateway` since 21 December 2026 ([ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md)). The image has the model inside, fetched and checked when it is built, and never downloads it at run time.

- **Keyword results come first,** exactly as with `off`. Vector results only fill the slots that are left (`fill` fusion).
- **A similarity floor** (0.848, `--semantic-floor`) drops weak matches, so a question with no answer still gets none.
- **Scope and filters are applied in SQL** before any vector is scored.
- **Each result says how it matched:** `keyword`, `semantic` or `both`.

What it gains and costs is in [Quality](docs/quality.md).

## Record model

The first folder of a record's path is its **domain** (`health`, `training`, `studies`). Each domain declares its own event types, and every caller has a scope: the set of domains it may read ([ADR 011](docs/adr/011-domains-and-scopes.md)).

```yaml
# records/health/prescriptions/2026-03-12-moisturizer.md
---
id: rx-2026-03-12-moisturizer     # stable, opaque, unique
event_type: prescription          # health: encounter | exam | prescription | medication_use | follow_up | tracking
date: 2026-03-12                  # YYYY, YYYY-MM or YYYY-MM-DD: precision is preserved
review_status: confirmed          # pending | confirmed
title: "Prescription: fragrance-free moisturizer"
---
Free Markdown body.
```

Two rules carry most of the domain safety:

1. **`review_status`.** A record added by an AI enters as `pending`. It moves to `confirmed` only when the owner says so ([ADR 005](docs/adr/005-pending-before-confirmed.md)). A tracking checklist is saved as `confirmed`, because the owner approves its items first ([ADR 020](docs/adr/020-tracking-what-was-done.md)).
2. **`prescription` vs `medication_use`.** Being prescribed something is not evidence of taking it. They are separate records linked by id. What the owner actually did is a checklist next to the record, which never edits the transcription.

A date keeps the precision it was recorded with: `2026-03` never becomes a day.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Data model diagram">

```mermaid
erDiagram
  accTitle: Data model
  accDescr: A record keeps up to five originals and may have one tracking checklist with up to thirty items. Commits create or change records. Each record is rebuilt into one index row, which has a vector when hybrid search is on.
  RECORD ||--o{ ORIGINAL : "keeps, up to 5"
  RECORD ||--o| TRACKING : "is tracked by"
  TRACKING ||--|{ ITEM : "lists, up to 30"
  COMMIT }|--|{ RECORD : "creates or changes"
  RECORD ||--|| INDEX_ROW : "is rebuilt into"
  INDEX_ROW ||--o| VECTOR : "has, with hybrid search on"

  RECORD {
    string id PK "stable, unique"
    string domain "folder: health, training, studies"
    string event_type "declared per domain"
    string date "YYYY, YYYY-MM or YYYY-MM-DD"
    string review_status "pending or confirmed"
    string title
    markdown body
  }
  ORIGINAL {
    string name "PDF, JPEG, PNG or HEIC"
  }
  TRACKING {
    string id PK "also a record, type tracking"
    string tracks FK "the tracked record id"
  }
  ITEM {
    string text
    string kind "medication, exam, referral or other"
    string status "open, done or wont_do"
  }
  COMMIT {
    string message "add, confirm, attach or track, plus the id"
  }
  INDEX_ROW {
    string source "file path"
    string sha256 "of the record file"
  }
  VECTOR {
    blob vector "local model"
  }
```

</div>

Records, originals and checklists live in the Git repository. Index rows and vectors are derived from them.

## Flows

### Query

The path of a question from the phone, through the gateway.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Query sequence diagram">

```mermaid
sequenceDiagram
  accTitle: Query
  accDescr: The client calls the gateway, which signs the call to brain-gateway. The service checks the assertion, then queries the index within the domains the caller may read. When a record matches, the client reads it and answers with its source. When nothing matches or the record is out of scope, the result is empty in the same way.
  autonumber
  participant U as Owner
  participant C as MCP client
  participant G as mcp-gateway
  box Personal Brain
    participant S as brain-gateway<br/>(gateway.py, server.py)
    participant I as index.db<br/>(search.py)
  end

  U->>C: "When was my last blood count?"
  C->>G: brain_search + bearer token
  G->>S: search + X-Gateway-Assertion
  Note over S: signature, audience, age, method and tool, replay,<br/>then the domains this caller may read
  S->>I: query limited to those domains (SQL)
  I-->>S: ranked rows
  alt a record matches
    S-->>C: id, date, review_status, source, sha256 (through the gateway)
    C->>S: read_entry(id) (through the gateway, same checks)
    S-->>C: full record
    C-->>U: answer citing the source<br/>(the client is told to flag pending records)
  else nothing matches, or it is out of scope
    S-->>C: empty result, the same in both cases
    C-->>U: "I have no record of that"
  end
```

</div>

### Rebuild

A rebuild loads and validates every record first. What happens with an invalid one depends on the command ([ADR 027](docs/adr/027-serve-without-invalid-records.md)):

- **`serve`** indexes the valid records and leaves the invalid ones out, together with every record of a repeated id. The index keeps how many were left out, per domain and error code, never a name.
- **`build`** and **`validate`** stay strict: any invalid record is a failure, and `build` does not touch the index.

`serve` keeps the current index in three cases: there are more invalid records than valid ones, a folder cannot be listed, or the rebuild fails for any other reason. It then tries again on a later call, at most once every 30 seconds.

On success, the new index is written to a temporary file and moved over the old one with `os.replace`, which is atomic on the same filesystem.

When search is missing something, the answers that could hide it carry `index_notice`: next to `result` in `search` and `open_items`, and as one more field in the other tools. It says how many records the caller could read are out of search, or that search is out of date, and never which ones. When search is out of date, it also says not to save again a change that was already saved. When the cause is that most records are invalid, it says so, and that waiting does not fix it. When what is missing can be a health or a training record, it also tells the assistant not to say that an activity, a medicine or a food is safe or allowed. Only the domains the caller reads count for that.

A failed rebuild at start leaves `BUILD_FAILED` in the log. The service then keeps serving the previous index (`SERVING_PREVIOUS_INDEX`), or does not start if there is none. While running, the log has one line per change, with codes and counts only: `INDEX_NOTES_SKIPPED` for the records left out, `INDEX_MASS_INVALID` when most are invalid, and `INDEX_REBUILD_FAILED` for any other failure.

### Capture

From the phone, step by step:

1. I photograph a prescription and send it in the chat.
2. The assistant opens a one-time upload link, and I send the original photo through it.
3. The assistant extracts the fields and calls `add_entry`. The record is saved as `pending`, in one Git commit with the photo. A photo that arrives later is added with `attach_to_entry`.
4. I compare the transcription with the photo and say "confirmed". `confirm_entry` flips the status.
5. The assistant proposes a checklist of what the prescription asks for. I approve it, and `track_items` saves it. Weeks later I say "I did the blood test", and only that item changes.
6. Months later, "what is still open?" returns the open items, each with the id of the record it came from.

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Capture sequence diagram">

```mermaid
sequenceDiagram
  accTitle: Capture
  accDescr: The client asks for a one-time link and the owner sends the original through it. add_entry commits the record as pending together with the original. The owner compares the transcription with the photo and confirms, and confirm_entry commits the new status.
  autonumber
  participant U as Owner
  participant C as MCP client
  box Personal Brain
    participant S as brain-gateway<br/>(server.py, writes.py)
    participant R as Data repository<br/>(gitrepo.py)
  end

  Note over C,S: tool calls go through mcp-gateway
  U->>C: photo of a prescription
  C->>S: create_upload_link("health")
  Note over S: write scope and read scope<br/>of the domain, on every write
  S-->>C: one-time link + upload_id
  U->>S: sends the original through the link, straight to the service
  Note over S: staged in the uploads folder, no commit yet
  C->>S: add_entry(fields, attachments=[upload_id])
  S->>R: one commit: record (pending) + original
  Note over S: rebuilds its index after each commit
  S-->>C: id, review_status: pending
  C-->>U: transcription to compare with the photo
  Note over U,C: until the owner confirms, search results<br/>and the full record say pending
  U->>C: "Confirmed"
  C->>S: confirm_entry(id)
  S->>R: one commit: review_status = confirmed
```

</div>

How a write happens ([ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md)):

| Step | Module | Rule |
|---|---|---|
| Validate fields | `writes.py` | Lists of ADR 011, real calendar dates in the three precisions of ADR 004 (an unknown date is refused), one-line title up to 120 characters, body up to 20 KB, one-line `source` up to 200 characters, at most 5 originals |
| Build the file | `writes.py` | The server makes the id (`<date>-<slug>-<4 random>`) and the path (`<domain>/<event type folder>/<id>.md`). The front matter comes from `yaml.safe_dump`; `review_status: pending` is always set by the server; the input `source` is stored as `origin`, because `source` already means the file path in every result. The text must pass `parse_record` and read back the same fields |
| Commit | `gitrepo.py` | A lock file inside the repository's `.git` folder serializes writers. `git` runs with fixed arguments, no shell, no global or system config, no hooks, author `Personal Brain <brain@localhost>`, message `add <id>` or `confirm <id>`. A failed commit removes the new files and restores a confirmed file |
| Index | `refresh.py` | The writer rebuilds its index after each commit. Every running service compares HEAD with the indexed HEAD at most every 30 seconds, on the next tool call, and rebuilds when it moved. Invalid records are left out. A rebuild that fails keeps the previous index, and the answer says that the change is saved but not in search yet |
| Originals | `uploads.py`, `attachment_routes.py` | Link tokens stored as HMAC digests in `/data/uploads/uploads.db` (not in `auth.db`). The multipart body is parsed as it streams into the uploads volume. Type from the first bytes, 15 MB limit enforced while reading, 200 MB staging cap, 5 open links per user, server-made file names, claim within 30 minutes, hourly purge of files unclaimed after 30 minutes (a failed purge logs `uploads.purge_failed`), a body without its closing boundary is refused. Symlinks and paths that resolve outside `<domain>/attachments` are refused |
| Logs | `events.py` | `entry.*` and `attachment.*` events in the auth format. Because the id contains the date and a slug of the title, the line carries `ref=<16 hex of HMAC-SHA256(key, "log-ref:" + id)>` instead of the id. The key is `BRAIN_UPLOADS_PEPPER` on `brain-gateway`, and `TOKEN_PEPPER` in the mode with its own login. A plain hash could be guessed. Unexpected errors become `internal_error`, with no message or traceback |

## Deployment

<div class="diagram not-content" data-pagefind-ignore tabindex="0" role="region" aria-label="Deployment diagram">

```mermaid
---
config:
  theme: base
  fontFamily: "Segoe UI, Arial, sans-serif"
  themeVariables:
    fontFamily: "Segoe UI, Arial, sans-serif"
    fontSize: "14px"
    primaryColor: "#f1f5f9"
    primaryBorderColor: "#334155"
    primaryTextColor: "#0f172a"
    lineColor: "#64748b"
    clusterBkg: "#f8fafc"
    clusterBorder: "#94a3b8"
    edgeLabelBackground: "#ffffff"
  flowchart:
    minNodeWidth: 100
    curve: basis
    nodeSpacing: 8
    rankSpacing: 40
    padding: 10
---
flowchart TB
  accTitle: Deployment
  accDescr: One server. A reverse proxy is the public entry to mcp-gateway and to the file routes of brain-gateway. mcp-gateway reaches brain-gateway on an internal network. brain-gateway writes to the records volume, which is copied to an off-site backup. An external monitor, outside the server, calls the public health endpoint of mcp-gateway every five minutes and sends an e-mail when it does not answer. It does not check brain-gateway.
  net["<b>Internet</b><br/>MCP clients, browser"]:::ext
  monitor["<b>External monitor</b><br/>every 5 minutes,<br/>mcp-gateway only"]:::ext

  subgraph host["One server"]
    proxy["<b>Reverse proxy</b><br/>TLS"]:::sec
    gateway["<b>mcp-gateway</b><br/>separate project"]:::ext
    gwb["<b>brain-gateway</b><br/>own index and uploads volumes"]:::core
    records[("<b>Records volume</b><br/>source of truth")]:::store
  end

  backup[("<b>Off-site backup</b><br/>encrypted, restic")]:::store

  net == "HTTPS" ==> proxy
  proxy == "/mcp, OAuth" ==> gateway
  gateway == "internal network,<br/>signed assertion" ==> gwb
  proxy -- "/upload/ and<br/>/download/<br/>only" --> gwb
  monitor -- "public health<br/>endpoint" --> proxy
  gwb == "read-write" ==> records
  records -- "scheduled" --> backup

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#ecfdf5,stroke:#047857,stroke-width:1.5px,color:#064e3b
  classDef sec fill:#fff1f2,stroke:#be123c,stroke-width:1.5px,color:#4c0519
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
  style host fill:#fffbeb,stroke:#b45309,stroke-width:1.5px,stroke-dasharray:6 4,color:#78350f
```

</div>

- **One reverse proxy is the only public entry.** No container publishes a port to the internet.
- **`/mcp` of `brain-gateway` is never routed.** The proxy sends it only the file routes.
- **Indexes are never backed up.** They are rebuilt from the records volume, which is.
- **Only `brain-gateway` writes to the repository.** A lock file in its `.git` folder serializes writers. If a second writable service is added, it must run on the same host.
- **There is no second search path.** If `mcp-gateway` or `brain-gateway` fails, the Brain cannot be searched from the phone or from the computer until it is back. The files can still be read through a read-only SFTP view while the server is up ([ADR 026](docs/adr/026-retire-brain-public-and-brain-private.md#consequences)).
- **The only uptime check runs outside the server.** An external monitor calls the public health endpoint of `mcp-gateway` every 5 minutes, so it covers an outage of the whole server. It was tested on 23 December 2026 with an outage and a recovery, and both e-mails arrived. It does not detect a stopped Brain behind `mcp-gateway` or a login problem.

The example layout is in [docker-compose.example.yml](docker-compose.example.yml). The two modes that are not in production have their own files: [docker-compose.oauth.example.yml](docker-compose.oauth.example.yml) and [docker-compose.private.example.yml](docker-compose.private.example.yml).

## Security and privacy

| Threat | Mitigation |
|---|---|
| Unauthenticated access to health data | No public exposure before OAuth. Before that, access was only through an SSH tunnel ([ADR 008](docs/adr/008-tunnel-before-oauth.md)). |
| A web page in the owner's browser calling the MCP endpoint (DNS rebinding) | Every HTTP mode checks `Host` and `Origin` on `/mcp`, whatever the bind address: the public mode accepts only the host and origin of `--public-url`, the plain HTTP mode only loopback (or `BRAIN_MCP_ALLOWED_HOSTS`), and the gateway mode only `BRAIN_MCP_ALLOWED_HOSTS` with no origin. A wrong `Origin` gets 403, a wrong `Host` 421. |
| Sensitive terms leaking through logs or URLs | No logging of queries or record content. MCP tool arguments travel in the request body, never in a URL ([ADR 007](docs/adr/007-no-content-in-logs.md)). |
| Query injection into FTS5 | Every user token is quoted; operators in input are treated as text. Covered by tests. |
| Accidental writes through the query path | The query layer opens SQLite in read-only mode. Covered by tests. |
| A client reading another domain's data (for example a training coach reading health records) | Per-caller domain scope enforced in SQL; out-of-scope records look exactly like missing ones ([ADR 011](docs/adr/011-domains-and-scopes.md)). |
| AI hallucinations stored as facts | `pending` status, returned with every search result and full record, and explained in the tool descriptions ([ADR 005](docs/adr/005-pending-before-confirmed.md)). |
| Prompt injection turning into a write | Separate write scopes, unchecked by default; `confirm_entry` annotated destructive so clients ask on every call; tool descriptions; every write is a commit that `git revert` undoes ([ADR 017](docs/adr/017-writes-from-chat.md)). |
| Malformed input breaking a record or escaping the folder | The server builds the path and the YAML; input never reaches the path; files are created exclusively ([ADR 017](docs/adr/017-writes-from-chat.md)). |
| Data loss | Git history plus an encrypted off-site backup. A restore drill passed with the real data ([Quality](docs/quality.md#quality-scenarios)). |
| Real data reaching the public repository | Real data never lives here; `.gitignore` blocks data files and CI runs a secret scan on every push ([ADR 009](docs/adr/009-public-code-private-data.md)). |

A known trade-off: when an MCP client uses a record to answer, the retrieved text is sent to that client's model provider. This is accepted by the owner and is the reason the service returns snippets and single records, never bulk exports.

## Evaluation

Every change to search is measured in CI, against a fictional twin of the real question set. What is checked, the results, the cost and the known limits are in [Quality](docs/quality.md).
