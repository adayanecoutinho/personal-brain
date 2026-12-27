# 026. Retire `brain-public` and `brain-private` from production

- **Status:** Accepted. The example compose file and `scripts/check-deploy.py` now follow this layout ([guide](../deploy-gateway.md#2-compose-service))
- **Date:** 2026-12-27
- **Amends:** [ADR 008](008-tunnel-before-oauth.md) (no service in production is reached through the SSH tunnel), [ADR 015](015-oauth-with-github-login.md) (neither the mode with its own login nor the private listener of section 6 is in production), [ADR 017](017-writes-from-chat.md) (`brain-gateway` is now the only service, and the only writer), [ADR 021](021-gateway-backend-mode.md) and [ADR 022](022-attachments-through-the-gateway.md) (`brain-public` is no longer kept running as the rollback), [ADR 024](024-hybrid-search-and-answer-evaluation.md) (hybrid search on `brain-public` is no longer a next step)

## Context

Three services ran from the same code, over the same records:

- **`brain-private`** came first (ADR 008). It asked for no login. It had no public route, and was reached only from inside the server or through an SSH tunnel. It was read-only.
- **`brain-public`** was the first way to reach the Brain from the phone. It runs its own OAuth server and its own public `/mcp` (ADR 015).
- **`brain-gateway`** came with ADR 021, behind the MCP gateway. `brain-public` stayed as the rollback until writes through the gateway were validated. ADR 022 moved originals to the gateway too, and left the retirement of `brain-public` for a later change.

That condition is met. Search, reads, writes and attachments go through the gateway, and each was validated in production in December 2026.

Keeping `brain-public` had a cost:

- a second public `/mcp` and a second OAuth server in front of the same records;
- a second service that writes the same repository.

Every OAuth fix also has to be checked in two projects (ADR 021, section 5). Stopping the service does not end that cost, because its code stays in the repository.

Keeping `brain-private` had a cost too. Nobody used it, it was out of date, and it was one more service without a login to maintain in front of health records.

## Decision

- **`brain-public` is out of production since 2026-12-27.** Its tokens were revoked, its container was removed, and its callback address was removed from the GitHub OAuth App. The App itself stays, because the login of `mcp-gateway` uses it.
- **`brain-private` is out of production since 2026-12-27.** Its container was removed.
- **`brain-gateway` is the only Brain service in production.** MCP clients reach it through `mcp-gateway`, on an internal network. There is no other way in for an MCP client, public or private.
- **The file routes do not change.** `/upload/` and `/download/` of `brain-gateway` stay public, and nothing else of that service does (ADR 022).
- **The uptime check on the server was turned off too, and the external check that received its pings was paused.** It covered only the public URLs of `brain-public`. The external monitor of `mcp-gateway` is a separate check and stays on.
- **The volumes and the configuration of both services were kept,** so each change can be undone.
- **The code of both modes stays.** The mode without a login (`serve` without `--auth` or `--gateway`) is for local use. The mode with its own login is `serve --auth`.

## Going back

Each service can come back without the other. Use the current image for both: an older one reports the records under `studies/` as invalid (ADR 023).

**`brain-public`:**

1. Put its saved configuration back.
2. Start the service. Check that `/health` answers `200` and that `POST /mcp` without a token answers `401`.
3. Add its callback address to the GitHub OAuth App again. Do not remove the one that `mcp-gateway` uses.
4. Turn the uptime check on again, both the timer on the server and the paused check in the external service.
5. Sign in again from the MCP client. The old tokens were revoked and do not come back.

With `brain-public` back, two services write the same repository. The rule of ADR 021, section 5, applies again: both must use the same volume on the same host.

**`brain-private`:**

1. Put its saved configuration back, with the records mounted read-only and no public route.
2. Start the service. Its index is rebuilt from the records at start.
3. Do the checks in the [guide](../deploy-oauth.md#the-service-without-a-login) before relying on it.

## Alternatives considered

- **Keep `brain-public` running as a standby.** If only the gateway fails, the phone would still have a way in. The cost is a second public login in front of health records, kept up to date for a path that is not used day to day.
- **Keep `brain-private` as the way in when the gateway fails.** It would work only from the owner's computer and only for reads. It also has to be recreated with every new image, or it can miss recent records. An emergency path that nobody uses is easy to leave out of date, and this one was.
- **Remove the code in the same change.** Less code to maintain. But going back would then need an older version of the code, and the decision to stop a service is separate from the decision to delete a mode. Left out.

## Consequences

- One public `/mcp`, one OAuth login and one writer in production.
- **There is no other search path.** If `mcp-gateway` or `brain-gateway` fails, the Brain cannot be searched from the phone or from the computer until that service is back or a retired one is restored. The external monitor does not detect a stopped `brain-gateway`.
- **The files can still be read without the Brain.** While the server is up, the read-only SFTP view of the data repository does not depend on `mcp-gateway` or `brain-gateway`. It shows files. It does not search.
- **Stopping `brain-gateway` now takes the Brain offline for every MCP client.** Before, the other two services kept serving.
- **One check is left.** The external monitor calls the public health endpoint of `mcp-gateway` every 5 minutes. It was tested on 2026-12-23 with an outage and a recovery, and both e-mails arrived. It does not detect a stopped Brain behind the gateway or a login problem. The old check did not cover `brain-gateway` either, so that gap is not new.
- **The CLI and the private evaluation do not need `brain-private`.** `personal-brain search` reads a local index that `personal-brain build` creates from the records, and the evaluation builds a temporary one. Neither goes through a running service.
- **OAuth fixes are still checked in both projects.** The code of the mode with its own login stays, so the rule of ADR 021, section 5, holds until that code is removed.
- **Nothing cleans the kept uploads volume of `brain-public`.** The purge of files that no record claimed runs inside the service (ADR 018), so it stopped with it. A file left in that volume is no longer deleted by itself. The volume has to be checked by hand.
- **The kept index volumes hold record text.** They are derived from the records and are rebuilt at start, so they can be deleted without losing the way back.
- **The kept volumes and configuration of `brain-public` include secrets.** They stay until a later decision to remove the mode. The secrets used only by this service are revoked at that point. A credential that another service also uses is not.
- The example compose file still includes both services, and `scripts/check-deploy.py` still requires both in its default stage. On a layout with only `brain-gateway`, that stage reports `missing service: brain-private` and `missing service: brain-public`.
- **Reversibility: cheap** while the volumes and the configuration are kept.

## Not in this decision

- Removing the code of the mode with its own login (`serve --auth`) or of the mode without a login. Both stay in the repository, with their tests and their [setup guide](../deploy-oauth.md).
- Deleting the kept volumes and configuration.
- Changing the example compose file and `scripts/check-deploy.py` to the new layout.
