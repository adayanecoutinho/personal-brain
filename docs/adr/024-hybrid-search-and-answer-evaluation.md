# 024. Hybrid search and answer evaluation

- **Status:** Accepted, amended by [ADR 026](026-retire-brain-public-and-brain-private.md) (`brain-public` was retired, so hybrid search there is no longer planned)
- **Date:** 2026-12-17
- **Amends:** [ADR 003](003-sqlite-fts5-index.md) (a vector table in the index), [ADR 013](013-evaluation.md) (new eval modes and an answer eval), [ADR 014](014-prefix-matching-and-filters.md) (how results are ranked)
- **Builds on:** [ADR 007](007-no-content-in-logs.md) (no content in logs), [ADR 009](009-public-code-private-data.md) (public code, private data), [ADR 010](010-container-deployment.md) (container deployment), [ADR 011](011-domains-and-scopes.md) (domains and scopes), [ADR 017](017-writes-from-chat.md) (writes and index refresh)

## Context

Search today is keyword search: SQLite FTS5 with bm25, an exact pass and then a prefix pass (ADR 003, ADR 014). It works for the questions it was built for. The public evaluation, measured on 2026-12-17:

| Metric | Value |
|---|---|
| Cases | 34 |
| Gating cases passed | 31/31 |
| Scope violations | 0 |
| MRR | 0.981 (ADR 014 had 0.972 with 26 cases) |
| Paraphrases (informational) | 0/3 |

The paraphrase cases are true synonyms: "stomach doctor" for gastroenterology, "skin specialist" for dermatology, "heartburn medicine" for omeprazole. No keyword or prefix rule can match them. ADR 003 and ADR 013 said semantic search would come only when an evaluation showed keyword search failing. These three cases are that evidence on the public set. Phase 1 (section 8) measures the same gap on the private set before anything is turned on.

**What changed since ADR 014.** ADR 014 found semantic search not yet justified: the misses were a few true synonyms in health records, where questions are mostly about known names (a specialty, an exam, a medication). Since then, the studies domain (ADR 023) brought a different kind of content. Lesson notes are prose, and the questions about them are conceptual ("what did that lesson say about retries?"), not exact terms. In that content, the words of the question and the words of the note often differ. The same gap that was a small share of health questions is the common case there.

Four constraints shape the design:

1. **The records are health records.** Their text must not leave the server, so the embedding model runs on the server.
2. **The content is in Portuguese.** The public fictional records and the paraphrase queries are in English. A model that only works in English would pass the public eval and fail on the real data.
3. **The server is small.** The private plan records 4 vCPU, 8 GB RAM and 80 GB disk, with about 5.7 GiB of RAM available, from one measurement on 2026-10-20. Other services share it.
4. **Nothing that passes today may break.** Scope isolation, the "nothing found" answers and exact-match precision are gating. Semantic search must add recall without losing any of them.

There is a second gap. ADR 013 measures retrieval only: whether the right records come back. It does not measure whether an answer built from them is right. ADR 013 rejected an LLM judge because of cost and non-determinism. I don't use the Anthropic API, only the Claude app plan, so an answer evaluation can't depend on an API either.

## Decision

### 1. Hybrid search: keyword plus vectors, keyword unchanged

- **The keyword path does not change.** The exact pass and the prefix pass of ADR 014 still run, with the same order and the same results.
- **A vector pass runs next to it.** The query is embedded and compared with one vector per record.
- **The two ranked lists are fused** (section 4) into the result the client sees.
- **Each result gains `match`:** `keyword`, `semantic` or `both`. A `semantic` result matched by meaning, not by any word of the query. The client model can tell a looser match from an exact one and say so.
- **A minimum similarity.** A vector result below a fixed cosine similarity is dropped. Nearest-neighbour search always returns something, even for a question that has no answer. Without a floor, "When was my last MRI?" would return the closest record, for example an ultrasound order. Returning an unrelated health record as if it answered the question is the worst failure for this server. The floor is a constant per model, calibrated in phase 1 (section 8) on the fictional and the private sets.
- **Snippets.** A vector-only result has no FTS5 snippet. It gets the first 30 words of the body instead. That is no new exposure: `read_entry` already returns the whole body to the same caller.
- **Filter-only searches** (an empty query with filters, ADR 014) don't use vectors. There is nothing to embed.

