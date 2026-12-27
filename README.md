# Personal Brain

**A self-hosted MCP server that gives AI assistants a sourced, verifiable memory of my health records.**

[![ci](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml)

> **Status:** in personal use since November 2026, from the phone and the desktop. This repository holds the code and **fictional data only**. Real records live in a private Git repository on my own server and never touch GitHub ([ADR 009](docs/adr/009-public-code-private-data.md)).

A small Python service that speaks the [Model Context Protocol](https://modelcontextprotocol.io). Claude and other MCP clients can search and read my records and, with my approval in the conversation, add new ones. Search results and full records carry their source and review status, and what an AI transcribes stays `pending` until I confirm it.

<img src="docs/assets/overview.svg" width="720" alt="I ask from my phone: what did the dermatologist prescribe in March? The AI assistant searches Personal Brain, which checks access, looks up my records (Markdown files in Git, plus a search index, on my own server) and labels what is unreviewed. Records with source and status, or nothing, go back to the assistant, which returns a sourced answer.">

## Documentation

The site is [adayanecoutinho.github.io/personal-brain](https://adayanecoutinho.github.io/personal-brain/). It is built from these files:

| Page | What it answers |
|---|---|
| [Overview](docs/overview.md) | What it is, the problem it solves and whether it works |
| [Demo](docs/demo.md) | What using it looks like, and what happens when there is no answer |
| [Architecture](ARCHITECTURE.md) | How the parts fit, the path of each call and where the data lives |
| [Key decisions](docs/decisions.md) | Why it is built this way, what was rejected and what it cost |
| [Quality](docs/quality.md) | How it is measured, what it costs and what is not measured |

Every architectural decision is recorded as an ADR in [docs/adr](docs/adr/README.md).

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

### Run as a container

```sh
docker build -t personal-brain .
docker run -d --name personal-brain -p 127.0.0.1:8000:8000 \
  -v "$PWD/examples/records:/data/records:ro" personal-brain
# MCP endpoint: http://127.0.0.1:8000/mcp  ·  health: http://127.0.0.1:8000/health
```

This mode has no login. It is for local use and is not in production, so keep the port on `127.0.0.1`. Records are mounted read-only and the index is rebuilt at start ([ADR 010](docs/adr/010-container-deployment.md)).

The container listens on `0.0.0.0`, but `/mcp` still accepts only a loopback `Host` (`127.0.0.1`, `localhost` or `[::1]`, any port, so an SSH tunnel works) and a loopback `Origin`. To reach it by another name, list the exact `host:port` values in `BRAIN_MCP_ALLOWED_HOSTS` (comma-separated); the list replaces the loopback default.

### Check that queries never reach the logs

```sh
uv run personal-brain check-logs --url http://127.0.0.1:8000/mcp --logs-command "docker logs personal-brain"
```

It sends random canary terms through `search` and `read_entry`, then fails if any of them appears in the logs. CI runs it against the built image on every push ([ADR 007](docs/adr/007-no-content-in-logs.md)).

### Run the evaluation

The retrieval evaluation and the answer evaluation run in CI on the fictional records. What they check and the results are in [Quality](docs/quality.md).

```sh
uv run personal-brain eval --cases eval/cases.fictional.yaml --records examples/records
uv run personal-brain answer-eval --answers eval/answers.fictional.yaml --records examples/records
```

The same evaluation with hybrid search on needs the model files ([ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md)):

```sh
uv sync --extra semantic
uv run python scripts/fetch_model.py models/multilingual-e5-small   # pinned revision, sha256-checked
uv run personal-brain eval --cases eval/cases.fictional.yaml --records examples/records \
  --semantic on --model-dir models/multilingual-e5-small --min-mrr 0.981 --min-paraphrases 2/3
uv run personal-brain answer-eval --answers eval/answers.fictional.yaml --records examples/records \
  --semantic on --model-dir models/multilingual-e5-small
```

### Work on the documentation site

Requires Node 22.23.4 or later. The pages in `site/src/content/docs` are generated, so edit the files in the table above.

```sh
cd site
npm ci
npm run dev
```

## Tools

| Tool | Purpose | Returns |
|---|---|---|
| `open_items(before=None)` | List every open checklist item, oldest record first; optional `before` keeps records older than that date. `open` means not done yet, not `pending` | tracked record `id`, `title`, `date`, `position`, `text`, `kind` |
| `search(query, limit=5, domain=None, date_from=None, date_to=None, review_status=None, event_type=None)` | Full-text search within the caller's scope (exact words first, then word variants by prefix), optionally narrowed by domain, period, review status or event type. Tracking checklists are left out unless `event_type` is `tracking` ([ADR 014](docs/adr/014-prefix-matching-and-filters.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). `pending` means the transcription has not been reviewed, not that a checklist item is still open | `id`, `domain`, `event_type`, `date`, `review_status`, `title`, `snippet`, `source`, `sha256`; with `--semantic on` also `match` (`keyword`, `semantic` or `both`) |
| `read_entry(id)` | Read one full record | All fields plus `body`, `attachments` (name, type and size of each original) and, when the record has one, `origin` (where the text came from; `source` stays the file path). A record with a checklist also returns a `tracking` summary (counts of `open`, `done` and `wont_do` items) |

Search results also carry `has_original`. `open_items` lists checklist items that are still open ([ADR 020](docs/adr/020-tracking-what-was-done.md)). With `serve --writable` (on `brain-gateway` in production), seven more tools ([ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md), [ADR 019](docs/adr/019-attach-to-existing-record.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). There is no edit, delete or general list tool.

| Tool | Purpose | Needs |
|---|---|---|
| `add_entry(domain, event_type, date, title, body, source, attachments=None)` | Adds one record, always `pending`, in one commit with its originals | read and write scope of the domain |
| `attach_to_entry(id, attachments)` | Adds 1 to 5 originals (`upload_id` values) to a record that already exists, in one commit; at most 5 in total; `review_status` does not change | read and write scope of the domain |
| `confirm_entry(id)` | Moves one record from `pending` to `confirmed` (only when the owner explicitly confirms it) | read and write scope |
| `track_items(id, items, status="open", date=None)` | Creates or extends the checklist of a `prescription`, `exam`, `encounter` or `follow_up`, or of a studies `source` ([ADR 023](docs/adr/023-studies-domain.md)); a second call appends; saved as `confirmed` | read and write scope of the domain |
| `set_item_status(id, items, status, date=None, note=None)` | Changes the state of checklist items by 1-based position; only those lines change | read and write scope of the domain |
| `create_upload_link(domain)` | One-time link (10 minutes, one file) to send an original from the phone | read and write scope |
| `create_download_link(id, name)` | Link (10 minutes) that opens one original; the model never gets the bytes | read scope |

In production, MCP clients reach the Brain only through the MCP gateway ([ADR 026](docs/adr/026-retire-brain-public-and-brain-private.md)). In that mode (`serve --gateway`, [ADR 021](docs/adr/021-gateway-backend-mode.md)), the scopes come from the gateway's signed assertion instead of an OAuth token. It has the three read tools and, with `--writable`, the four write tools. With `--uploads` and `--public-url` it also has the upload, download and attach tools, and serves only the file routes `/upload/` and `/download/` publicly; `/mcp` stays internal ([ADR 022](docs/adr/022-attachments-through-the-gateway.md)).

## Roadmap

| Phase | Scope | State |
|---|---|---|
| 1 | Record format, index, read tools, tests, CI; data repository and off-site backup, restore proven before any real data | done |
| 2 | Read access from Claude Desktop through an SSH tunnel (retired in phase 7); evaluation with a fixed question set | done |
| 3 | OAuth (GitHub login, single user) and mobile clients | done |
| 4 | Capture from chat: pending records, confirmation, originals sent through one-time links and opened through links that expire, checklists of what was done | done |
| 5 | Operations: uptime alert, restore test with real data, runbook | done |
| 6 | One connector through the MCP gateway, originals included; hybrid search on `brain-gateway` (since 2026-12-21) | done |
| 7 | The gateway as the only way in for MCP clients: `brain-public` and `brain-private` retired from production (2026-12-27, [ADR 026](docs/adr/026-retire-brain-public-and-brain-private.md)) | done |
| Next | A read-only web view for the owner; the training domain with real data | planned |

## Operations

Alerts, login problems, rollback and restore are in the [runbook](docs/runbook.md). The production setup, behind the MCP gateway, is in [docs/deploy-gateway.md](docs/deploy-gateway.md). The setup of the mode with its own OAuth login, which is not in production, is in [docs/deploy-oauth.md](docs/deploy-oauth.md).

## Credits

Inspired by [YudiG12/second-brain-mcp](https://github.com/YudiG12/second-brain-mcp) (MIT). This project takes a different direction: sourced answers over sensitive records, self-hosted, with human confirmation before anything becomes a fact.

## License

[MIT](LICENSE)
