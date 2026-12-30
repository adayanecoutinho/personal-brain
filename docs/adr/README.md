# Architecture Decision Records

Each ADR records one decision: the context, what was decided, the alternatives considered and the consequences. ADRs are immutable once accepted; a change of direction is a new ADR that supersedes the old one.

| # | Decision | Status |
|---|---|---|
| [001](001-python-and-official-mcp-sdk.md) | Python and the official MCP SDK | Accepted |
| [002](002-git-repository-as-source-of-truth.md) | A Git repository on the server is the source of truth | Accepted |
| [003](003-sqlite-fts5-index.md) | SQLite FTS5 as a rebuildable index, before embeddings | Accepted, amended by 014 and 024 |
| [004](004-markdown-yaml-records.md) | Records as Markdown with YAML front matter | Accepted, amended by 011 |
| [005](005-pending-before-confirmed.md) | Pending before confirmed | Accepted |
| [006](006-read-only-tools-first.md) | Read-only tools first | Accepted |
| [007](007-no-content-in-logs.md) | No record content or query terms in logs | Accepted |
| [008](008-tunnel-before-oauth.md) | Tunnel-only access until OAuth exists | Accepted, amended by 015 and 026 |
| [009](009-public-code-private-data.md) | Public code, private data | Accepted |
| [010](010-container-deployment.md) | Container deployment over Streamable HTTP | Accepted |
| [011](011-domains-and-scopes.md) | Domains and per-client scopes | Accepted, amended by 015, 020, 023 and 027 |
| [012](012-invalid-records-degrade-gracefully.md) | Invalid records degrade gracefully and are reported as codes | Accepted, amended by 027 |
| [013](013-evaluation.md) | Retrieval evaluation with a fictional twin of the private set | Accepted |
| [014](014-prefix-matching-and-filters.md) | Prefix matching, period and status filters | Accepted |
| [015](015-oauth-with-github-login.md) | Remote access with OAuth 2.1 and GitHub login | Accepted, amended by 016, 021 and 026 |
| [016](016-refresh-grace-without-stored-tokens.md) | Refresh grace window without stored tokens | Accepted |
| [017](017-writes-from-chat.md) | Writes from chat: add_entry and confirm_entry | Accepted, amended by 018, 019, 020, 021, 026 and 027 |
| [018](018-attachments.md) | Original files: upload and download links | Accepted, amended by 019 |
| [019](019-attach-to-existing-record.md) | Attach an original to an existing record | Accepted |
| [020](020-tracking-what-was-done.md) | Tracking what was done: a checklist next to the record | Accepted, amended by 023 and 027 |
| [021](021-gateway-backend-mode.md) | Gateway backend mode with signed identity | Accepted, amended by 022 and 026 |
| [022](022-attachments-through-the-gateway.md) | Attachments through the gateway | Accepted, amended by 026 |
| [023](023-studies-domain.md) | A studies domain for study notes | Accepted |
| [024](024-hybrid-search-and-answer-evaluation.md) | Hybrid search and answer evaluation | Accepted, amended by 026 |
| [025](025-documentation-site.md) | A documentation site with Starlight on GitHub Pages | Accepted |
| [026](026-retire-brain-public-and-brain-private.md) | Retire `brain-public` and `brain-private` from production | Accepted |
| [027](027-serve-without-invalid-records.md) | Serve the valid records and say what is missing | Accepted, amended on 2026-12-29 and 2026-12-30 |