### 2. The embedding model, and where it runs

The model runs **inside the Brain container, on CPU, with ONNX Runtime** (through `fastembed`, which uses ONNX Runtime and needs no PyTorch). The model file is downloaded **when the image is built**, at a pinned revision with a checksum. At run time the container makes no network call for the model. Hugging Face offline mode is set, so a missing file fails at start instead of triggering a download.

**Candidates.** All three are multilingual. Parameters, sizes, limits and licences come from the Hugging Face model pages and the `fastembed` registry (checked on 2026-12-17). RAM, latency and quality are estimates to measure in phase 1, not measured numbers.

| | `intfloat/multilingual-e5-small` | `paraphrase-multilingual-MiniLM-L12-v2` | `google/embeddinggemma-300m` |
|---|---|---|---|
| Parameters | 118M | 118M | 300M |
| Vector size | 384 | 384 | 768 (Matryoshka: can be cut to 512, 256 or 128) |
| Input limit | 512 tokens | **128 tokens** | 2048 tokens |
| Portuguese | listed | listed | not named; "100+ languages" |
| Model file | 470 MB (fp32 ONNX), 235 MB (O4), 118 MB (int8 for AVX-512 VNNI CPUs) | 0.22 GB (quantized ONNX) | 1.24 GB (ONNX) |
| RAM in the process (estimate) | 300 to 600 MB | 250 to 500 MB | 1 to 1.5 GB |
| One query on 1 vCPU (estimate) | 10 to 40 ms | 10 to 30 ms | 40 to 150 ms |
| One record of 512 tokens (estimate) | 100 to 300 ms | not applicable, cut at 128 tokens | 300 to 900 ms |
| Retrieval quality (expected, to be measured) | good for short questions against passages, its training task | weaker on question-to-passage retrieval; good on sentence-to-sentence paraphrase | likely the best of the three; newest and largest |
| Licence | MIT | Apache 2.0 | Gemma terms of use |
| Notes | Needs the prefixes `query: ` and `passage: `. Not built into `fastembed`: registered with `add_custom_model`. | From 2019. Trained on paraphrases, not on retrieval. Truncation cuts long notes. | From 2025. Best expected quality. Heaviest, and the licence has use restrictions. |

**Decision: start with `multilingual-e5-small`.**

- It is trained for retrieval (a short question against a longer passage), which is this server's task.
- 512 tokens cover most records without chunking.
- It fits the RAM left on the server, even with two Brain services each loading a copy.
- Its int8 file is a quarter of the fp32 size, but needs a CPU with AVX-512 VNNI. Phase 1 checks the server's CPU; otherwise the fp32 or O4 file is used.
- MIT licence.

**The choice is confirmed by measurement, not by this table.** Phase 1 runs all three models on the public and the private sets, with the gates of section 5, and measures RAM and latency on the server. If `embeddinggemma-300m` passes the gates with clearly more paraphrases and fits the RAM, it replaces e5-small; the swap is a model id and a rebuild (section 3). `MiniLM` is the fallback if the server can't afford e5-small.

**External embedding APIs are rejected.** An API (OpenAI, Voyage, Cohere or similar) would receive, at indexing, the title and full body of every record, again after each change, and at search time the text of every query. Those are health records and the questions I ask about them. That breaks constraint 1. It would also add a cost per call and a dependency on a third party for every search.

### 3. Where the vectors live and how they are kept current

