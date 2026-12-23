# Personal Brain

A self-hosted MCP server that gives AI assistants a sourced, verifiable memory of personal records.

## The problem

Medical history was spread across paper prescriptions, PDFs and notes. An assistant asked about it either knew nothing or answered confidently from text nobody could trace.

<picture>
  <source media="(max-width: 640px)" srcset="assets/overview-vertical.svg">
  <img src="assets/overview.svg" width="720" height="230" alt="I ask from my phone: what did the dermatologist prescribe in March? The AI assistant searches Personal Brain, which checks access, looks up my records (Markdown files in Git, plus a search index, on my own server) and labels what is unreviewed. Records with source and status, or nothing, go back to the assistant, which returns a sourced answer.">
</picture>

**34/34** required cases · **0** out-of-scope results · **MRR 0.981** (fictional evaluation set, [see Quality](quality.md))

## The solution

A small Python service that speaks the Model Context Protocol. Claude and other MCP clients can search and read records and, with the owner's approval in the conversation, add new ones.

- **Every search result and full record has a source.** It carries the record id, the file, a SHA-256 of the content and the review status.
- **AI output is not a fact.** Whatever a model extracts is saved as `pending` until the owner confirms it.
- **Access is scoped.** A client granted one domain cannot see that records in another domain exist.
- **The data stays on the owner's server.** The code is public; the records are not. When a client uses a record to answer, the retrieved text does reach that client's model provider. This is a documented, accepted trade-off.

## Results

| Result | Value | Measured on | Source |
|---|---|---|---|
| Required retrieval cases | 34/34 | fictional set, in CI | [`eval/results.fictional.md`](../eval/results.fictional.md) |
| Results outside the caller's scope | 0 | fictional set, in CI | [`eval/results.fictional.md`](../eval/results.fictional.md) |
| Mean reciprocal rank (MRR) | 0.981 | fictional set, in CI | [`eval/results.fictional.md`](../eval/results.fictional.md) |
| Overall hits, before and after hybrid search | 50% → 79% | private set, real questions | [`docs/quality.md`](quality.md#private-evaluation) |
| MRR, before and after hybrid search | 0.446 → 0.704 | private set, real questions | [`docs/quality.md`](quality.md#private-evaluation) |
| Portuguese paraphrases, before and after | 0/11 → 8/11 | private set, real questions | [`docs/quality.md`](quality.md#private-evaluation) |
| Backup restore, all files matched by SHA-256 | 64 s for 55.8 MB | one drill with real data | [`docs/quality.md`](quality.md#quality-scenarios) |

> **Note.** The fictional set is small and easier than real use. The private numbers are the honest ones for daily use, and they cannot be reproduced from the repository because the questions and records are private.

## Status

In personal use since November 2026, on phone and desktop. One user. Hybrid search has been on in the service behind the MCP gateway since 21 December 2026.

## Go deeper

[Demo](demo.md) · [Architecture](../ARCHITECTURE.md) · [Decisions](decisions.md) · [Quality](quality.md) · [Code](https://github.com/adayanecoutinho/personal-brain)

## My role

I defined the problem, the safety rules and the acceptance criteria, made and recorded the architecture decisions, and own the system in production. AI coding agents wrote code under my direction and review.
