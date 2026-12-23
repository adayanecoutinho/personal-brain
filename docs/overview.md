# Personal Brain

A self-hosted MCP server that gives AI assistants a sourced, verifiable memory of personal records.

My medical history was spread across paper prescriptions, PDFs and notes, and an assistant asked about it either knew nothing or answered confidently from text nobody could trace. In health, an invented answer is worse than no answer.

<!-- Diagram 1: start -->
```mermaid
flowchart LR
  ask["<b>I ask from my phone</b><br/>What did the dermatologist<br/>prescribe in March?"]:::ext
  ai["<b>AI assistant</b><br/>Claude or another<br/>MCP client"]:::ext
  brain["<b>Personal Brain</b><br/>checks access, finds the record,<br/>labels what is unreviewed"]:::core
  rec[("<b>My records</b><br/>Markdown files in Git,<br/>plus a search index,<br/>on my own server")]:::store

  ask == "question" ==> ai
  ai == "search" ==> brain
  brain == "looks up" ==> rec
  brain -- "records with source and status, or nothing" --> ai
  ai -- "sourced answer" --> ask

  classDef ext fill:#e2e8f0,stroke:#475569,stroke-width:1.5px,color:#0f172a
  classDef core fill:#ecfdf5,stroke:#047857,stroke-width:1.5px,color:#064e3b
  classDef store fill:#eef2ff,stroke:#4338ca,stroke-width:1.5px,color:#1e1b4b
```
<!-- Diagram 1: end -->

**34/34** required cases · **0** results outside the caller's scope · **0.981** mean reciprocal rank (fictional evaluation set, [how it is measured](quality.md))

## What I wanted

To ask from my phone, "what did the dermatologist prescribe in March, and did I ever do the blood test she asked for?", and get an answer that:

- cites the exact record and file it came from;
- says when that record is an unreviewed transcription;
- works with the computer off, from any assistant I use;
- never puts my health data on someone else's platform just to store it.

## What I built

A small Python service that speaks the [Model Context Protocol](https://modelcontextprotocol.io). Claude and other MCP clients connect to it and can search, read and, with my approval in the conversation, add records.

- **Every answer can be traced.** Each search result and each full record carries its id, its file, a SHA-256 of its content and its review status. The tool descriptions tell the client to cite the source.
- **An AI transcription is not a fact.** Whatever a model extracts, such as the text of a photographed prescription, is saved as `pending` until I confirm it against the original. The original photo or PDF is stored next to the record.
- **Prescribed is not done.** A prescription records what the doctor asked for. A separate checklist, whose items I approve before they are saved, records what I actually did.
- **No invented dates.** A record dated `2026-03` keeps month precision. Nothing fills in a day.
- **Access is scoped.** Records are grouped by domain (`health`, `training`, `studies`). A client granted one domain cannot see that records in another domain exist.
- **The data stays on my server.** The code is public, the records are not, and no record content, query or token goes to the logs. When a client uses a record to answer, the retrieved text does reach that client's model provider. This is a documented, accepted trade-off.

## Status

In personal use since November 2026, from the phone and the desktop, by one user. Hybrid search (keywords plus a local embedding model) has been on in the service behind the MCP gateway since 21 December 2026.

## Go deeper

- [Demo](demo.md): the commands, with real output on fictional records.
- [Architecture](../ARCHITECTURE.md): the parts, the path of a call and where the data lives.
- [Key decisions](decisions.md): what was chosen, what was rejected and what it cost.
- [Quality](quality.md): what is measured, what it costs and what is not measured.
- [Code](../README.md): installation, tools and tests.

<!-- Provisional: waiting for the owner's confirmation. Keep this section last, so it can be removed on its own. -->
## My role

I defined the problem, the safety rules and the acceptance criteria, made and recorded the architecture decisions, and own the system in production. AI coding agents wrote code under my direction and review.