- **A table in the same `index.db`.** `records_vec(rowid, vector)` sits next to `records` and `records_fts`, with the same `rowid`. The vector is a BLOB of float32, L2-normalised, so cosine similarity is a dot product. The table is built in the same temporary file and swapped in with the same atomic rename (ADR 003). The vectors can never be out of step with the text they came from.
- **Brute-force search, no ANN index.** With hundreds of records, comparing the query with every candidate vector takes well under a millisecond with NumPy (1,000 × 384 floats is 1.5 MB). An approximate index (HNSW, IVF) gives nothing at this size and adds a structure to build and tune.
- **Scope and filters come first, in SQL.** The candidate vectors are read with the same `WHERE` clause as the keyword query: the caller's domains (ADR 011), the period and status filters (ADR 014) and the tracking exclusion (ADR 020). The top-k is cut only after that. A record outside the caller's scope is never scored, so it can't take a result slot or reveal its existence by changing the ranking. A token with only `studies` scopes compares its query with studies vectors only.
- **What is embedded:** `passage: ` + title + a blank line + body, cut at the model's limit. Long notes (some studies sources) lose their end in this first version; chunking is phase 4 or later (section 8).
- **An embedding cache, so a rebuild doesn't embed everything again.** The index is rebuilt at every start, at every HEAD change, and right after each write (ADR 017). Embedding every record each time would cost minutes of CPU. A cache file next to the index, `embeddings.db`, maps (model id, record `sha256`) to the vector. A rebuild embeds only records whose `sha256` is not in the cache, so one `add_entry` embeds one record. Changing the model id makes every lookup miss, so a model swap re-embeds everything once. Entries that no record uses are deleted at each rebuild.
- **The cache is health data.** An embedding can be partly inverted back to text. `embeddings.db` lives on the index volume, with the same owner and permissions as `index.db`, is never committed, is left out of the off-site backup (it is derived, like the index), and can be deleted at any time.

### 4. Fusing the two lists

**Decision: Reciprocal Rank Fusion (RRF) with k = 60, checked against a stricter fallback.**

- Each record's score is the sum, over the lists it appears in, of `1 / (60 + rank)`.
- The keyword list is the current list: exact pass, then prefix pass, in their current order. The vector list is the records above the similarity floor, by similarity.
- Ties go to the record that appears in the keyword list.

**Why RRF:**

- **It uses ranks, not scores.** bm25 scores have no fixed range and depend on the query and the collection. Cosine similarities of a given model sit in their own narrow band. A weighted sum of the two needs both normalised and a weight tuned. With 34 cases, a tuned weight would fit this set and not the next query.
- **It has one parameter,** and k = 60 is the value from the original paper and the common default. It is not tuned here.
- **A record found by both lists rises.** That is the case where both signals agree.

**The risk RRF brings, and the fallback.** RRF can place a record found only by meaning above a record found by its exact words. With k = 60, a keyword result at rank 2 scores 1/62, below a semantic-only result at rank 1, 1/61. That can lower the MRR and break the exact-first promise of ADR 014. So the code also has a second mode, **fill**: the keyword list first, exactly as today, and vector results only in the slots that are left, like the prefix pass. Fill can't change any result the keyword path already finds, so it can't regress the gating cases. It also can't help a query where the keyword path returns five wrong records.

Both modes run in phase 2. RRF is kept if it passes every gate of section 5 on both sets. Otherwise fill is the default. The choice and the numbers go in the "Results" section of this ADR when it is accepted.

### 5. Measuring before and after

**The retrieval eval (ADR 013) gains a mode.** `personal-brain eval --semantic off|on`. CI runs the public set in both modes on every push.

Gates, all required to turn the flag on:

| Gate | Off mode | On mode |
|---|---|---|
| Gating cases | 31/31, as today | 31/31 |
| Scope violations | 0 | 0 |
| MRR | 0.981, identical to today | at least 0.981 |
| `no_answer` and `expect_empty` cases | pass | pass, with no result at all |
| `forbid_types` | pass | pass (a `medication_use` near "vitamin" must not appear) |
| Paraphrases, current 3 cases | 0/3 | target at least 2/3 |
| Private set, same command on the server | its current baseline | no gating regression, more paraphrases |

**The paraphrase set grows, and gains Portuguese.** All fictional:

- About eight fictional records in Portuguese, in a new folder of `examples/records/`, and about eight Portuguese paraphrase cases against them. They are Portuguese versions of the fictional English cases: "médico do estômago" for a gastroenterology encounter, "especialista de pele" for dermatology.
- Near-miss cases that must stay empty, also mirrored from the existing fictional `no_answer` cases: "ressonância" when only an ultrasound order exists, "cardiologista" when there is no cardiology record. These test the similarity floor.
- The three English cases stay as they are, so the number stays comparable with ADR 013 and ADR 014.
- Paraphrase cases stay informational until the flag has been on in production for two weeks with the gates passing. Then they become gating, so the gain can't be lost silently.

