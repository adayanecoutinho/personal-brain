# 022. Attachments through the gateway

- **Status:** Accepted, amended by [ADR 026](026-retire-brain-public-and-brain-private.md) (`brain-public` was retired on 2026-12-27)
- **Date:** 2026-12-11
- **Amends:** [ADR 021](021-gateway-backend-mode.md) (the gateway mode gets public file routes, and only those)
- **Builds on:** [ADR 018](018-attachments.md) (upload and download links), [ADR 019](019-attach-to-existing-record.md) (`attach_to_entry`), [ADR 011](011-domains-and-scopes.md) (domains and scopes), [ADR 007](007-no-content-in-logs.md) (no content in logs)

## Context

ADR 021 put the Brain behind the MCP gateway as `brain-gateway`. That service had no public route, so it refused `--uploads` and `--public-url`. The attachment tools stayed on `brain-public` (ADR 021, sections 1, 3 and 5).

So the one connector that reaches both backends cannot keep or open an original. Originals still need the old `brain-public` connector. `brain-public` cannot be retired while that is true.

The tools themselves do not need a new design. A link is a URL with a short-lived token (ADR 018). The phone opens it in a browser, outside the MCP session. So whoever serves the links needs a public HTTPS origin for two paths: `/upload/` and `/download/`. It does not need a public `/mcp`.

## Decision

### 1. Flags

- `serve --transport http --gateway` accepts `--uploads <folder>` and `--public-url https://<BRAIN_FILES_HOST>`.
- **The two go together.** One without the other is refused at start: the links point at the public URL, and the files wait in the uploads folder.
- **`--uploads` needs `--writable`.** The tools that claim an upload (`add_entry`, `attach_to_entry`) are write tools.
- **`--public-url` must start with `https://`.**
- **`--auth` is still refused.** The gateway does the OAuth login (ADR 021). The Brain never runs its own authorization server in this mode.
- **`BRAIN_UPLOADS_PEPPER` is required with `--uploads`.** It is the key of the token digests: at least 32 characters, its own value, never `brain-public`'s `TOKEN_PEPPER`. Without it the service does not start. The message names the variable and never prints the value. With `--uploads` it is also the key of the record references in the write events, as `TOKEN_PEPPER` is on `brain-public` (ADR 017). That replaces the ADR 021 line "write events from this service carry no record reference" when uploads are on.

### 2. What `brain-gateway` serves with `--uploads`

- **Tools:** `create_upload_link`, `create_download_link` and `attach_to_entry`, exactly as on `brain-public`: the same descriptions, annotations, limits and error codes. The `add_entry` description names them again, as it does on `brain-public`.
- **Routes:** `GET` and `POST /upload/{token}`, `GET /upload/done` and `GET /download/{token}`. They are the same code as on `brain-public` (`attachment_routes.py`), with the same headers, CSP, size limits, streaming and rate limit per prefix.
- **Its own uploads folder.** It never shares `brain-public`'s `/data/uploads`, so each service keeps its own `uploads.db`, its own pepper and its own hourly purge.

### 3. Two apps behind one port

- **A path dispatcher sits in front of the identity check.**
  - A path that starts with `/upload/` or `/download/` goes to a separate app. That app holds the four file routes and nothing else.
  - Every other path goes through the ADR 021 identity check, as before. That includes `/mcp`, `/health`, `/upload` without the slash, and `/uploadx`.
- **Default to the identity check.** A path the dispatcher does not know is guarded.
- **The file routes are never behind the assertion.** The token in the URL is the credential, as in ADR 018. A request with or without `X-Gateway-Assertion` is treated the same there.
- **The files app has no MCP route.** A path under `/upload/` or `/download/` that names `/mcp` gets 404 or 405 from the files app, never the MCP app. A raw `/upload/../mcp` stays in the files app too: the dispatcher reads the path as it arrives, and `{token}` never matches a `/`.
- **The MCP app has no file route.** The file routes are not registered on the MCP server, so `/mcp` behaves exactly as in ADR 021.
- **`BRAIN_MCP_ALLOWED_HOSTS` guards only `/mcp`.** It still lists only the internal host. A request for `/mcp` with the public files host gets 421 even with a valid assertion. The file routes answer on any host.
- **Proxy headers.** With `--uploads`, `FORWARDED_ALLOW_IPS` is read as on `brain-public`. The rate limit then sees the client, not the proxy. Without it, every client of the file routes shares one bucket. `scripts/check-deploy.py` warns about that.

### 4. Identity, subject and scopes

