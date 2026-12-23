# Runbook

Short, practical steps for the person who runs this service alone. Every section
answers three questions: how you notice, what to check first, and what to do.

Placeholders used below: `<public origin>` (the public HTTPS address),
`<public service>` and `<private service>` (the two containers described in
[deploy-oauth.md](deploy-oauth.md)), `<data repository>` (the Git repository
that holds the records) and `<backup tool>` (the restic repository and its
password, kept outside this repository). Nothing here holds a real address,
identifier or secret.

Two services can write records: `<public service>`, and `brain-gateway`
([deploy-gateway.md](deploy-gateway.md)) when it runs with `--writable`. A lock
file in the `.git` folder of the data repository makes them commit one at a time
([ADR 021](adr/021-gateway-backend-mode.md#5-transition-from-brain-public)).
Below, "the writers" means every service that runs with `--writable`.
`<private service>` never writes.

Two rules apply to every section:

- Logs and checks never include record content, query terms, file names or
  tokens ([ADR 007](adr/007-no-content-in-logs.md)). Do not paste any of those
  into a ticket, a chat or a pull request while debugging.
- Do not publish, restart the platform or restore during a backup window. Look up
  your backup schedule first; a publication that overlaps a backup can leave the
  backup with a half-written state.

## 1. The downtime alert fired

**How you notice.** An uptime monitor sends an e-mail. It is a small timer on the
host that, every 5 minutes, calls two public URLs through DNS and the reverse
proxy (no shortcut to the container) and pings an external check:

- `GET /health` must return `200`;
- `POST /mcp` with no token must return `401`. That proves both the app and its
  authentication answer.

If both pass it pings the check. If one fails it pings the check's `/fail` URL.
The check expects a ping every 5 minutes and waits 10 more before it alerts, so
two different alerts exist:

- **Failure signal received:** the host is alive and the timer ran, but an
  endpoint answered the wrong code. Go to "Check first".
- **No ping at all for 10+ minutes:** the host, the timer or its network is down.
  Check the host first (can you log in, is it up, is the timer enabled), then
  continue below.

**Check first.** From a machine outside the host, read only the status codes:

```
curl -s -o /dev/null -w '%{http_code}\n' https://<public origin>/health
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{}' https://<public origin>/mcp
```

| `/health` | `/mcp` without token | Likely cause |
|---|---|---|
| timeout or TLS error | same | DNS, certificate or reverse proxy down, or the host is unreachable |
| `502`, `503` or `404` from the proxy | same | the container is stopped or unhealthy, or the proxy lost the route |
| `200` | `401` | the service is fine; the monitor itself failed (see the monitor steps below) |
| `200` | anything else, above all `200` | **stop here.** Authentication is not enforced. Do not leave the route open; check that `<public service>` runs with `--auth` (see [deploy-oauth.md](deploy-oauth.md)) |

**Steps.**

1. Container state: `docker ps --filter name=<public service>` and
   `docker inspect -f '{{.State.Health.Status}}' <container>`. A container that
   restarts in a loop usually shows why in `docker logs --tail 50 <container>`.
   The logs hold events only, never content.
2. If the container is unhealthy after a publication, roll back
   ([section 3](#3-rolling-back-a-publication)) instead of restarting in a loop.
3. Reverse proxy and route: confirm the proxy container is running and that the
   route label of `<public service>` still exists. `<private service>` must have
   no route at all.
4. TLS: `curl -vI https://<public origin>/health 2>&1 | grep -i -E 'expire|issuer|subject'`.
   An expired or missing certificate is a proxy or ACME problem, not an app one.
5. DNS: `dig +short <public origin>` must return the server address you keep in
   your private notes.
6. The monitor itself: `systemctl status <monitor timer>` and its journal. A line
   per run holds only the two HTTP codes and the result. A wrong code in the line
   is real; `ping=delivery-failed` means the external check could not be reached.
7. After the fix, wait for the next run (at most 5 minutes) or start the monitor
   service once by hand. The external check goes back to "up" after one success.

## 2. Login stopped working

**How you notice.** The Claude connector asks you to sign in again, the browser
shows an error on `/authorize` or on the callback, or the connector shows the
server as unauthorized while `/health` is `200`. The server writes only these
event names (no names, no tokens, no content): `auth.login.denied`,
`auth.login.ok`, `auth.token.refreshed`, `auth.refresh.reuse_revoked` and
`auth.client.unknown`.

**Check first.**

1. `/health` is `200` and `POST /mcp` without a token is `401` (section 1). If not,
   fix that before anything else.
2. `docker logs --tail 100 <public service>` and look only at the auth event
   names above:
   - `auth.login.denied`: the GitHub account is not the allowed one;
   - `auth.client.unknown`: the connector uses a client id the server does not know;
   - `auth.refresh.reuse_revoked`: an old refresh token was reused after the grace
     window and its whole family was revoked on purpose.

**Steps.**

1. **GitHub OAuth App.** It must still exist, with the callback
   `https://<public origin>/oauth/github/callback`, and the client secret in the
   container environment must be the current one. `ALLOWED_GITHUB_USER_ID` is the
   numeric user id, not the login name.
2. **The `/data/auth` volume.** If the process cannot write `auth.db`, check the
   owner of `/data/auth` first: it must be uid 10001 with mode 700. A volume that
   already existed with another owner, a bind mount, or a volume created by an
   orchestrator needs a one-time `chown`/`chmod` (see
   [deploy-oauth.md](deploy-oauth.md#the-dataauth-volume)). Never fix it by
   turning authentication off.
3. **How refresh works** ([ADR 015](adr/015-oauth-with-github-login.md),
   [ADR 016](adr/016-refresh-grace-without-stored-tokens.md)):
   - access token: 1 hour; refresh token: 30 days, rotated on every use;
   - a repeated refresh with the previous token inside 60 seconds issues a new
     pair in the same family, and both pairs work during that window;
   - after 60 seconds, reusing an old refresh token revokes the whole family on
     purpose, and the client has to sign in again.
4. **When to redo the consent** (reconnect the connector in Claude):
   - the client was unused for more than 30 days;
   - `auth.refresh.reuse_revoked` appeared, or you ran `personal-brain auth revoke-all`;
   - you changed scopes with `set-scopes` (the consent page lists write scopes
     unchecked; check only the ones you want);
   - `auth.db` was lost or the volume was recreated. In that case also create the
     client again (section 4 of [deploy-oauth.md](deploy-oauth.md)), because the
     pre-registered client lived in that database.
5. After removing a write scope, run `personal-brain auth revoke-all` so that no
   live token can still write.
6. **Reading the `revoke-all` output.** The command prints how many live access
   and refresh tokens it revoked (and, with uploads, how many upload and download
   links). If a client was signed in, the token counts must be above zero; `0`
   while a session is active means you pointed at the wrong database. A path that
   does not exist (`--auth-db`, or an explicit `--uploads` without `uploads.db`)
   makes the command exit `1` with "nothing was changed": it never creates an
   empty database. Fix the path and run it again.

## 3. Rolling back a publication

**How you notice.** After a publication, a container is unhealthy, `/health` is
not `200`, `POST /mcp` without a token is not `401`, or a tool behaves wrongly.

**Check first.** Whether the data repository changed. A rollback replaces code;
it never touches records. Read the head as the service user, without taking
locks:

```
GIT_OPTIONAL_LOCKS=0 git -C <data repository> rev-parse HEAD
```

**Before every publication (so a rollback is possible):**

1. Save the compose file that is deployed, with a date in its name, outside this
   repository.
2. Write down the image tag or commit that is running:
   `docker inspect -f '{{.Config.Image}}' <container>` for every service,
   `brain-gateway` included.
3. Write down the data repository `HEAD` (command above).
4. Do it outside the backup windows.
5. If the new version changes `auth.db` or `uploads.db`, read its ADR for
   downgrade notes and keep a copy of the `/data/auth` volume first.

**Steps.**

1. Redeploy the saved image tag or commit, or start the saved compose file, for
   the service that broke. Roll back one service at a time.
2. Do not delete volumes. The data repository, `/data/auth` and `/data/uploads`
   stay as they are.
3. Checks after the rollback:
   - `/health` is `200` and `POST /mcp` without a token is `401`;
   - every container reports `healthy`;
   - `python scripts/check-deploy.py <compose actually deployed>` passes (use
     `--stage private-only` while the route is meant to stay closed);
   - `docker inspect` on `<private service>` shows `"RW": false` for
     `/data/records`;
   - the data repository `HEAD` equals the one written down before, or is a
     descendant of it (`git merge-base --is-ancestor <written down> HEAD`) when a
     writer committed in the meantime. Anything else is a failure;
   - the uptime check is back to "up" within 5 minutes.

### Rolling back the gateway backend

`brain-gateway` ([ADR 021](adr/021-gateway-backend-mode.md),
[deploy-gateway.md](deploy-gateway.md)) is the Brain behind the MCP gateway. Its
`/mcp` has no public route, so the checks above do not reach it. With `--uploads`
([ADR 022](adr/022-attachments-through-the-gateway.md)) only its file routes,
`/upload/` and `/download/`, are public. Stopping it also cuts every open upload
and download link of this service at once.

- **How you notice.** Brain tools fail through the gateway connector, the
  container is unhealthy, or a `POST /mcp` without the assertion, from the
  internal network, does not answer `401`. A `200` there means the identity check
  is not running: stop the service at once.
- **Steps.** Stop it with `docker compose stop brain-gateway`, then remove or
  disable the Brain backend on the gateway side. `brain-public` is untouched and
  keeps serving its connector. Do not delete volumes; commits written through the
  gateway stay in the data repository.

### Turning hybrid search off

Since 2026-12-21 `brain-gateway` runs with `--semantic on`
([ADR 024](adr/024-hybrid-search-and-answer-evaluation.md#in-production-2026-12-21)).
The model makes it use about 850 MB of memory, against about 79 MB without it.

- **When.** Memory runs short on the server, the service is slow to start or
  unhealthy after a deploy, or search through the gateway returns loose matches
  that keyword search would not.
- **Steps.** Change the flag in the service's command to `--semantic off` and
  recreate only `brain-gateway`. The other services are untouched. Search goes back
  to keyword-only and results no longer carry `match`.
- **Afterwards.** `embeddings.db` in the index volume is no longer used. It is
  derived data: leave it, or delete it. Nothing in the records changes.

## 4. Restoring the backup

**How you notice.** The data repository is missing or corrupted, a record
disappeared, or it is time for the restore drill. Run the drill on a schedule: a
backup that was never restored is not a backup.

**From where.** The encrypted off-site copy (a restic repository in cloud
storage) is the source for a full test. The local copy on the server is faster
and covers the common case. The password for the restic repository is not in this
repository or on the host's shell history; get it from your password manager.

**How long.** Reference run on 30/11/2026 with a 55.8 MB archive:

| Stage | Time |
|---|---|
| Listing the snapshots in the off-site copy | 24 s |
| Download of the snapshot | 58 s |
| Extraction | 0.3 s |
| `git fsck --full` | 1 s |
| Checksum comparison against production | 3 s |
| Index rebuild | under 1 s |

From the start of the download to a ready index: 64 s. Almost all of it is the
download, so it grows with the size of the backup. Measure again when the
repository grows.

**Steps (a test, with production untouched).**

1. Work in a new temporary folder outside `<data repository>`, mode 700. Never
   restore into the production path to "see what is there".
2. Read the snapshots without taking a lock: `restic snapshots --no-lock`. Note
   the short id and date of the one you restore. Do not run `forget`, `prune` or
   `unlock` during a test.
3. Restore the archive of the data repository (`restic dump <id> <archive path> >
   archive.tar.gz`, `--no-lock`) and extract it into the temporary folder.
4. Run the checks in disposable containers with `--network none`:
   - `git fsck --full` reports nothing;
   - the restored `HEAD` equals the production `HEAD`, or is an ancestor of it
     (`git merge-base --is-ancestor <restored> <production>`) when production
     committed after the snapshot. Anything else is a failure;
   - compare the `sha256` of every versioned file (`git ls-tree -r` on both sides)
     and record only counts: total, `.md`, attachments, equal, different;
   - rebuild the index from the restored folder, mounted read-only, in a
     disposable container of the deployed image: `personal-brain build`. Record the
     number of indexed records and the non-fatal error codes.
5. Delete the temporary folder and the containers, and confirm with `ls` and
   `docker ps -a` that nothing is left. Keep only counts, hashes and times in any
   report.

**Bringing a restored repository back to production** (only when production
really lost data):

**Commits made after the snapshot are lost by the restore.** The restored
repository stops at the snapshot. Every record written in production after it
exists only in the damaged folder. Recover those commits from that folder (step
6) before any service writes again.

1. Stop all the writers: `<public service>`, and `brain-gateway` when it runs
   with `--writable`. Stopping only one leaves the other committing. The write
   lock does not protect a restore: it lives inside the `.git` folder that is
   being replaced, and the commands below do not take it. Confirm with
   `docker ps` that they are stopped before step 2, and keep them stopped until
   step 8. Stopping `brain-gateway` also cuts its open upload and download links.
   `<private service>`, and a `brain-gateway` without `--writable`, mount the
   repository read-only and can stay up until step 8.
2. Move the damaged folder aside to `<moved-aside folder>`. Do not delete it
   until step 6 is checked: it holds the only copy of the commits made after the
   snapshot. If it still reads, write down its `HEAD` as `<old HEAD>`, as the
   service user (`GIT_OPTIONAL_LOCKS=0 git -C <moved-aside folder> rev-parse
   HEAD`).
3. Put the restored repository in place, with its `.git` folder.
4. `chown -R 10001 <data repository>`. The process runs as uid 10001 and commits
   with `git`, so the repository must belong to it.
5. As the service user, with `GIT_OPTIONAL_LOCKS=0`: `git status` prints nothing
   and `rev-parse HEAD` is the commit you expect. Write it down as
   `<restored HEAD>`. `find <data repository> -not -user 10001` prints nothing.
6. Recover the commits made after the snapshot. Run every command as the service
   user (uid 10001), never as root, so new objects and refs stay owned by uid
   10001:

   ```
   cd <data repository>
   export GIT_OPTIONAL_LOCKS=0
   git fetch <moved-aside folder> HEAD     # no remote is added
   git log --oneline HEAD..FETCH_HEAD      # the commits the snapshot lacks
   git merge --ff-only FETCH_HEAD
   ```

   - If `git log` prints nothing, nothing was lost; go to step 7.
   - If `--ff-only` refuses, the restored `HEAD` is not an ancestor of the old
     one. Cherry-pick the listed commits, oldest first
     (`git cherry-pick <commit>...`). Give git the same committer identity the
     service uses if it asks for one.
   - If the moved-aside folder is too damaged to fetch from, try
     `git -C <moved-aside folder> bundle create <file> HEAD` and fetch from the
     bundle (`git fetch <file> HEAD`). If that fails too, copy the lost record
     files from its working tree and commit them as the service user.

   Then check:
   - `git merge-base --is-ancestor <restored HEAD> HEAD` succeeds: the restored
     history is kept;
   - after a fast-forward, `git merge-base --is-ancestor <old HEAD> HEAD`
     succeeds: every lost commit is back;
   - after a cherry-pick, `git cherry HEAD FETCH_HEAD` prints no line starting
     with `+`;
   - `git fsck --full` reports nothing and `git status` prints nothing;
   - `find <data repository> -not -user 10001` still prints nothing.

   Only after these checks may `<moved-aside folder>` be deleted.
7. Restart the systemd unit that serves the read-only SFTP view of the data
   repository. Its bindfs mount keeps following the folder that was moved aside
   until it restarts. The unit name and its install notes live in the private
   ops repository. Check that the SFTP view lists the restored files, including
   the recovered ones.
8. Only when the checks in steps 5 to 7 pass, bring the services back,
   read-only ones first:
   - Restart `<private service>`, and `brain-gateway` if it runs without
     `--writable`. If the mount of the data repository is a folder on the host,
     a service that stayed up may still follow the folder that was moved aside; a
     restart is harmless for a read-only service. The index is rebuilt on start.
     Wait until they are `healthy`.
   - Start the writers stopped in step 1.
   - Check `/health` and `POST /mcp` without a token (`401`) on
     `<public service>`, `POST /mcp` without the assertion (`401`) on
     `brain-gateway` from the internal network
     ([deploy-gateway.md](deploy-gateway.md#3-healthcheck)), and that every
     service is `healthy`.
9. The data repository has no remote and never goes to GitHub
   ([ADR 009](adr/009-public-code-private-data.md)). The backup is its only
   second copy; take a fresh backup after the restore.

## 5. Lessons learned

- **Never run `git` as root in the data repository.** Even a read can rewrite the
  index and leave files owned by root, which the service (uid 10001) can then no
  longer write. Use `GIT_OPTIONAL_LOCKS=0`, or run as the service user. Check with
  `find <data repository> -not -user 10001`, which must print nothing.
- **Re-creating the File Storage in Coolify can reset the mount mode.** Doing it
  through the interface for the mount of the data repository on `<private service>`
  puts it back to read-write. After any change to that service's storage, run
  `docker inspect` and confirm `/data/records` shows `"RW": false`. A file created
  there must fail with "Read-only file system".
- **Do not publish during backup windows.** A publication restarts containers and
  can collide with the backup's own checks of the services.
- **The index rebuilds by itself.** It is rebuilt when the service starts and you
  can rebuild it by hand with `personal-brain build` (also in a disposable
  container against a restored copy). It is derived data: losing it never loses
  records, and it is not part of the backup. With `--semantic on`, the index volume
  also holds `embeddings.db`, the vector cache (ADR 024). It is derived too, and
  it is health data: keep it out of the backup and out of any copy, and delete it
  whenever you like; the next start embeds every record again.
- **Not every git error is a reason to loosen git.** A reader that runs as another
  user may print `fatal: detected dubious ownership` after the ownership change.
  Do not fix it with a global `safe.directory = *`; allow that one path for that one
  user, or pass `-c safe.directory=<path>` for a single read.