**A new answer eval, without the Anthropic API.** It measures whether a correct answer can be built from what the server returns, and whether an answer stays within it.

- **An answer key per question** in `eval/answers.fictional.yaml`:
  - the record ids the answer must cite;
  - the facts it must contain, as short strings to match: a date, a dose, a name;
  - claims it must not make, for example that a prescribed vitamin was started;
  - whether the answer depends on a `pending` record, which must be presented as not reviewed.
- **Level 1, automated, in CI.** A script plays the client: `search`, then `read_entry` on the top results. It checks that the returned evidence contains every required id and fact. This is deterministic and needs no model. It answers "could a correct answer be written from this evidence?" (context recall).
- **Level 2, the real client, by hand.** About 10 fictional questions asked in Claude Desktop (my plan, no API), with the Brain as a local stdio server on the fictional records. The phone and web apps can't reach a server running on my computer, so this level uses the desktop app. The answers are saved to a file, and the same script checks them against the key: ids cited, required facts present, forbidden claims absent, pending presented as pending. It runs once before the flag and once after. This measures the client model as well as the server, so it is reported but not gating.
- **The private answer eval** uses the same format on the server. Its questions, keys and answers never leave the server, and its report has only case ids and reason codes (ADR 009, ADR 013).
- **No local LLM judge for now.** A model that can judge Portuguese answers would need several GB of RAM and seconds per answer on this CPU, and its verdicts would depend on its own errors. Deterministic checks against a key are weaker on style but are reproducible and explainable.

### 6. Cost on the server

All figures are estimates for e5-small, to be replaced by measurements in phase 1.

| Resource | Estimate | Notes |
|---|---|---|
| Image size | +150 to 550 MB | ONNX Runtime, NumPy, tokenizer and the model file (quantized or fp32) |
| RAM per Brain service | +300 to 600 MB | loaded once per process. Two services (the public one and the gateway backend) load two copies. |
| Disk | under 5 MB of vectors | 1.5 KB per record at 384 dimensions, plus the cache |
| Search latency | +20 to 50 ms | query embedding plus the dot products. Keyword search stays a few ms. |
| First full indexing | 30 s to 2 min for a few hundred records | paid once per model, then only changed records |
| Rebuild after one write | +0.1 to 0.3 s | one record embedded |
| Money | none | no API, no new server |

**Open questions for the server,** answered by the phase 1 spike:

- Is the 4 vCPU and 8 GB RAM figure still current, and how much RAM is free today with every service running?
- Should both Brain services load the model, or only the one most searches go through?
- Is the start-up time acceptable when the cache is empty (first deploy, or after a model change)?

### 7. Rollout and rollback

- **One flag, `--semantic off|on`, off by default,** on `serve`, `build` and `eval`. With `off`, the code path is today's: no model is loaded and no vector table is built.
- **Step 1, off.** Ship the code with the flag off. Behaviour and eval results must be identical to today.
- **Step 2, measure.** On the server, build the vectors and run the private eval with `--semantic on`. Production search stays keyword-only. The private eval's report has only ids and reason codes.
- **Step 3, on.** Turn the flag on for the gateway backend first, then the public service.
- **Rollback.** Set the flag back to `off` and restart. Search returns to keyword-only. The vector table and `embeddings.db` are derived and can be deleted; nothing in the records changes.
- **Logs (ADR 007).** The query, its embedding, similarities and per-query rankings are never logged. Only counts and timings are: the number of records embedded at a rebuild, the rebuild time, the model id.

### 8. Schedule until early January

| Phase | Dates | What | Done when |
|---|---|---|---|
| 0 | until 20/12 | This ADR reviewed and accepted | merged |
| 1 | 21/12 to 23/12 | Spike on the server: the three models on both sets, RAM, latency, indexing time. Portuguese fictional records and cases. Calibrate the similarity floor. | numbers in this ADR's Results section, model chosen |
| 2 | 26/12 to 30/12 | Code behind the flag: embedding module, vector table, cache, RRF and fill, `match` field, eval modes, CI in both modes. Tests use a fake deterministic embedder, so `pytest` needs no model. | CI green in both modes, gates of section 5 on the public set |
| 3 | 02/01 to 06/01 | Deploy with the flag off, private eval on, then flag on. Answer eval level 1 in CI, level 2 run once before and once after. | flag on in production, both evals recorded |

