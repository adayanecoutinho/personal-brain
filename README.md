# Personal Brain

**A personal memory MCP server where every answer cites its source.**

My AI assistants (Claude, ChatGPT and others) don't share a trusted memory, and when they answer from my notes they rarely say where the answer came from. Personal Brain is a small, self-hosted service that gives any MCP client read access to my personal records. Every result carries the record id, its source file, a content hash and a review status, so the assistant can cite it and I can verify it.

The first domain is **health records**: consultations, exams, prescriptions, medication use and follow-ups. It's a domain where a wrong or invented answer is worse than no answer. Other domains, such as training methodology, live side by side, and each client only sees the domains it was granted ([ADR 011](docs/adr/011-domains-and-scopes.md)).

[![ci](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml)

> **Status:** early development (phase 1 of 4). This repository contains code and **fictional data only**. Real records live in a private Git repository on my own server and never touch GitHub ([ADR 009](docs/adr/009-public-code-private-data.md)).

## What makes it different

- **Sourced answers.** Every search result returns `source` and `sha256`. The tool description instructs the client to cite them.
- **Pending is not a fact.** Anything an AI extracts (say, from a photo of a prescription) is stored as `pending` until I confirm it. Pending records are flagged on every result ([ADR 005](docs/adr/005-pending-before-confirmed.md)).
- **Prescribed is not taken.** A prescription and the actual medication use are separate records ([ADR 004](docs/adr/004-markdown-yaml-records.md)).
- **No invented dates.** A record dated `2026-03` keeps month precision; nothing fills in a day.
- **Least privilege per client.** Records are grouped by domain (`health`, `training`, ...). A client scoped to `training` never sees health records, not even whether they exist ([ADR 011](docs/adr/011-domains-and-scopes.md)).
- **Read-only first, private by default.** Two read tools only, a read-only database connection, and no record content or query terms in logs ([ADR 006](docs/adr/006-read-only-tools-first.md), [ADR 007](docs/adr/007-no-content-in-logs.md)).

## Architecture

```mermaid
flowchart LR
    subgraph clients[MCP clients]
        CD[Claude Desktop / Code]
        CM[Claude mobile]
        GPT[ChatGPT]
    end

    subgraph server[My server]
        MCP[personal-brain<br/>MCP server]
        IDX[(SQLite FTS5<br/>index)]
        REPO[(Git repository<br/>records as Markdown + YAML)]
        BK[Encrypted off-site<br/>backup]
    end

    CD -- "tunnel (phase 2)" --> MCP
    CM -- "OAuth (phase 3)" --> MCP
    GPT -- "OAuth (phase 3)" --> MCP
    MCP -- "read-only queries" --> IDX
    REPO -- "build (atomic swap)" --> IDX
    REPO -- "restic" --> BK
```

The Git repository is the source of truth. The index is derived: it can be deleted and rebuilt from the records at any time. Details in [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run personal-brain build --records examples/records --db data/index.db
uv run personal-brain search --db data/index.db "moisturizer"
uv run personal-brain validate --records examples/records   # counts per error code; add --show-paths locally
uv run pytest
```

Connect it to Claude Desktop (stdio) by adding to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "personal-brain": {
      "command": "uv",
      "args": ["--directory", "/path/to/personal-brain", "run", "personal-brain", "serve", "--db", "data/index.db"]
    }
  }
}
```

### Run as a container (server deployment)

```sh
docker build -t personal-brain .
docker run -d --name personal-brain -p 127.0.0.1:8000:8000 \
  -v "$PWD/examples/records:/data/records:ro" personal-brain
# MCP endpoint: http://127.0.0.1:8000/mcp  ·  health: http://127.0.0.1:8000/health
```

Records are mounted read-only and the index is rebuilt at start ([ADR 010](docs/adr/010-container-deployment.md)).

### Check that queries never reach the logs

```sh
uv run personal-brain check-logs --url http://127.0.0.1:8000/mcp --logs-command "docker logs personal-brain"
```

It sends random canary terms through `search` and `read_entry`, then fails if any of them appears in the logs. CI runs it against the built image on every push ([ADR 007](docs/adr/007-no-content-in-logs.md)).

## Evaluation

Retrieval is measured on every push against a fictional twin of the private evaluation set ([ADR 013](docs/adr/013-evaluation.md)). The same command runs on the server against real records; that set and its results stay private.

```sh
uv run personal-brain eval --cases eval/cases.fictional.yaml --records examples/records
```

Current results ([eval/results.fictional.md](eval/results.fictional.md)):

| Category | Passed | Counts toward pass/fail |
|---|---|---|
| encounters | 4/4 | yes |
| prescription vs use | 3/3 | yes |
| exams | 3/3 | yes |
| pending data | 2/2 | yes |
| no answer | 2/2 | yes |
| scope (least privilege) | 4/4 | yes |
| word variants (prefix) | 2/2 | yes |
| timeline (period filter) | 3/3 | yes |
| writes (added, then searched) | 4/4 | yes |
| tracking (checklists, ADR 020) | 4/4 | yes |
| paraphrases | 0/3 | no, informational |

**31/31 gating cases, 0 scope violations, MRR 0.981.** The write cases add fictional records (two with a fictional original) through the real writer, on a temporary copy, and check that search keeps them `pending` and reports the original. The tracking cases create a fictional checklist, list what is still open, and check that `review_status` does not change when items are marked done. Paraphrases that are true synonyms ("stomach doctor" for gastroenterology) still fail: that is the measured limit of keyword search, and the evidence any move to semantic search has to beat.

## Tools

| Tool | Purpose | Returns |
|---|---|---|
| `open_items(before=None)` | List every open checklist item, oldest record first; optional `before` keeps records older than that date. `open` means not done yet, not `pending` | tracked record `id`, `title`, `date`, `position`, `text`, `kind` |
| `search(query, limit=5, domain=None, date_from=None, date_to=None, review_status=None, event_type=None)` | Full-text search within the caller's scope (exact words first, then word variants by prefix), optionally narrowed by domain, period, review status or event type. Tracking checklists are left out unless `event_type` is `tracking` ([ADR 014](docs/adr/014-prefix-matching-and-filters.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). `pending` means the transcription has not been reviewed, not that a checklist item is still open | `id`, `domain`, `event_type`, `date`, `review_status`, `title`, `snippet`, `source`, `sha256` |
| `read_entry(id)` | Read one full record | All fields plus `body`, `attachments` (name, type and size of each original) and, when the record has one, `origin` (where the text came from; `source` stays the file path). A record with a checklist also returns a `tracking` summary (counts of `open`, `done` and `wont_do` items) |

Search results also carry `has_original`. `open_items` lists checklist items that are still open ([ADR 020](docs/adr/020-tracking-what-was-done.md)). With `serve --writable` (only on `brain-public`), seven more tools ([ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md), [ADR 019](docs/adr/019-attach-to-existing-record.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). There is no edit, delete or general list tool.

| Tool | Purpose | Needs |
|---|---|---|
| `add_entry(domain, event_type, date, title, body, source, attachments=None)` | Adds one record, always `pending`, in one commit with its originals | read and write scope of the domain |
| `attach_to_entry(id, attachments)` | Adds 1 to 5 originals (`upload_id` values) to a record that already exists, in one commit; at most 5 in total; `review_status` does not change | read and write scope of the domain |
| `confirm_entry(id)` | Moves one record from `pending` to `confirmed` (only when the owner explicitly confirms it) | read and write scope |
| `track_items(id, items, status="open", date=None)` | Creates or extends the checklist of a `prescription`, `exam`, `encounter` or `follow_up`; a second call appends; saved as `confirmed` | read and write scope of the domain |
| `set_item_status(id, items, status, date=None, note=None)` | Changes the state of checklist items by 1-based position; only those lines change | read and write scope of the domain |
| `create_upload_link(domain)` | One-time link (10 minutes, one file) to send an original from the phone | read and write scope |
| `create_download_link(id, name)` | Link (10 minutes) that opens one original; the model never gets the bytes | read scope |

## Roadmap

| Phase | Scope | Exit criterion |
|---|---|---|
| 1 | Record format, index, read tools, tests, CI; data repository and off-site backup on the server, restore proven | Restore from off-site backup in an isolated environment passes before any real data is migrated |
| 2 | Read access from Claude Desktop through a tunnel; evaluation with a fixed question set | A real question is answered citing the right record; evaluation results published (fictional set) |
| 3 | OAuth (GitHub login, single user) and mobile clients | A question asked on the phone, with no computer on, returns a sourced answer; no token, no access |
| 4 | Capture: add records from chat as `pending`, confirm from chat, upload the original photo through a one-time link | A photographed prescription becomes a pending record with its evidence; it is never shown as fact before confirmation |

## Operations

Alerts, login problems, rollback and restore are in the [runbook](docs/runbook.md). The public-access setup is in [docs/deploy-oauth.md](docs/deploy-oauth.md).

## Decisions

All architectural decisions are recorded as ADRs in [docs/adr](docs/adr/).

## Credits

Inspired by [YudiG12/second-brain-mcp](https://github.com/YudiG12/second-brain-mcp) (MIT). This project takes a different direction: sourced answers over sensitive records, self-hosted, with human confirmation before anything becomes a fact.

## License

[MIT](LICENSE)
