# Personal Brain

**A self-hosted MCP server that gives AI assistants a sourced, verifiable memory of my health records.**

[![ci](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/adayanecoutinho/personal-brain/actions/workflows/ci.yml)

> **Status:** in personal use since November 2026, from the phone and the desktop. This repository holds the code and **fictional data only**. Real records live in a private Git repository on my own server and never touch GitHub ([ADR 009](docs/adr/009-public-code-private-data.md)).

## The problem

My medical history was spread across paper prescriptions, PDFs and notes. When I asked an AI assistant about it, I got one of two bad outcomes: it knew nothing, or it answered confidently from text I couldn't trace. In health, an invented answer is worse than no answer. A misread dose presented as fact can hurt someone.

I wanted to ask from my phone, "what did the dermatologist prescribe in March, and did I ever do the blood test she asked for?", and get an answer that:
- cites the exact record and file it came from;
- says when that record is an unreviewed transcription;
- works with the computer off, from any assistant I use;
- never puts my health data on someone else's platform just to store it.

## What I built

A small Python service that speaks the [Model Context Protocol](https://modelcontextprotocol.io). Claude (desktop and mobile) and other MCP clients connect to it and can search, read and, with my approval in the conversation, add records.

- **Every answer is traceable.** Each result carries the record `id`, the `source` file, a `sha256` of its content and its `review_status`. The tool descriptions tell the client to cite them.
- **Pending is not a fact.** Anything an AI extracts, such as the text of a photographed prescription, is saved as `pending` until I confirm it against the original. The original photo or PDF is stored next to the record ([ADR 005](docs/adr/005-pending-before-confirmed.md), [ADR 018](docs/adr/018-attachments.md)).
- **Prescribed is not done.** A prescription records what the doctor asked for. A separate checklist records what I actually did, without editing the transcription ([ADR 020](docs/adr/020-tracking-what-was-done.md)).
- **No invented dates.** A record dated `2026-03` keeps month precision. Nothing fills in a day.
- **Least privilege per client.** Records are grouped by domain (`health`, `training`, `studies`). A client scoped to `training` never sees health records, not even whether they exist ([ADR 011](docs/adr/011-domains-and-scopes.md)).
- **Private by default.** No record content, query term or token ever reaches the logs, and CI proves it on every push ([ADR 007](docs/adr/007-no-content-in-logs.md)).

### A typical flow, from the phone

1. I photograph a prescription and send it in the chat.
2. The assistant extracts the fields and calls `add_entry`. The record is saved as `pending`, in one Git commit.
3. The assistant opens a one-time upload link, and the original photo is attached to the record.
4. I compare the transcription with the photo and say "confirmed". `confirm_entry` flips the status.
5. The assistant proposes a checklist of what the prescription asks for. I approve it, and `track_items` saves it. Weeks later I say "I did the blood test", and only that item changes.
6. Months later, "what is still open?" returns the open items, each with the record it came from.

## Key decisions

The full reasoning is in 20 ADRs in [docs/adr](docs/adr/). The ones that shaped the system:

| Decision | Why | ADR |
|---|---|---|
| A Git repository of Markdown + YAML files is the source of truth; the search index is disposable | Every change is a commit I can read and revert. The index can be deleted and rebuilt at any time | [002](docs/adr/002-git-repository-as-source-of-truth.md) |
| Keyword search (SQLite FTS5) before embeddings | A measured baseline first. The eval keeps the paraphrase cases that keyword search fails, as the bar any semantic search must beat | [003](docs/adr/003-sqlite-fts5-index.md), [013](docs/adr/013-evaluation.md) |
| Read-only tools first, writes only after the read path was proven | Writes to health data are the riskiest feature, so they came last, each as one commit | [006](docs/adr/006-read-only-tools-first.md), [017](docs/adr/017-writes-from-chat.md) |
| SSH tunnel before OAuth; nothing public until real authentication existed | Health data never sat on the internet behind a weak gate | [008](docs/adr/008-tunnel-before-oauth.md), [015](docs/adr/015-oauth-with-github-login.md) |
| Two services from one image: a private read-only one and a public one with OAuth and writes | The private service physically cannot write. Only the public service, and the gateway backend when it runs with `--writable`, has a write path to review | [015](docs/adr/015-oauth-with-github-login.md), [017](docs/adr/017-writes-from-chat.md), [021](docs/adr/021-gateway-backend-mode.md) |
| Invalid records degrade gracefully | One broken file returns an error code and never hides the rest of the history | [012](docs/adr/012-invalid-records-degrade-gracefully.md) |
| Byte-preserving edits, with the server checking its own diff before each commit | A tool that appends or ticks a checkbox can never reformat or rewrite what I wrote | [019](docs/adr/019-attach-to-existing-record.md), [020](docs/adr/020-tracking-what-was-done.md) |

## Results

- **Retrieval, measured on every push:** 34/34 gating cases, 0 scope violations and an MRR of 0.981 on the fictional evaluation set. The same eval runs on the server against a private set built from my real questions ([Evaluation](#evaluation)).
- **Known limit:** true synonyms ("stomach doctor" for gastroenterology) still fail, 0/3. They stay in the eval as the evidence any move to semantic search has to beat.
- **Restore tested with the real data:** the encrypted off-site backup was restored into an isolated environment, and every file matched by `sha256`. It took 64 seconds for 55.8 MB, from download to a rebuilt index.
- **Operations:** a public availability check every 5 minutes, with an email alert. A failure test proved the alert arrives. Rollback, login and restore procedures are in the [runbook](docs/runbook.md).
- **Privacy checks in CI:** a canary test sends random terms through the tools and fails if any of them shows up in the logs. A secret scan runs on every push.

## What I would do differently

- **Write the evaluation set on day one.** The eval caught a real regression during the checklist feature (a checklist outranked the record it tracks), but it came after the first tools. With it from the start, every search change would have had a number from the first commit.
- **Design the write path with byte-level checks from the start.** Byte-preserving edits arrived in ADR 019. Earlier writes only created files, so it was safe, but retrofitting the rule cost a review cycle.
- **Plan human verification outside the AI.** If the assistant is the only window into the data, I can't catch it when it's wrong. A read-only file view for the owner came late; it should be part of the first design.

## Architecture

```mermaid
flowchart LR
    subgraph clients[MCP clients]
        CD[Claude Desktop]
        CM[Claude mobile]
        OT[Other MCP clients]
    end

    subgraph server[My server]
        PRIV[brain-private<br/>read-only, no auth]
        PUB[brain-public<br/>OAuth, writes]
        IDX[(SQLite FTS5 index<br/>rebuilt at start)]
        REPO[(Private Git repository<br/>Markdown + YAML + originals)]
        BK[Encrypted off-site<br/>backup, restic]
        UP[Uptime check<br/>every 5 min]
    end

    GH[GitHub login]

    CD -- "SSH tunnel" --> PRIV
    CM -- "HTTPS + OAuth" --> PUB
    OT -- "HTTPS + OAuth" --> PUB
    PUB -. "identity" .-> GH
    PRIV -- "read-only mount" --> REPO
    PUB -- "one commit per write" --> REPO
    REPO -- "build" --> IDX
    REPO -- "scheduled" --> BK
    UP -- "health + 401 check" --> PUB
```

The Git repository is the source of truth. The index is derived, and both services rebuild their own at start. Details in [ARCHITECTURE.md](ARCHITECTURE.md).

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

The container listens on `0.0.0.0`, but `/mcp` still accepts only a loopback `Host` (`127.0.0.1`, `localhost` or `[::1]`, any port, so an SSH tunnel works) and a loopback `Origin`. To reach it by another name, list the exact `host:port` values in `BRAIN_MCP_ALLOWED_HOSTS` (comma-separated); the list replaces the loopback default.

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

The same eval runs in CI a second time with hybrid search on, which needs the model files ([ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md)):

```sh
uv sync --extra semantic
uv run python scripts/fetch_model.py models/multilingual-e5-small   # pinned revision, sha256-checked
uv run personal-brain eval --cases eval/cases.fictional.yaml --records examples/records \
  --semantic on --model-dir models/multilingual-e5-small --min-mrr 0.981 --min-paraphrases 2/3
```

Current results ([eval/results.fictional.md](eval/results.fictional.md)):

| Category | Passed | Counts toward pass/fail |
|---|---|---|
| encounters | 4/4 | yes |
| prescription vs use | 3/3 | yes |
| exams | 3/3 | yes |
| pending data | 2/2 | yes |
| no answer (three of them in Portuguese) | 5/5 | yes |
| scope (least privilege) | 4/4 | yes |
| word variants (prefix) | 2/2 | yes |
| timeline (period filter) | 3/3 | yes |
| writes (added, then searched) | 4/4 | yes |
| tracking (checklists, ADR 020) | 4/4 | yes |
| paraphrases | 0/3 (1/3 with `--semantic on`) | no, informational |
| paraphrases in Portuguese (ADR 024) | 0/8 (8/8 with `--semantic on`) | no, informational |

**34/34 gating cases, 0 scope violations, MRR 0.981, in both modes.** The write cases add fictional records (two with a fictional original) through the real writer, on a temporary copy, and check that search keeps them `pending` and reports the original. The tracking cases create a fictional checklist, list what is still open, and check that `review_status` does not change when items are marked done. Paraphrases that are true synonyms ("stomach doctor" for gastroenterology) still fail, in English and in Portuguese ("médico do estômago"): that is the measured limit of keyword search, and the evidence any move to semantic search has to beat ([ADR 024](docs/adr/024-hybrid-search-and-answer-evaluation.md)). The Portuguese near misses ("ressonância" when only an ultrasound order exists) must stay empty in every mode.

**Answer eval, level 1.** `personal-brain answer-eval --answers eval/answers.fictional.yaml --records examples/records` plays the client: it searches, reads every result with `read_entry`, and checks the evidence against a fixed answer key: the ids the answer must cite, the facts it must contain (a date, a dose) and whether a record it depends on comes back as `pending`. No model is involved, so it runs in CI in both modes: 10/10 gating questions with `--semantic off`, 13/13 with `--semantic on`. Claims an answer must not make are kept in the key for level 2, the manual check of real answers.

**Hybrid search, off by default, on in production since 2026-12-21.** `--semantic on` (on `serve`, `build` and `eval`) adds a vector pass with a local multilingual model, `multilingual-e5-small` on CPU through ONNX Runtime, fetched when the image is built and never downloaded at run time. Keyword results come first, exactly as with `off`; vector results only fill the slots that are left, and only above a similarity floor (0.848, `--semantic-floor`), so a question with no answer still gets none. Scope and filters are applied in SQL before any vector is scored. The vectors live in a `records_vec` table of the index, and a cache, `embeddings.db`, next to it, so a rebuild embeds only new or changed records. Both are derived and are not backed up. It finds 8 of 8 Portuguese paraphrases but only 1 of 3 English ones, below the ADR's 2/3 target, and it costs about 820 to 940 MB more RAM per service (1011 MB in all with 200 long records) ([ADR 024, Results](docs/adr/024-hybrid-search-and-answer-evaluation.md#results-phase-2)). Since 2026-12-21 `brain-gateway` runs with `--semantic on`, on the image built from commit `1150224`, with the default floor and fill fusion; the model is inside the image and used offline. Its memory went from about 79 MB to about 850 MB, and the image from 128 MB to 475 MB (compressed). `brain-public` stays keyword-only. To roll back, start `brain-gateway` with `--semantic off` and recreate only that service ([runbook](docs/runbook.md#turning-hybrid-search-off)).

## Tools

| Tool | Purpose | Returns |
|---|---|---|
| `open_items(before=None)` | List every open checklist item, oldest record first; optional `before` keeps records older than that date. `open` means not done yet, not `pending` | tracked record `id`, `title`, `date`, `position`, `text`, `kind` |
| `search(query, limit=5, domain=None, date_from=None, date_to=None, review_status=None, event_type=None)` | Full-text search within the caller's scope (exact words first, then word variants by prefix), optionally narrowed by domain, period, review status or event type. Tracking checklists are left out unless `event_type` is `tracking` ([ADR 014](docs/adr/014-prefix-matching-and-filters.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). `pending` means the transcription has not been reviewed, not that a checklist item is still open | `id`, `domain`, `event_type`, `date`, `review_status`, `title`, `snippet`, `source`, `sha256`; with `--semantic on` also `match` (`keyword`, `semantic` or `both`) |
| `read_entry(id)` | Read one full record | All fields plus `body`, `attachments` (name, type and size of each original) and, when the record has one, `origin` (where the text came from; `source` stays the file path). A record with a checklist also returns a `tracking` summary (counts of `open`, `done` and `wont_do` items) |

Search results also carry `has_original`. `open_items` lists checklist items that are still open ([ADR 020](docs/adr/020-tracking-what-was-done.md)). With `serve --writable` (on `brain-public`, and on `brain-gateway` when it validates writes), seven more tools ([ADR 017](docs/adr/017-writes-from-chat.md), [ADR 018](docs/adr/018-attachments.md), [ADR 019](docs/adr/019-attach-to-existing-record.md), [ADR 020](docs/adr/020-tracking-what-was-done.md)). There is no edit, delete or general list tool.

| Tool | Purpose | Needs |
|---|---|---|
| `add_entry(domain, event_type, date, title, body, source, attachments=None)` | Adds one record, always `pending`, in one commit with its originals | read and write scope of the domain |
| `attach_to_entry(id, attachments)` | Adds 1 to 5 originals (`upload_id` values) to a record that already exists, in one commit; at most 5 in total; `review_status` does not change | read and write scope of the domain |
| `confirm_entry(id)` | Moves one record from `pending` to `confirmed` (only when the owner explicitly confirms it) | read and write scope |
| `track_items(id, items, status="open", date=None)` | Creates or extends the checklist of a `prescription`, `exam`, `encounter` or `follow_up`, or of a studies `source` ([ADR 023](docs/adr/023-studies-domain.md)); a second call appends; saved as `confirmed` | read and write scope of the domain |
| `set_item_status(id, items, status, date=None, note=None)` | Changes the state of checklist items by 1-based position; only those lines change | read and write scope of the domain |
| `create_upload_link(domain)` | One-time link (10 minutes, one file) to send an original from the phone | read and write scope |
| `create_download_link(id, name)` | Link (10 minutes) that opens one original; the model never gets the bytes | read scope |

Behind the MCP gateway (`serve --gateway`, [ADR 021](docs/adr/021-gateway-backend-mode.md)), the scopes come from the gateway's signed assertion instead of an OAuth token. That mode has the three read tools and, with `--writable`, the four write tools. With `--uploads` and `--public-url` it also has the upload, download and attach tools, and serves only the file routes `/upload/` and `/download/` publicly; `/mcp` stays internal ([ADR 022](docs/adr/022-attachments-through-the-gateway.md)).

## Roadmap

| Phase | Scope | State |
|---|---|---|
| 1 | Record format, index, read tools, tests, CI; data repository and off-site backup, restore proven before any real data | done |
| 2 | Read access from Claude Desktop through an SSH tunnel; evaluation with a fixed question set | done |
| 3 | OAuth (GitHub login, single user) and mobile clients | done |
| 4 | Capture from chat: pending records, confirmation, originals through one-time links, checklists of what was done | done |
| 5 | Operations: uptime alert, restore test with real data, runbook | done |
| Next | A read-only web view for the owner; the training domain with real data; hybrid search on `brain-public` (on for `brain-gateway` since 2026-12-21) | planned |

## Operations

Alerts, login problems, rollback and restore are in the [runbook](docs/runbook.md). The public-access setup is in [docs/deploy-oauth.md](docs/deploy-oauth.md); the gateway backend setup is in [docs/deploy-gateway.md](docs/deploy-gateway.md).

## Decisions

All architectural decisions are recorded as ADRs in [docs/adr](docs/adr/).

## Credits

Inspired by [YudiG12/second-brain-mcp](https://github.com/YudiG12/second-brain-mcp) (MIT). This project takes a different direction: sourced answers over sensitive records, self-hosted, with human confirmation before anything becomes a fact.

## License

[MIT](LICENSE)