Phase 3 came early for the gateway backend: the flag was turned on for `brain-gateway` on 21/12/2026 ([In production](#in-production-2026-12-21)).

The plan leaves 24, 25, 31/12 and 01/01 free. That gives about 12 working days, and every phase depends on the one before it. A review of this ADR that takes longer than 20/12 pushes everything by the same number of days.

**What may not fit before January,** in the order I would drop it:

1. Level 2 of the answer eval after the flag is on (the "after" run). The "before" run and level 1 are the priority.
2. The flag on for the public service; the gateway backend alone is enough to show it working.
3. The `embeddinggemma-300m` comparison, if the spike takes longer than planned.

**Out of this ADR,** each a later decision: chunking long notes, a reranker (cross-encoder), a local LLM judge, `sqlite-vec`, making paraphrase cases gating.

## Alternatives considered

- **Keep keyword search and add a synonym list.** A hand-written list ("stomach doctor" → gastroenterology) fixes the three known cases and nothing else. It grows with every miss, and in two languages. It is a good tool for a few fixed terms, not for general paraphrase.
- **An external embedding API.** Rejected in section 2: every record and every query would leave the server.
- **A PyTorch runtime (`sentence-transformers`).** Same models, but PyTorch adds about a gigabyte to the image and more RAM, for nothing ONNX Runtime doesn't do on CPU.
- **A larger model now (`multilingual-e5-large`, `bge-m3`).** About 560M parameters and over 2 GB each. Probably better quality, but too heavy for the RAM left on the server next to the other services.
- **`sqlite-vec`.** A SQLite extension for vector search. It would let the vector comparison run in SQL. At this size it is also brute force, and it adds a native extension to load in every connection, with its own release cycle. NumPy over a BLOB column does the same with no extension. It can replace NumPy later without changing the table design much.
- **A separate vector store (Qdrant, pgvector, Chroma).** One more service to run, back up and secure, and the scope filter would have to be reimplemented there instead of reused from SQL. ADR 003 chose SQLite to avoid exactly this.
- **Vectors in a file next to the index, outside SQLite.** It would need its own atomic swap and its own mapping to record ids, and filters could no longer be applied in the same query.
- **Weighted score sum instead of RRF.** Rejected in section 4: it needs score normalisation and a weight tuned on 34 cases.
- **An LLM judge for answers.** Rejected in section 5 for now: through an API it needs the API and sends the answers out; locally it doesn't fit the server.

## Consequences

- **Search gains recall on paraphrases** without a new service, without network calls and without any record leaving the server.
- **New dependencies:** `fastembed`, ONNX Runtime and NumPy, and a model file in the image. The image grows, and CI needs the model (cached) for the `on` mode.
- **Search results gain `match`.** Clients that ignore it keep working.
- **The index gains `records_vec`,** and the index volume gains `embeddings.db`. Both are derived, rebuildable and protected like the index.
- **The eval has two modes, more fictional cases (some in Portuguese) and a new answer eval.** The README and `eval/results.fictional.md` report both modes.
- **The similarity floor is a new number to maintain.** A model change needs a new calibration, and the near-miss cases are there to catch a bad one.
- **Ranking is less explainable.** A `semantic` result has no matched word to point at. The `match` field and the snippet are how the client explains it.
- **If the gates aren't met,** the flag stays off and this ADR records why, with the numbers. That is a valid result: it would confirm ADR 003's bet with evidence.

## Results (phase 2)

Measured on 2026-12-17, on the public fictional set (30 records after the write cases, 45 cases).

**Choices from phase 1.** `multilingual-e5-small`, fp32 ONNX file, through `fastembed`. Not the int8 file: it is the AVX-512 VNNI build, and the server CPU has no VNNI. `embeddinggemma-300m` is not adopted: on the server CPU it used 1793 MB of peak RSS, 5.4 s per record to index and 44 ms per query (p50), its 10/11 paraphrases against 9/11 is not "clearly more", and its licence would need its own decision. Fusion is **fill** by default: its MRR stayed at 0.981 at every floor, while RRF moved between 0.962 and 1.0. RRF stays in the code as `--semantic-fusion rrf`, as section 4 asks.

**Similarity floor: 0.848.** In the phase 1 sweep (fill, step 0.002), every gate passes for floors from 0.846 to 0.850. Below 0.846 the near misses stop being empty (the highest one sits at 0.845); above 0.850 paraphrases are lost. 0.848 is the middle of that window. It is a constant in `semantic.py` (`DEFAULT_FLOOR`) and can be set with `--semantic-floor`. The window is narrow, so the private run of phase 3 must confirm it before the flag is turned on.

**Retrieval eval, public set.**

| | `--semantic off` | `--semantic on` (fill, floor 0.848) |
|---|---|---|
| Gating cases | 34/34 | 34/34 |
| Scope violations | 0 | 0 |
| MRR | 0.981 | 0.981 |
| `no_answer` and empty cases | pass | pass, no result at all |
| Paraphrases, English | 0/3 | **1/3** |
| Paraphrases, Portuguese | 0/8 | 8/8 |

With `off`, search results are byte for byte the ones before this change (a golden test checks it), and results carry no `match` field.

**The English synonym target of section 5 (at least 2/3) is not met.** "skin specialist" (0.828) and "heartburn medicine" (0.809) sit below the highest near miss (0.845). Any floor low enough to find them turns at least four gating cases with an empty answer into wrong answers (30/34 at a floor of 0.82), and the floor is not lowered for them. CI gates the `on` mode on 34/34, 0 scope violations, MRR at least 0.981, and at least 2/3 of the 11 paraphrase cases in both languages (9/11 today). **Turning the flag on in production waits for the owner's decision on this gap.**

**Answer eval, level 1,** in CI on `eval/answers.fictional.yaml` (13 questions, 3 of them marked `needs_semantic`, gating only with `on`): 10/10 gating with `off`, 13/13 with `on`, 0 scope violations. Level 2 is not run yet.

**Cost, measured in a local Linux container** (the image of this repository, 4 CPUs; not the server). Two record sets: the 24 fictional examples, which are short, and 200 synthetic fictional notes of about 512 tokens each, generated for the measurement and not committed.

| Resource | `off` | `on` |
|---|---|---|
| RSS of the service after start, 24 short records | 70 MB | 891 MB (peak 930 MB) |
| RSS of the service after start, 200 records of about 512 tokens | 71 MB | 1011 MB (peak 1011 MB) |
| First indexing, 200 records of about 512 tokens | under 1 s | 30.8 s (154 ms per record) |
| Whole `search()`, p50 / p95, 200 records | 0.4 / 0.5 ms | 7.0 / 8.0 ms |
| Query embedding alone, p50 / p95 | - | 5.9 / 7.0 ms |
| Image size, sum of the layers (compressed) | 390 MB (128 MB) | 1.06 GB (475 MB): the model layer is 489 MB, and the Python layer grows from 96 to 275 MB (ONNX Runtime, NumPy, tokenizer), with the uv download cache no longer kept in it |

The RSS is **above the 300 to 600 MB estimate** of section 6, and the image grows by about 670 MB, above the 150 to 550 MB estimate. Most of it comes from loading the fp32 model (823 MB right after the load); indexing long records adds about 120 MB more. On the 24 short records, turning the ONNX memory arena off or changing the batch size changed it by less than 30 MB; that was not measured on long records. The phase 1 spike on the server measured 943 MB of peak RSS and 9.8 ms per query (p50). Two Brain services with the flag on would use about 1.9 GB. A smaller file (O4, 664 MB of peak RSS in the spike) is a separate decision with its own calibration.

## In production (2026-12-21)

- **Step 3 for the gateway backend.** On 2026-12-21 `brain-gateway` was started with `--semantic on`, on the image built from commit `1150224` of `main`. `multilingual-e5-small` is inside the image and runs offline. The floor is the default (0.848) and fusion is fill. `brain-public` stays keyword-only.
- **The English gap stays.** The flag was turned on with the English synonym target of section 5 still at 1/3.
- **Cost on the server.** The service's memory went from about 79 MB to about 850 MB. The image is 475 MB, against 128 MB before (compressed).
- **Rollback.** Start `brain-gateway` with `--semantic off` and recreate only that service ([runbook](../runbook.md#turning-hybrid-search-off)).
