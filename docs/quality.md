# Quality

What is measured, what it costs, and what is not measured. "In CI" means on every pull request and every push to `main`.

## Tests and evaluation

| Check | Result | Source |
|---|---|---|
| Automated tests | 1340 passed | CI run of the pull request "remove nine repeated tests", 29 December 2026 |
| Retrieval, keyword and hybrid | 34/34 required cases, 0 scope violations, MRR 0.981 in both modes | [eval/results.fictional.md](../eval/results.fictional.md) |
| Paraphrases, keyword → hybrid | Portuguese 0/8 → 8/8, English 0/3 → 1/3 | [eval/results.fictional.md](../eval/results.fictional.md) |
| Answer evidence, level 1 | 10/10 required questions with keyword search, 13/13 with hybrid | [eval/results.fictional.md](../eval/results.fictional.md) |

### Retrieval

A fixed set of questions, each with its expected records, runs through `search` in CI ([ADR 013](adr/013-evaluation.md)). It checks:

- retrieval: all expected records are in the top 5;
- the review status of pending data;
- forbidden event types: a prescription must not show up as use;
- empty answers when nothing exists;
- scope violations, on every case.

| Category | Passed | Required |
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
| tracking (checklists) | 4/4 | yes |
| paraphrases in English | 0/3, or 1/3 with hybrid search | no, informational |
| paraphrases in Portuguese | 0/8, or 8/8 with hybrid search | no, informational |

- **The write cases** add fictional records (two with a fictional original) through the real writer, on a temporary copy, and check that search keeps them `pending` and reports the original.
- **The tracking cases** create a fictional checklist, list what is still open, and check that `review_status` does not change when items are marked done.
- **Paraphrases** are true synonyms, such as "stomach doctor" for gastroenterology ("médico do estômago" in Portuguese). Keyword search cannot match them. They do not block a change one by one, but in hybrid mode CI fails below 2/3 of the 11 cases in both languages together.
- **Near misses must stay empty in both modes,** for example "ressonância" (MRI) when only an ultrasound order exists.

The records and questions are fictional, so anyone can reproduce these results. A private set built from real questions runs with the same command on the server. Its questions and per-case results never leave it.

### Answer evidence

Level 1 plays the client: it searches, reads every result with `read_entry`, and checks the evidence against a fixed answer key. The key has the ids the answer must cite, the facts it must contain (a date, a dose) and whether a record it depends on comes back as `pending`. No model writes or judges an answer. Three of the 13 questions need hybrid search, so they are required only in that mode. Claims an answer must not make are kept in the key for level 2, the manual check of real answers.

## Quality scenarios

| Attribute | Stimulus | Response | Measure |
|---|---|---|---|
| Trust | A question with no matching record | Returns nothing instead of the closest record | 5/5 "no answer" cases, fictional set |
| Isolation | A client searches outside its domains | The result looks the same as "not found" | 0 scope violations, in CI |
| Privacy | Random terms are sent through the tools | None reaches the container logs | 0 terms found, in CI |
| Recoverability | The data must be restored from the off-site copy | Files and index are rebuilt in isolation | 64 s for 55.8 MB, every file matched by SHA-256, one drill |

The restore drill used the real data, on 30 November 2026. The 64 seconds go from the start of the download to a rebuilt index.

## Security and privacy

- **In CI:** a secret scan; a check that sends random terms through the tools and fails if one reaches the container logs ([ADR 007](adr/007-no-content-in-logs.md)); a check that the container does not run as root; a check that the embedding model works without network access; a run of the image in gateway mode with the production restrictions, which refuses requests without a valid signature, then writes, commits and finds a fictional record, and checks that neither its text nor the keys reach the logs ([ADR 021](adr/021-gateway-backend-mode.md)).
- **Covered by tests:** domain scopes, OAuth failure cases, read-only queries, FTS5 input quoting and write validation.
- **By design:** no record text or query in logs, no public exposure before OAuth, no real data in the public repository.

The threats and their mitigations are in [Architecture](../ARCHITECTURE.md#security-and-privacy).

## Operations

An external monitor calls the public health endpoint of `mcp-gateway` every 5 minutes and sends an email when it does not answer. It runs outside the server, so it covers an outage of the whole server. It was tested on 23 December 2026 with an outage and a recovery, and both emails arrived.

It calls only `mcp-gateway`, so it does not detect a stopped Brain behind it or a login problem. A second check, on the server, covered only `brain-public`. It was turned off with that service on 27 December 2026 ([ADR 026](adr/026-retire-brain-public-and-brain-private.md)).

The restore was tested with the real data, as described above.

## Cost

| Resource | Keyword | Hybrid | Where measured |
|---|---|---|---|
| Service memory | about 79 MB | about 850 MB | production |
| Service memory, 200 synthetic notes | 71 MB | 1011 MB | local container |
| Search latency, p50 | 0.4 ms | 7.0 ms | local container, 200 synthetic notes |
| Search latency, p95 | 0.5 ms | 8.0 ms | local container, 200 synthetic notes |
| Image size, compressed | 128 MB | 475 MB | local build |

The numbers come from [ADR 024](adr/024-hybrid-search-and-answer-evaluation.md#results-phase-2). Search calls no paid API. The cost of the assistant that uses the server is not included.

## Known limits

- English synonyms are weak: 1 of 3 on the fictional set.
- Each record has one vector, and text beyond the model's 512-token limit is not embedded. Keyword search still covers the full text.
- The similarity floor works in a narrow window, 0.846 to 0.850 on the fictional set. A new model needs a new calibration.
- The evaluation sets are small, and the fictional one was written by the same project it tests. It is also easier than real use.
- Single user, and one write at a time, by design.
- There is no second search path. If `mcp-gateway` or `brain-gateway` fails, the Brain cannot be searched from the phone or from the computer, and the monitor does not detect the second case.

## Not measured

- Quality of the final answers written by a real assistant (level 2 of the answer evaluation has not been run).
- End-to-end latency from the phone.
- Uptime percentage. `mcp-gateway` is checked, `brain-gateway` is not, and no figure is published.
- Behaviour under concurrent load or with thousands of records.
- Monthly infrastructure cost.
- Test coverage percentage.
- Resistance to prompt injection against real clients. The defences exist; no attack success rate was measured.

## Private evaluation

The same evaluation runs on the server against a private set of real questions. Only the totals are published.

| Metric | Keyword | Hybrid |
|---|---|---|
| Overall hits | 50% | 79% |
| MRR | 0.446 | 0.704 |
| Portuguese paraphrases | 0/11 | 8/11 |

> **Note.** These are the honest numbers for daily use. They cannot be reproduced from the repository, because the questions and records are private.

Exact-term cases kept their positions, since keyword results always come first. This gain is why hybrid search was turned on for `brain-gateway`.
