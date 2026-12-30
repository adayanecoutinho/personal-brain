# Key decisions

Five decisions shaped the system. Each one links to its architecture decision record (ADR), which has the full reasoning. The [ADR index](adr/README.md) lists all of them.

## 1. What an AI transcribes is pending until a person confirms it

[ADR 005](adr/005-pending-before-confirmed.md)

- **Context.** Vision models misread handwriting and doses. A misread dose presented as fact is the worst failure this system can have.
- **Decision.** Every record an AI adds enters as `pending`. It becomes `confirmed` only when the owner says so, and every search result and full record returns the status. Checklists of what was done are the one exception: the owner approves the items first, so they are saved as `confirmed` ([ADR 020](adr/020-tracking-what-was-done.md)).
- **Alternatives.** Trust the extraction: faster, and wrong in the cases that matter. Hide AI writes in an inbox: safer, but the assistant could not answer "what is waiting for my review?".
- **Trade-off.** Every captured record costs the owner a review step.
- **Consequence.** The last guard depends on the client model respecting the label. The server returns the status; it cannot force the model to mention it.

## 2. Git holds the truth and the index is disposable

[ADR 002](adr/002-git-repository-as-source-of-truth.md), [ADR 003](adr/003-sqlite-fts5-index.md)

- **Context.** Records lived on a laptop the phone could not reach, and later had to accept writes from chat.
- **Decision.** Markdown and YAML files in a private Git repository are the source of truth. SQLite FTS5 is a derived index, rebuilt from scratch and swapped in atomically.
- **Alternatives.** A database as the source: loses readable text and diffs. PostgreSQL full-text search: capable, but one more server to run, back up and monitor.
- **Trade-off.** Full rebuilds, and one write at a time under a lock on a single host, suit hundreds of records and one user, not a large multi-user system.
- **Consequence.** Every change can be read and reverted, and a damaged index can be deleted. Git history is not a backup, so there is a separate encrypted off-site one.

## 3. Measure keyword search first, then add vectors

[ADR 003](adr/003-sqlite-fts5-index.md), [ADR 013](adr/013-evaluation.md), [ADR 024](adr/024-hybrid-search-and-answer-evaluation.md)

- **Context.** Most early questions used known names. Study notes later brought conceptual questions whose words differ from the text.
- **Decision.** Ship keyword search, build an evaluation that keeps the failing paraphrases visible, and add embeddings only against written gates. The model, `multilingual-e5-small`, runs on the server's CPU.
- **Alternatives.**
  - An embedding API: rejected, because every record and query would leave the server.
  - A synonym list: fixes known misses only.
  - A larger model, `embeddinggemma-300m`: 10/11 paraphrases against 9/11, but 1793 MB of peak memory and 5.4 s to index each record.
  - Rank fusion (RRF): its MRR moved between 0.962 and 1.0 depending on the similarity floor, while filling only the empty slots kept 0.981 at every floor.
- **Trade-off.** Service memory went from about 79 MB to about 850 MB.
- **Consequence.** On the fictional set, Portuguese paraphrases went from 0/8 to 8/8. English went from 0/3 to 1/3, below the 2/3 target, and the owner turned it on knowing that gap. Lowering the similarity floor to 0.82 would have broken at least four required cases whose right answer is "nothing found".

## 4. Own tokens, with GitHub only as proof of identity

[ADR 015](adr/015-oauth-with-github-login.md), [ADR 021](adr/021-gateway-backend-mode.md), [ADR 026](adr/026-retire-brain-public-and-brain-private.md)

- **Context.** The phone app needs a remote server with OAuth. A mistake would expose health records.
- **Decision.** An embedded OAuth 2.1 authorization server with PKCE, tokens bound to the resource, one scope per domain and action, and pre-registered clients only. GitHub login confirms a single numeric account id.
- **Alternatives.** GitHub as the authorization server: its tokens are not bound to this service and its scopes do not describe these domains. A managed provider: puts a third party in the trust path. Open client registration: lets anyone create clients on a public route.
- **Trade-off.** The project owns security-sensitive code that a provider would otherwise maintain.
- **Consequence.** Access can be narrowed by domain and revoked. Before this existed, the service was reachable only through an SSH tunnel ([ADR 008](adr/008-tunnel-before-oauth.md)). Since 27 December 2026 the authorization server inside this service is not in production. The only public MCP entry is [mcp-gateway](https://github.com/adayanecoutinho/mcp-gateway), which runs the same login design and signs a short identity assertion for each call. This service checks the assertion and the scopes again and never receives the client's token.

## 5. The model fills fields; the server builds the file

[ADR 006](adr/006-read-only-tools-first.md), [ADR 017](adr/017-writes-from-chat.md)

- **Context.** Text in a document could instruct the model to write or confirm a record, or break the file format.
- **Decision.** Reads shipped first. Writes came later, with separate scopes. The server validates each field, creates the id and path, sets a new record to `pending` whatever the input says, and makes one commit per write. There is no general edit or delete tool.
- **Alternatives.** Let the model write the whole file: one injected line could create a confirmed record. A separate writer service: cleaner isolation, but more to operate for one user. A web confirmation page: removes the model from the loop, but adds a step on the phone each time.
- **Trade-off.** Corrections are less convenient, and confirmation relies on the client asking for approval on each call.
- **Consequence.** A bad write stays labelled and can be undone with `git revert`. Prompt injection is reduced, not eliminated.

## Other decisions worth knowing

| Decision | Why | ADR |
|---|---|---|
| One image, with its powers chosen at start | Login mode, writes and file links are start options. Without `--writable`, no write tool is offered. In production only `brain-gateway` runs, with writes on | [015](adr/015-oauth-with-github-login.md), [017](adr/017-writes-from-chat.md), [021](adr/021-gateway-backend-mode.md), [026](adr/026-retire-brain-public-and-brain-private.md) |
| Invalid records degrade gracefully | One broken file is reported as an error code and left out of search. The other records keep working, and the answers say that something is missing, so an empty result is not taken for "it does not exist". When a health or a training record can be missing, they also tell the assistant not to clear an activity, a medicine or a food | [012](adr/012-invalid-records-degrade-gracefully.md), [027](adr/027-serve-without-invalid-records.md) |
| Byte-preserving edits, with the server checking its own diff before each commit | A tool that appends or ticks a checkbox can never reformat or rewrite what I wrote | [019](adr/019-attach-to-existing-record.md), [020](adr/020-tracking-what-was-done.md) |

## What I would do differently

- **Write the evaluation set on day one.** The evaluation caught a real regression during the checklist feature (a checklist outranked the record it tracks), but it came after the first tools. With it from the start, every search change would have had a number from the first commit.
- **Design the write path with byte-level checks from the start.** Byte-preserving edits arrived in ADR 019. Earlier writes only created files, so it was safe, but retrofitting the rule cost a review cycle.
- **Plan human verification outside the AI.** If the assistant is the only window into the data, I can't catch it when it's wrong. A read-only file view for the owner came late; it should be part of the first design.
