# Public Brain access (OAuth)

For day-to-day operation (alerts, login problems, rollback, restore) see the [runbook](runbook.md).

**This mode is not in production.** `brain-public`, the service described here, was
retired on 2026-12-27, and so was `brain-private`, the service without a login. MCP
clients now reach the Brain only through the MCP gateway
([ADR 026](adr/026-retire-brain-public-and-brain-private.md), [deploy-gateway.md](deploy-gateway.md)).
The code is still in the repository, so this guide stays for anyone who wants to run
the Brain with its own OAuth login. Section 5 also describes writes, links, checklists
and the ownership of the data repository. Those parts apply to `brain-gateway` too,
except the commands that use `auth.db`.

This document lists the steps that only the owner of the data can take.
The code in this repository does not create a GitHub OAuth App, change DNS,
open a proxy route, or write secrets.

The layout of this mode is in `docker-compose.oauth.example.yml`: one service,
`brain-public`, which runs with `--auth` and has proxy labels. It is another
layout, not an add-on to `docker-compose.example.yml`. To run it next to
`brain-gateway`, add the service to the compose file you deploy
([deploy-gateway.md](deploy-gateway.md#running-another-mode-next-to-it)).

`scripts/check-deploy.py` checks the compose file you actually deploy. Use
`--stage private-only` while `brain-public` is deployed without proxy labels (no
`brain-*` service may have any), and `--stage public` once the route is meant to open:

```
python scripts/check-deploy.py --stage public <compose actually deployed>
```

If `brain-gateway` already has its file routes, no stage passes before the route of
`brain-public` opens. Use `--stage public`: the only expected failure is
`brain-public must have proxy labels`.

### The command of a Brain service

In every stage, a Brain service must run a plain command. The script fails with
`must run personal-brain serve as a plain command` if the command uses a shell
(`sh -c`, `bash`), or if a command in text form has quotes, redirections or other shell
syntax. It also refuses an option, or the value of `--transport`, that comes from a
variable. To fix it, write the command as a list, one item per word, as in
`docker-compose.oauth.example.yml`. The value of any other option may be a variable. A
command in text form accepts only a plain `${NAME}`; `${NAME:-default}` needs the list form.

```yaml
command:
  - personal-brain
  - serve
  - --transport
  - http
  - --host
  - 0.0.0.0
  - --records
  - /data/records
  - --db
  - /data/index/index.db
  - --auth
  - --auth-db
  - /data/auth/auth.db
  - --public-url
  - https://brain.example.invalid
```

The rule covers every `brain-*` service, even a helper that runs another program, and any
command that names `personal-brain` and `serve`, such as `rclone serve` on a path with that
name. If the service is not a Brain service, rename the service or the path.

### The service without a login

`brain-private` runs `serve` without `--auth` or `--gateway`, so it trusts every
caller that can reach it. It is not in production. The mode is for local use. If
you run it on a server, never give it a public route: reach it only from inside
the server or through an SSH tunnel. The layout is in
`docker-compose.private.example.yml`.

- **Check the compose file.** On its own, use `--stage private-only`. Next to
  `brain-gateway`, the default stage passes with a warning. In every stage,
  `scripts/check-deploy.py` fails if the service has proxy labels, runs with
  `--writable`, mounts anything read-write other than its index (`/data/index`),
  publishes a port outside the loopback address, or shares a network namespace
  (`network_mode`). It finds a service without a login by its command, whatever the
  service is called. It does not see a command hidden in a script file or in the image;
  `extends`; a renamed image or a `build` with no command and without both Brain volumes;
  or the image, the program or the word `serve` taken from a variable. Run it on the
  output of `docker compose config`, which resolves `extends` and the variables of the
  compose file. That output has the secrets in plain text: do not keep or share it, and
  delete it after the check.
- **Give it the same image as the other Brain services.** An older image leaves records
  in a newer format out of search. One from before
  [ADR 027](adr/027-serve-without-invalid-records.md) does worse: one such record makes
  the whole index rebuild fail, and the service keeps serving its previous index, without
  recent records and without saying so.
- **Check its last start.** The log must show `indexed`, and not
  `SERVING_PREVIOUS_INDEX`. `INDEX_NOTES_SKIPPED` means that it started without the
  invalid records: count them and fix them
  ([runbook](runbook.md#5-some-records-are-out-of-search)).
- **Check that it can read the head of the data repository.** If `git` fails inside
  the container, new commits are not picked up until a restart, and nothing in the log
  says so. This must print the same commit as the repository on the host:

  ```
  docker exec -e GIT_OPTIONAL_LOCKS=0 -e GIT_CONFIG_NOSYSTEM=1 \
    -e GIT_CONFIG_GLOBAL=/dev/null <container> git -C /data/records rev-parse HEAD
  ```
- **Keep its records mount read-only.** Re-creating the File Storage in Coolify can
  put it back to read-write. After any change to its storage, `docker inspect` must
  show `"RW": false` for `/data/records`.

## 1. GitHub OAuth App

Create a GitHub OAuth App with **no scopes** beyond the public profile.

- Homepage URL: the public origin you will use, for example `https://brain.example.invalid`.
- Authorization callback URL: `https://<your-subdomain>/oauth/github/callback`.

The callback of the former `brain-public` was removed from its App on 2026-12-27.
To bring that service back, add the callback to the same App again and keep the one
that `mcp-gateway` uses ([ADR 026](adr/026-retire-brain-public-and-brain-private.md#going-back)).

Copy the client id and the client secret into the server environment. They
must never be committed.

## 2. Subdomain and DNS

Choose a subdomain and point it at the existing reverse proxy. The public MCP
URL entered in Claude must be exact, path included (by default `/mcp`). Do
not redirect that URL to another host, or the `Authorization` header is lost.

## 3. Environment on the public container

Set these variables on `brain-public` only (see `.env.example` for placeholders):

- `GITHUB_CLIENT_ID`
- `GITHUB_CLIENT_SECRET`
- `ALLOWED_GITHUB_USER_ID` (the numeric GitHub user id, not the login name)
- `TOKEN_PEPPER` (a long random string)
- `FORWARDED_ALLOW_IPS`: the **subnet of the Docker network that `brain-public`
  shares with the reverse proxy**, in CIDR form. Find it with
  `docker network inspect <network>` and read `IPAM.Config[].Subnet`. Do not use
  the IP of the proxy container: it changes when the container is recreated, and
  with a stale value uvicorn stops trusting `X-Forwarded-For` without any
  warning, so every client falls back into one rate limit bucket. Never `*`. See
  section 7.

Pass `--public-url` (the public origin, no trailing slash) and `--auth-db`
(a persistent volume). The process refuses to start if any of these, or any of
the first four variables, is missing.

`/mcp` accepts only the `Host` of `--public-url` (with or without a port) and, when a
request has an `Origin` header, only the origin of `--public-url`. Anything else gets 421
(`Host`) or 403 (`Origin`). Server-side clients send no `Origin` and are not affected. The
reverse proxy must pass the original `Host` through (Traefik does by default). `/health`,
the OAuth routes and the file routes are not checked.

The process itself starts without `FORWARDED_ALLOW_IPS`, so `docker-compose.oauth.example.yml`
enforces it: it takes the value from `PROXY_SUBNET` with no default, and
`docker compose` refuses to start when that is unset. The placeholder
`192.0.2.0/24` in `.env.example` is a documentation range, not a real network.
`scripts/check-deploy.py` warns when `brain-public` does not set the variable.

### The `/data/auth` volume

The image creates `/data/auth` owned by uid 10001 (`brain`) with mode 700. A
**new, empty named volume** mounted at `/data/auth` inherits that owner and
mode on first use, so `docker-compose.oauth.example.yml` needs no preparation
container. Docker does not do this in these cases, and the volume then needs a
one-time `chown 10001` / `chmod 700`:

- a volume that already exists with other ownership (for example one created
  while an older image had no `/data/auth`);
- a bind mount of a host directory, which keeps the host owner;
- an orchestrator that creates the volume itself and does not copy the image
  contents (some Kubernetes volume types).

If the process cannot write `auth.db`, check the owner of `/data/auth` first.

The same applies to `/data/uploads` (originals waiting for `add_entry`, ADR 018):
the image creates it with owner 10001 and mode 700, and a new named volume
inherits that. Mount this volume only on `brain-public`; `brain-gateway` has its own.

## 4. Create the Claude client

On the server, with `TOKEN_PEPPER` already in the environment:

```
personal-brain auth create-client \
  --auth-db /data/auth/auth.db \
  --redirect-uri https://claude.ai/api/mcp/auth_callback \
  --max-scopes brain:health:read,brain:training:read
```

The command prints the client id and the client secret once. Put both in the
Claude connector's advanced settings. The server stores only a digest of the
secret.

## 5. Writes from chat (ADR 017, ADR 018, ADR 019, ADR 020)

In this mode `brain-public` writes, and so does `brain-gateway` when it runs with
`--writable` ([deploy-gateway.md](deploy-gateway.md)). In production only
`brain-gateway` does. `brain-public` runs with `--writable --uploads /data/uploads`,
mounts the data repository read-write at `/data/records`, and gets the
`/data/uploads` volume. `brain-private` keeps the repository `:ro`, without
`--writable` and without `/data/uploads`. `scripts/check-deploy.py` fails if
`brain-private` runs with `--writable` or mounts anything read-write other than
its index (`/data/index`). Without `--auth`, `--writable` over HTTP only starts
on `127.0.0.1` or `localhost`.

Every refusal listed under "Errors" below reaches the client as an MCP execution error: the
tool result has `isError: true` and its text is the same `{"error": "<code>"}` JSON as before.
The codes did not change. The MCP gateway in front of `brain-gateway` returns the backend's
result as it is, so `isError` reaches its clients too.

### One-time ownership change of the data repository

The process runs as uid 10001 and commits with the `git` CLI, so the data
repository (its `.git` folder included) must belong to uid 10001. Before
changing anything, write down:

- the current owner of the repository folder and its `HEAD`;
- every other reader of the repository (the backup, other scripts) and the
  user each one runs as.

Then, on the host:

```
chown -R 10001 <data repository>
```

A reader that runs as another user may now get `fatal: detected dubious
ownership` from its own `git`. Do not silence that with a global
`safe.directory = *`. Stop, and decide per reader (for example a
`safe.directory` entry for that one path in that user's config).

The server ignores global and system git configuration and hooks. It commits
with the author `Personal Brain <brain@localhost>` and the message
`add <id>` or `confirm <id>`. Each running service re-reads `HEAD` at most every 30
seconds, so commits from Obsidian or from another service show up without a
restart.

### Granting the write scopes

Existing clients keep their scopes. To let the Claude client write, change its
maximum scopes without creating a new secret:

```
personal-brain auth set-scopes \
  --auth-db /data/auth/auth.db \
  --client-id <client id> \
  --max-scopes brain:health:read,brain:health:write,brain:training:read,brain:training:write
```

It prints only `ok`. Every write scope needs the read scope of the same domain.
Then reconnect the connector in Claude. The consent page lists the write
scopes unchecked; check only the ones you want. `--domains` still caps
everything.

`set-scopes` only changes what the client may ask for next time. Tokens already
issued keep their scopes. **After removing a write scope, run
`personal-brain auth revoke-all`** so that no live token can still write.

### Upload and download links

- An upload link works for 10 minutes and for one file. It is used only when the
  file arrives whole and passes the checks; a cut, cancelled or refused upload
  frees the link for another try, up to 3 tries. A second POST while one is
  still receiving gets `upload_in_progress` (409); a try that has been receiving
  for more than 2 minutes counts as abandoned. Each try has a random attempt id
  and its own partial file (`.incoming-<upload id>-<attempt id>`); a try that lost
  its turn can neither stage a file nor free the link, and deletes only its own
  partial file. `add_entry` or `attach_to_entry` must claim
  the received file within 30 minutes; an unclaimed file is deleted by an
  hourly clean-up (so after 30 minutes, within the next hour).
- At most 5 upload links can be open per user, and uploads are refused with
  `staging_full` once `/data/uploads` holds 200 MB.
- A successful upload answers `303` to `/upload/done`, a static page that tells
  the user to go back to the chat and say "enviei". Reloading it never sends the
  file again. Opening a link that already received a file shows
  "Este link já recebeu um arquivo"; any other dead link says it expired.
- An `attachment.rejected upload_not_received` event carries one fixed reason:
  `no_boundary`, `no_file_part` (no file part, a second one, or a body that does
  not parse), `empty_file`, `truncated_body` or `client_disconnected`. Never a
  name, a size or content.
- `/upload/` and `/download/` are rate-limited like `/authorize`, per prefix.
- `personal-brain auth revoke-all --auth-db /data/auth/auth.db --uploads /data/uploads`
  also invalidates every open upload and download link and deletes unclaimed
  staged files (`--uploads` defaults to `/data/uploads` when it holds
  `uploads.db`).
- `revoke-all` and `set-scopes` never create a database. A wrong `--auth-db`, or
  an explicit `--uploads` folder without `uploads.db`, makes them exit `1` with
  "nothing was changed", before anything is revoked. `revoke-all` prints how
  many access and refresh tokens and how many upload and download links it
  revoked; when a session is active the token counts must be above zero, and `0`
  means the path is wrong.
- **The reverse proxy must not write access logs for `/upload/` or
  `/download/`.** The token is in the URL path; an access log would keep a
  working link for its lifetime.

### Attaching an original to an existing record

`attach_to_entry(id, attachments)` (ADR 019) takes 1 to 5 `upload_id` values and
adds the files to a record that already exists. It needs no new mount, flag or
scope: it runs only with `--writable --uploads`, it needs the write scope and the
read scope of the record's domain, and it uses the same write lock as `add_entry`.

- The record is read from the disk inside the lock, never from the index. It
  keeps its `review_status` and `confirmed_at`: a confirmed record stays confirmed.
- The files go to `<domain>/attachments/` with a name made by the server, the names
  join the `attachments` list, a link goes at the end of the body, and everything is
  one commit, `attach <id>`. A record holds at most 5 originals in total.
- The edit only adds lines, with the line ending of the file, and uses the same
  code as `migrate-attachments`. The server checks its own diff before the commit.
  A flow-style list (`attachments: [a, b]`) is refused with `unsupported_front_matter`.
  A file without a final newline keeps no final newline; only its old last line gains one.
- On any failure the record goes back byte for byte, the moved files are removed, and
  the uploads stay available until they expire (30 minutes after they arrived).
- Errors: `not_found`, `invalid_record`, `too_many_attachments`,
  `upload_not_received`, `upload_expired`, `upload_wrong_domain`,
  `unsupported_front_matter`, `insufficient_scope`, `commit_failed`.
- The log line is `attachment.attached ok`: no record reference, name, size or type.
- Check a real attach with `git show --numstat HEAD`: the record must show added lines
  and `0` removed (an empty `attachments:` line is the one that may be replaced).

### Tracking what was done

`track_items(id, items, status="open", date=None)` and `set_item_status(id, items, status, date=None, note=None)` (ADR 020) keep a checklist of what was asked and whether it was done, next to a `prescription`, `exam`, `encounter` or `follow_up`. They need no new mount, flag or scope: they run only with `--writable`, they need the write scope and the read scope of the record's domain, and they use the same write lock as `add_entry`. `open_items(before=None)` is a read tool: it needs only the read scope, and it is also registered without `--writable`.

- The tracked record is never touched. The checklist lives at `<domain>/tracking/<id>.md`, is created without overwriting, and is written as `confirmed` with `confirmed_at`. A second `track_items` on the same record appends items. Each write is one commit, `track <id>`.
- `items` on `track_items` is a list of `{text, kind}` (kind: `medication`, `exam`, `referral` or `other`), 1 to 20 per call and at most 30 per record. `text` is one line of at most 200 characters and must not contain `|`. `status` and optional `date` apply to every new item; the date is stored only when `status` is `done`, never invented.
- `set_item_status` addresses items by their 1-based position. Only those lines change (the marker and the optional `done:` and `note:` fields). The file keeps its line ending. The server checks its own diff before the commit. A `|` in a text or a note is refused.
- `read_entry` of a tracked record also returns a `tracking` summary with the number of items in each state (`open`, `done`, `wont_do`). `review_status` is unchanged: a pending record with every item `done` is still `pending`.
- Errors: `not_found`, `invalid_record`, `untrackable_type`, `too_many_items`, `invalid_item`, `item_not_found`, `invalid_status`, `invalid_date`, `insufficient_scope`, `commit_failed`.
- The log lines are `tracking.created <code>` and `tracking.updated <code>`: no record reference, item text or note.
- `pending` means the transcription has not been reviewed; `open` means the owner has not said the item was done. The two are not the same.

### Migrating existing originals

`personal-brain migrate-attachments --records /data/records --dry-run` prints
four counts and no names: records that would change, files linked, files no
record links to, and links to missing files. Without `--dry-run` it fills the
`attachments` field from the Obsidian links in one commit and changes only the
front matter.
Files are read and written as bytes: a CRLF record stays CRLF, a file without a
final newline keeps its last line, and the run aborts and restores the files if
any existing line would change. Check the result with `git show --numstat HEAD`:
every changed file must show added lines and `0` removed.

## 6. Opening the route

A later, separate change applies the public service and opens the proxy route.
That step is outside this document and happens only after a security review
and an explicit approval. `personal-brain auth revoke-all` signs every client
out without deleting the pre-registered client.

## 7. Rate limit

The public process applies a simple in-process sliding-window limit of 60
requests per minute on `/authorize`, `/token`, `/revoke`,
`/oauth/github/callback` and `/oauth/consent`, and on every path under
`/upload/` and `/download/` (one bucket per prefix). A request over the limit
receives `429` with `Retry-After: 60`. This is not a substitute for limits at
the reverse proxy.

Buckets:

- **`POST /token` and `POST /revoke`** are keyed by the OAuth client, not by
  address. The process reads the body (at most 16 KiB, `413` above) and takes
  the client credentials from `Authorization: Basic` or from the form. A request
  whose secret matches the registered client's (compared as a digest, in
  constant time) counts against that client's own bucket. Every other request,
  including a flood that knows the client id but not the secret, shares one
  unauthenticated bucket, so it cannot use up the owner's refresh. This holds
  even when `FORWARDED_ALLOW_IPS` is wrong.
- **Every other limited route** is keyed by the client address and the path (or
  the prefix, for `/upload/` and `/download/`).

Behind the proxy (Traefik in Coolify), every connection comes from the proxy's
address, so without more setup all clients share one address bucket and a client
with no token could use up the limit for the owner's own login, uploads and
downloads. `FORWARDED_ALLOW_IPS` (required, section 3) lists the addresses
uvicorn trusts for `X-Forwarded-For`. Set it to the **subnet of the Docker
network that `brain-public` shares with the proxy**, found with
`docker network inspect <network>` (`IPAM.Config[].Subnet`), not to the IP of
the proxy container, which changes when the container is recreated. The process
then passes `proxy_headers=True` and `forwarded_allow_ips=<value>` to uvicorn,
which reads the client address from `X-Forwarded-For` only when the request
comes from that subnet. Rules:

- **Never use `*`.** It would trust the header from any caller, and a client could pick
  its own bucket and dodge the limit. The process refuses to start with `*`.
- Without the variable the address buckets fall back to one bucket per peer
  address, and `X-Forwarded-For` is ignored. `scripts/check-deploy.py` warns when
  `brain-public` does not set it.
- The subnet should hold only the proxy and the Brain services. Any container on
  it could set `X-Forwarded-For` and pick its own bucket.
- The proxy must overwrite `X-Forwarded-For` (Traefik does) and the service must not
  be reachable except through the proxy.