- **Uploads are bound to the assertion `sub`.** `create_upload_link` stores the `sub` of the verified assertion. `add_entry` and `attach_to_entry` claim an upload only with the same `sub`. A different `sub` gets `upload_not_received`, the same answer as an unknown upload.
- **An assertion without `sub` gets no upload link** (`insufficient_scope`). Two callers without a `sub` would otherwise share uploads.
- **Scopes,** checked here from the assertion even though the gateway checks them first (gateway ADR 002):

  | Tool | Needs |
  |---|---|
  | `create_upload_link` | `brain:<domain>:write` and `brain:<domain>:read` |
  | `attach_to_entry` | `brain:<domain>:write` and `brain:<domain>:read` of the record's domain |
  | `create_download_link` | `brain:<domain>:read` of the record's domain |

  A write scope of another domain does not help. A `training` write scope gives no `health` upload link.

### 5. Deploy

- **The proxy exposes only `/upload/` and `/download/`** of `brain-gateway`, on its own host. Example Traefik rule, with placeholders:

  ```
  Host(`<BRAIN_FILES_HOST>`) && (PathPrefix(`/upload/`) || PathPrefix(`/download/`))
  ```

  The trailing slashes matter: `PathPrefix(`/upload`)` would also match `/uploadx`.
- **`/mcp` stays internal.** The gateway reaches it on `mcp-internal`, and the assertion check still guards it. No proxy rule may name `/mcp`.
- **`brain-gateway` joins the proxy network** for the file routes, next to `mcp-internal`. It still publishes no port.
- `scripts/check-deploy.py` allows proxy labels on `brain-gateway` only with `--uploads`. Then every Traefik router rule may only use `PathPrefix(`/upload/`)` and `PathPrefix(`/download/`)`, optionally after `Host(...) &&`. Any other matcher, a mention of `/mcp`, a router without a rule (Traefik would give it its default `Host` rule, which covers every path), a path-rewriting middleware, a TCP or UDP router, or a non-Traefik proxy label fails the check. It also checks that `--uploads` comes with `--writable` and `--public-url`.

### 6. What this changes in ADR 021

- Section 1: `--gateway` no longer refuses `--uploads` or `--public-url`. It still refuses `--auth` and anything but `--transport http`.
- Section 3: the three tools are exposed when the service runs with `--uploads`. Without it they stay absent, and the `add_entry` description does not name them.
- Section 5: attachments no longer need `brain-public`. Once originals work through the gateway, `brain-public` can be retired in a later change. Until then it stays as the rollback.
- Consequences: the service may have a proxy label, for the file routes only. With `--uploads`, write events carry record references keyed by `BRAIN_UPLOADS_PEPPER`.

## Alternatives considered

- **The gateway proxies the file routes.** The gateway already has a public origin, so it could forward `/upload/` and `/download/` to the Brain on the internal network. Rejected. The gateway would need routes that know about one backend's files. It would carry 15 MB bodies and file downloads, and more surface on the most exposed service. The Brain already owns this code, its limits and its headers.
- **Keep attachments on `brain-public` only.** That is ADR 021 as it was. It keeps a second public service, with its own OAuth server, alive only for originals.
- **Reuse `TOKEN_PEPPER` or the gateway HMAC key as the uploads pepper.** Reusing `TOKEN_PEPPER` would tie the two services' secrets together. Reusing the HMAC key would mix two purposes, and a key rotation would break every open link. A separate pepper keeps each one to a single purpose.
- **Register the file routes on the MCP app and exempt them in the identity middleware.** Fewer lines, but the exemption would live inside the security check, and the MCP app would hold public routes. Two apps behind a dispatcher keep the guarded app unchanged.

## Consequences

- **Infra must:**
  - set `BRAIN_UPLOADS_PEPPER`;
  - give `brain-gateway` its own uploads volume;
  - add `--writable`, `--uploads` and `--public-url`;
  - add the proxy rule and the proxy network.
  The example compose file shows the layout.
- **The records volume becomes writable.** Uploads need `--writable`, so the records volume is mounted read-write. The ADR 021 rule about two writers on the same host applies.
- **On the gateway side, three more public names,** with per-tool scopes. Restart the gateway after the change:
  - `brain_create_upload_link`: `brain:<domain>:write`;
  - `brain_attach_to_entry`: `brain:<domain>:write`;
  - `brain_create_download_link`: `brain:<domain>:read`.
- **Revoking the gateway's links.** `personal-brain auth revoke-all` needs an auth database, and this service has none. A link lives 10 minutes and a staged file 30 minutes. To cut every link at once, stop `brain-gateway`.
- **One more public host.** It serves the file routes only. They are rate-limited per prefix, and their token is stored only as a digest.
