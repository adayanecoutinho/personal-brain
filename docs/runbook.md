# Runbook

Short, practical steps for the person who runs this service alone. Every section
answers three questions: how you notice, what to check first, and what to do.

In production, MCP clients reach the Brain only through `mcp-gateway`, which calls
`brain-gateway` ([deploy-gateway.md](deploy-gateway.md)). It is the only Brain
service in production. `brain-public`, with its own OAuth login, and
`brain-private`, without a login, are out of production since 2026-12-27
([ADR 026](adr/026-retire-brain-public-and-brain-private.md)). Steps that
apply only to `brain-public` say so.

Placeholders used below: `<gateway health URL>` (the public health endpoint of
`mcp-gateway`), `<data repository>` (the Git repository that holds the records) and
`<backup tool>` (the restic repository and its password, kept outside this
repository). `<public service>` and `<public origin>` are the container and the
public HTTPS address of the mode with its own login
([deploy-oauth.md](deploy-oauth.md)). Nothing here holds a real address, identifier
or secret.

One service can write records in production: `brain-gateway`, when it runs with
`--writable`. A lock file in the `.git` folder of the data repository makes writers
commit one at a time
([ADR 021](adr/021-gateway-backend-mode.md#5-transition-from-brain-public)).
Below, "the writers" means every service that runs with `--writable`, so also
`<public service>` if it is ever brought back.

Two rules apply to every section:

- Logs and checks never include record content, query terms, file names or
  tokens ([ADR 007](adr/007-no-content-in-logs.md)). Do not paste any of those
  into a ticket, a chat or a pull request while debugging.
- Do not publish, restart the platform, restore, commit by hand to the data repository
  or start a disposable container during a backup window. Look up your backup schedule
  first; a change that overlaps a backup can leave the backup with a half-written state.

## 1. The downtime alert fired

**How you notice.** You get an e-mail from the external monitor. It runs outside the
host and calls `<gateway health URL>` every 5 minutes. It was tested on 2026-12-23
with an outage and a recovery, and both e-mails arrived.

**What it does not cover.** It calls only `mcp-gateway`, so it does not detect a
stopped Brain behind it or a login problem. You notice those when the Brain tools
fail in the client while `<gateway health URL>` still answers. For a login problem,
go to [section 2](#2-login-stopped-working). For a stopped Brain, start at step 4
below.

The older uptime check, a timer on the host that called `<public service>`, was
turned off together with that service.

**Check first.** From a machine outside the host, read only the status code:

```
curl -s -o /dev/null -w '%{http_code}\n' <gateway health URL>
```

| Answer | Likely cause |
|---|---|
| timeout or TLS error | DNS, certificate or reverse proxy down, or the host is unreachable |
| `502`, `503` or `404` from the proxy | `mcp-gateway` is stopped or unhealthy, or the proxy lost the route |
| `200` | `mcp-gateway` answers now. If the Brain tools still fail, go to step 4 |

**Steps.**

1. Host: can you log in, and is it up? Then confirm that the reverse proxy container
   is running and that the route of `mcp-gateway` still exists.
2. TLS: `curl -vI <gateway health URL> 2>&1 | grep -i -E 'expire|issuer|subject'`.
   An expired or missing certificate is a proxy or ACME problem, not an app one.
   DNS: `dig +short` on the host name of `<gateway health URL>` must return the
   server address you keep in your private notes.
3. `mcp-gateway` itself: check its container state and logs. It is a
   [separate project](https://github.com/adayanecoutinho/mcp-gateway).
4. `brain-gateway`: `docker ps --filter name=brain-gateway` and
   `docker inspect -f '{{.State.Health.Status}}' <container>`. A container that
   restarts in a loop usually shows why in `docker logs --tail 50 <container>`.
   The logs hold events only, never content.
5. From the internal network, a `POST /mcp` to `brain-gateway` without the assertion
   must answer `401` ([deploy-gateway.md](deploy-gateway.md#3-healthcheck)). A `200`
   means the identity check is not running: **take the service down at once**, with the
   command in [rolling back the gateway backend](#rolling-back-the-gateway-backend).
6. If a container is unhealthy after a publication, roll back
   ([section 3](#3-rolling-back-a-publication)) instead of restarting in a loop.
7. After the fix, wait for the next call of the monitor (at most 5 minutes). It
   sends an e-mail when `mcp-gateway` answers again.

While `mcp-gateway` or `brain-gateway` is down, there is no other way to search the
Brain, from the phone or from the computer. If the server is up, the read-only SFTP view
of the data repository still lets you read the files. It does not depend on either
service. Bringing a retired service back is described in
[ADR 026](adr/026-retire-brain-public-and-brain-private.md#going-back).

## 2. Login stopped working

**In production, `mcp-gateway` does the login.** If the connector asks you to sign in
again or shows an error during sign-in, look at the logs and the documentation of
[that project](https://github.com/adayanecoutinho/mcp-gateway). If sign-in works and
only the Brain tools fail, go to [section 1](#1-the-downtime-alert-fired), step 4.

**The rest of this section applies only to `<public service>`,** the mode with its own
login, which is not in production. Use it if you run that mode.

**How you notice.** The Claude connector asks you to sign in again, the browser
shows an error on `/authorize` or on the callback, or the connector shows the
server as unauthorized while `/health` is `200`. The server writes only these
event names (no names, no tokens, no content): `auth.login.denied`,
`auth.login.ok`, `auth.token.refreshed`, `auth.refresh.reuse_revoked` and
`auth.client.unknown`.

**Check first.**

1. `https://<public origin>/health` answers `200`, and a `POST` to
   `https://<public origin>/mcp` without a token answers `401`. If not, fix that
   before anything else. A `200` on `/mcp` means authentication is not enforced: do
   not leave the route open, and check that the service runs with `--auth`.
2. `docker logs --tail 100 <public service>` and look only at the auth event
   names above:
   - `auth.login.denied`: the GitHub account is not the allowed one;
   - `auth.client.unknown`: the connector uses a client id the server does not know;
   - `auth.refresh.reuse_revoked`: an old refresh token was reused after the grace
     window and its whole family was revoked on purpose.

**Steps.**

1. **GitHub OAuth App.** It must still exist, with the callback
   `https://<public origin>/oauth/github/callback`, and the client secret in the
   container environment must be the current one. The callback of `brain-public` was
   removed on 2026-12-27, so sign-in fails there until it is added again
   ([ADR 026](adr/026-retire-brain-public-and-brain-private.md#going-back)).
   `ALLOWED_GITHUB_USER_ID` is the numeric user id, not the login name.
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

**How you notice.** After a publication, a container is unhealthy, `POST /mcp` to
`brain-gateway` without the assertion is not `401` (from the internal network,
[deploy-gateway.md](deploy-gateway.md#3-healthcheck)), or a tool behaves wrongly.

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
   `brain-gateway` included. Then save each of those images to a file, outside this
   repository: `docker save -o <image file> <image>`. A clean-up of unused images can
   delete the image, so the tag alone does not guarantee a way back.
   `docker load -i <image file>` restores it.
3. Write down the data repository `HEAD` (command above).
4. Do it outside the backup windows.
5. Count the invalid records with the **new** image, and try the image that is running now
   on the current records ([section 5](#5-some-records-are-out-of-search)). The first
   tells what will leave search. The second tells whether a rollback is possible. **Do not
   publish if:**
   - `valid` plus `invalid` is not the number of records, which this prints:

     ```
     find <data repository> -name '*.md' -not -path '<data repository>/.git/*' \
       -not -path '<data repository>/*/attachments/*' | wc -l
     ```

   - `invalid` is greater than `valid`: the new version would not replace the index;
   - `invalid` is not `0` and the owner has not seen which records they are, with
     `--show-paths` on the copy in her computer (section 5, step 2). A training restriction
     or an important health record can be one of them: fix it first. Do not copy the names
     anywhere;
   - the running image is from before [ADR 027](adr/027-serve-without-invalid-records.md)
     and does not end the `build` with `indexed N records`. For an image that has ADR 027,
     the counts above are enough: its `build` fails with a single invalid record, but its
     `serve` starts.
6. If the new version changes `uploads.db`, read its ADR for downgrade notes first.
   The same goes for `auth.db` if you run `<public service>`; keep a copy of its
   `/data/auth` volume.

**After every publication of `brain-gateway`, and after a rollback:** wait until it is
`healthy`, then restart every gateway in front of it, and reconnect the client. A gateway
reads the tool descriptions and schemas once, when it starts, and does not start while the
Brain is down. Without this, a new field such as `index_notice` arrives, but the
assistant does not get its explanation.

`healthy` does not prove that the index is new. Read these lines of the log:

```
docker logs <container> 2>&1 | grep -E '^(indexed |INDEX_|SERVING_PREVIOUS_INDEX|BUILD_FAILED)'
```

**Roll back, or find the cause before going on, if:**

- there is no `indexed N records`, or N is not the `valid` counted before, plus the records
  saved since then;
- there is `SERVING_PREVIOUS_INDEX`, `INDEX_MASS_INVALID` or `INDEX_REBUILD_FAILED`
  ([section 5](#5-some-records-are-out-of-search) says what each one means);
- the description of the search tool, as the client shows it, does not have the words
  `Also follow the limits it sets`. If they are missing, restart the gateway and reconnect
  the client, then look again. Finding only `index_notice` is not enough: the older rule has
  it too. An image from before the
  [amendment of ADR 027](adr/027-serve-without-invalid-records.md#amendment-2026-12-29-the-notice-forbids-any-clearance)
  never has these words.

**Steps.**

1. Redeploy the saved image tag or commit, or start the saved compose file, for
   the service that broke. Roll back one service at a time. When going back to an image
   from before [ADR 027](adr/027-serve-without-invalid-records.md), try it on the current
   records first ([section 5](#5-some-records-are-out-of-search)): an invalid record can
   stop it from starting, or leave records out of search **without any notice**.
2. Do not delete volumes. The data repository and `/data/uploads` stay as they are.
   So do the volumes kept from `brain-public` and `brain-private`. Going back to
   `brain-public` needs its `/data/auth`.
3. Checks after the rollback:
   - `POST /mcp` to `brain-gateway` without the assertion is `401`, from the internal
     network;
   - every container reports `healthy`;
   - `python scripts/check-deploy.py <compose actually deployed>` passes. If
     `brain-public` runs too, add `--stage public`;
   - the data repository `HEAD` equals the one written down before, or is a
     descendant of it (`git merge-base --is-ancestor <written down> HEAD`) when a
     writer committed in the meantime. Anything else is a failure;
   - `<gateway health URL>` answers `200`, and a Brain search works from the client.
     The external monitor alone does not prove that `brain-gateway` is up.

### Rolling back the gateway backend

`brain-gateway` ([ADR 021](adr/021-gateway-backend-mode.md),
[deploy-gateway.md](deploy-gateway.md)) is the Brain behind the MCP gateway. Its
`/mcp` has no public route, so it is checked from the internal network. With `--uploads`
([ADR 022](adr/022-attachments-through-the-gateway.md)) only its file routes,
`/upload/` and `/download/`, are public. Stopping it also cuts every open upload
and download link of this service at once.

- **How you notice.** Brain tools fail through the gateway connector, the
  container is unhealthy, or a `POST /mcp` without the assertion, from the
  internal network, does not answer `401`. A `200` there means the identity check
  is not running: take the service down at once, with the command below.
- **Steps.** Remove its container with
  `docker compose rm --stop --force brain-gateway`, then remove or disable the Brain
  backend on the gateway side. Do not use `docker compose stop`: a stopped container
  makes the backups fail. Named volumes are not deleted, but the log of the container
  is. This takes the Brain offline for
  every MCP client, because no other service serves them. If the problem came with a
  publication, prefer the previous image or compose file (steps above). To bring a
  retired service back, see
  [ADR 026](adr/026-retire-brain-public-and-brain-private.md#going-back). Do not
  delete volumes; commits written through the gateway stay in the data repository.

### Turning hybrid search off

Since 2026-12-21 `brain-gateway` runs with `--semantic on`
([ADR 024](adr/024-hybrid-search-and-answer-evaluation.md#in-production-2026-12-21)).
The model makes it use about 850 MB of memory, against about 79 MB without it.

- **When.** Memory runs short on the server, the service is slow to start or
  unhealthy after a deploy, or search through the gateway returns loose matches
  that keyword search would not.
- **Steps.** Change the flag in the service's command to `--semantic off` and
  recreate `brain-gateway`. Search goes back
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

1. Take down all the writers: `brain-gateway` when it runs with `--writable`, and
   `<public service>` if it was brought back. Use
   `docker compose rm --stop --force <service>`, for the reason given in
   [rolling back the gateway backend](#rolling-back-the-gateway-backend). A writer left running keeps
   committing. The write lock does not protect a restore: it lives inside the
   `.git` folder that is being replaced, and the commands below do not take it.
   Confirm with
   `docker ps -a` that they are gone before step 2, and keep them down until
   step 8. Taking `brain-gateway` down also cuts its open upload and download links.
   A `brain-gateway` without `--writable` mounts the repository read-only and can
   stay up until step 8.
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
   - Restart every service that runs without `--writable`. If the mount of the data
     repository is a folder on the host, a service that stayed up may still follow
     the folder that was moved aside; a restart is harmless for a read-only service.
     The index is rebuilt on start. Wait until they are `healthy`.
   - Create the writers removed in step 1 again: `docker compose up -d <service>`, or a
     redeploy.
   - Check `POST /mcp` without the assertion (`401`) on `brain-gateway` from the
     internal network ([deploy-gateway.md](deploy-gateway.md#3-healthcheck)), and
     that every service is `healthy`.
9. The data repository has no remote and never goes to GitHub
   ([ADR 009](adr/009-public-code-private-data.md)). The backup is its only
   second copy; take a fresh backup after the restore.

## 5. Some records are out of search

**How you notice.** The assistant repeats a notice: some records are out of search,
something is stored outside the known folders, or search is out of date. When search is out
of date, do not save again what was already saved. If the notice says that most stored
records have errors or are in the wrong place, waiting does not fix it: look for
`INDEX_MASS_INVALID`. The log of
`brain-gateway` has one of these lines, with codes and counts only
([ADR 027](adr/027-serve-without-invalid-records.md)):

| Line | Meaning |
|---|---|
| `INDEX_NOTES_SKIPPED` | These records are invalid and out of search. The others work |
| `INDEX_MASS_INVALID` | More invalid records than valid ones. The previous index is serving. Suspect a wrong folder or a format change before the records |
| `INDEX_REBUILD_FAILED: unreadable_folder` | A folder cannot be listed. Check that the records belong to uid 10001 |
| `INDEX_REBUILD_FAILED: <class name>` | Any other failure, for example no space on the disk |
| `SUMMARY_FAILED: <class name>` | The count at start failed. The start goes on: read the lines after it |
| `SERVING_PREVIOUS_INDEX` | The rebuild at start failed. The service tries again by itself |

Until it is fixed, do not trust an empty answer. A training restriction can be among the
records left out. When a health or a training record can be missing, the notice also tells
the assistant not to say that an activity, a medicine or a food is safe or allowed, even
when the question is about something else. That stops when the notice goes away. The text
lowers the risk and does not guarantee what the assistant says.

**Outside the backup windows.** Do everything below outside them. The fix writes to the
data repository, and a disposable container can confuse the check that a backup makes of
the running services.

**Count them.** On the server, in `bash`. The function runs a command in a disposable
container, without network and with the records mounted read-only:

```
brain_check() {  # brain_check <image> <arguments of personal-brain>
  docker run --rm --pull never --memory 2g --log-driver none --network none \
    --read-only --tmpfs /tmp --cap-drop ALL \
    --security-opt no-new-privileges:true --user 10001:10001 \
    --mount type=bind,src=<data repository>,dst=/data/records,readonly \
    "$1" personal-brain "${@:2}" 2>&1 |
    grep -E '^(valid: [0-9]+  invalid: [0-9]+|  [a-z0-9_]+: [0-9]+|indexed [0-9]+ records|BUILD_FAILED: (semantic [A-Za-z]+, )?index not changed)$'
  local code=${PIPESTATUS[0]}
  echo "exit code: $code"
  return "$code"
}
brain_check <image> validate --records /data/records
```

- **Keep the filter and `--log-driver none`.** An older image can stop with an error that
  has the name of a file. The filter lets only counts, codes and fixed lines through, and
  Docker keeps no log of the container. The exit code is the one of the program.
- **Keep `--pull never`.** If the image is no longer on the server, Docker fails (exit code
  125) instead of downloading one with the same name and running it on your records.
  `--memory 2g` protects the other services. Exit code 137 means that it was not enough.
- Require the line `valid: N  invalid: M`, with a plausible total. Without that line the
  program failed, and there is no count.
- Before a publication, run it with the new image. An older one does not report every date
  that does not exist, and counts one file less for each repeated id.

**Fix them.** The data repository has no remote, the SFTP view is read-only, and a `git
push` to it is refused, because its branch is checked out. So the records travel as a Git
bundle, a single file: to your computer, where the names can be shown, and back. No name is
typed or logged on the server.

1. On the server, as root. `<temporary folder>` is a new folder inside `/run`, which is
   normally in memory: the folder disappears at a restart. Check it first:

   ```
   findmnt -T /run
   df -h /run
   du -sh <data repository>/.git
   ```

   If the type is not `tmpfs`, or the free space is not well above the size of `.git`, stop
   here.

   Then, in `bash`. `as_service` runs one command as uid 10001. Never run `git` there as
   root. `<login>` is the account you use for `scp`:

   ```
   cd /
   as_service() {
     setpriv --reuid 10001 --regid 10001 --clear-groups \
       env -i PATH="$PATH" HOME=/nonexistent GIT_CONFIG_NOSYSTEM=1 GIT_OPTIONAL_LOCKS=0 \
       GIT_AUTHOR_NAME="Personal Brain" GIT_AUTHOR_EMAIL=brain@localhost \
       GIT_COMMITTER_NAME="Personal Brain" GIT_COMMITTER_EMAIL=brain@localhost "$@"
   }
   install -d -m 770 -o <login> -g 10001 <temporary folder>
   as_service git -C <data repository> bundle create --quiet <temporary folder>/records.bundle HEAD
   ```

   The bundle has the whole history, including records that were deleted.

2. On your computer, on Linux or in WSL, because Windows changes some file names. Work in a
   folder that is not synchronized with a cloud service. If `<copy>` exists from an earlier
   attempt, delete it first. Otherwise the `clone` fails and `validate` reads the old copy.

   ```
   scp <login>@<server>:<temporary folder>/records.bundle records.bundle
   git -c advice.detachedHead=false clone --quiet records.bundle <copy>
   personal-brain validate --records <copy> --show-paths
   ```

   The counts must be the ones from the server. If they are not, go to "When the copy looks
   healthy" below. A name such as `caf\xe9.md` has a byte that is not UTF-8: in `bash`, type
   it as `$'caf\xe9.md'`.
3. Fix the files in `<copy>`. A repeated id is usually a copy of a file: delete the copy, or
   give it another id. Repeat the `validate` until it says `invalid: 0`. Then make **one**
   commit, with no record content in the message, and send it:

   ```
   git -C <copy> add --all
   git -C <copy> commit --quiet -m "fix invalid records"
   git -C <copy> bundle create --quiet - HEAD~1..HEAD > fix.bundle
   scp fix.bundle <login>@<server>:<temporary folder>/fix.bundle
   ```

4. On the server, in the same shell as step 1. `flock` waits up to 60 seconds for the lock
   that the service takes to write, so the service can stay up. The two `-c` options keep
   Git from starting a clean-up in the middle:

   ```
   as_service git -c gc.auto=0 -c maintenance.auto=false -C <data repository> \
     fetch --quiet <temporary folder>/fix.bundle HEAD &&
   as_service flock -w 60 <data repository>/.git/personal-brain-write.lock \
     git -c gc.auto=0 -c maintenance.auto=false -C <data repository> \
     merge --ff-only --quiet FETCH_HEAD
   ```

   The merge runs only if the `fetch` worked. If one of them fails, no commit entered the
   data repository:

   - **Exit code 1 and no message:** the lock was busy for 60 seconds. Run both again.
   - **"Not possible to fast-forward", or "lacks these prerequisite commits":** a record
     was written after step 1. Start again from step 1, delete the old `<copy>` before the
     `clone`, and make the same fixes.
   - **"Your local changes" or "untracked working tree files" would be overwritten:** a file
     of the fix also has a change that nobody committed. Git shows the name of the file in
     the terminal: do not copy it anywhere. Commit the pending changes with the last command
     of this section's "When the copy looks healthy", then start again from step 1 in the
     same way.
   - **"Permission denied":** the service user cannot write to some folder or file. The merge
     may have changed other files before it stopped, without a commit. Git shows names here
     too. Run the `chown` and the `chmod` of "When the copy looks healthy", then the commit of
     the pending changes, and start again from step 1 in the same way.
5. Check. The first two commands must print `0`, and the count must say `invalid: 0`:

   ```
   as_service git -C <data repository> status --porcelain | wc -l
   find <data repository> -not -user 10001 | wc -l
   brain_check <image> validate --records /data/records
   ```

   If the first is not `0`, a change is not committed, and the next backup of the Brain will
   fail. Commit it as in "When the copy looks healthy".
6. Delete `<temporary folder>` on the server, and both bundles and `<copy>` on your computer.
   They hold every record.

**When the copy looks healthy.** The copy has only what was committed, so it does not show a
permission problem or a change that nobody committed. On the server, these print only counts:

```
find <data repository> -not -user 10001 | wc -l
as_service find <data repository> -not -readable 2>/dev/null | wc -l
as_service git -C <data repository> status --porcelain 2>/dev/null | wc -l
```

- If one of the first two is not `0`: `chown -hR 10001 <data repository>` and
  `chmod -R u+rwX <data repository>`. Then restart `brain-gateway`, because this makes no
  commit.
- If only the third is not `0`, a change is not committed, and the next backup of the Brain
  will fail while it stays that way. Commit the pending changes as the service user, then
  start again from step 1, without the old `<copy>`:

  ```
  as_service flock -w 60 <data repository>/.git/personal-brain-write.lock sh -c \
    'git -C "$1" add --all &&
     git -c gc.auto=0 -c maintenance.auto=false -C "$1" commit --quiet -m "commit pending changes"' \
    sh <data repository>
  ```

**When the notice goes away.** At the next rebuild that works: within 30 seconds of the
commit, on the next call, or right after a write from the chat or a restart. Fixing a file
without a commit does not trigger a rebuild, except when the last one failed. It is then
tried again on the next read, at most once every 30 seconds, or right after a write that was
saved. A refused write does not try again, so its answer can still have the old notice.

**Try an image from before ADR 027 before going back to it.** An image that has ADR 027 does
not need this: it starts with the valid records, unless there are more invalid ones than
valid ones and no previous index. With the function above:

```
brain_check <older image> build --records /data/records --db /tmp/i.db --semantic on
```

| Output | The older image |
|---|---|
| `indexed N records` | Starts normally |
| `BUILD_FAILED` | Starts only if the volume has an index, and serves it without new records. It says nothing about what is missing |
| Exit code 1 and neither of those lines, often with no line at all | Does not start |
| Exit code 125 to 127, or 137 | Nothing about the records: a Docker or command error, or a process killed for lack of memory |

In the second and third cases, keep the new version running if it still works, fix the
records and try again.

## 6. Lessons learned

- **Never run `git` as root in the data repository.** Even a read can rewrite the
  index and leave files owned by root, which the service (uid 10001) can then no
  longer write. Use `GIT_OPTIONAL_LOCKS=0`, or run as the service user. Check with
  `find <data repository> -not -user 10001`, which must print nothing.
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