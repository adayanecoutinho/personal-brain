# 018. Original files: upload and download links

- **Status:** Accepted, amended by [ADR 019](019-attach-to-existing-record.md) (`attach_to_entry` adds originals to an existing record)
- **Date:** 2026-11-28
- **Amends:** [ADR 017](017-writes-from-chat.md) (`add_entry` gains `attachments`)
- **Builds on:** [ADR 002](002-git-repository-as-source-of-truth.md) (one commit per change), [ADR 012](012-invalid-records-degrade-gracefully.md) (error codes), [ADR 015](015-oauth-with-github-login.md) (scopes and token hashing)

## Context

Most records come from a paper or a PDF: a prescription, an exam report, a lab result. The transcription is what the assistant searches, but the original is the evidence. I show it to a doctor, and I check it when a dose or a date looks wrong.

The repository already holds originals. When the Obsidian vault was migrated, the scanned PDFs and photos went into `health/attachments/` in the same commit as the records. The records link to them with Obsidian links in the body (`[[../attachments/<file>]]`). The server ignores those links: search and `read_entry` don't know that an original exists.

ADR 017 left uploads for later. Doing them later has a cost. The first records written from the phone would have no original, and attaching one afterwards needs an edit tool, which ADR 017 rules out. So uploads ship together with writes.

There are two constraints:
- **The Claude app can't pass a file to an MCP tool.** The model sees the photo in the conversation, but a tool call carries text arguments only. The file has to reach the server in some other way.
- **Originals are the most sensitive data in the system.** A photo can carry the location where it was taken. A file name can carry a diagnosis.

## Decision

### 1. The record lists its originals

- **New optional front matter field:** `attachments`, a list of file names in the `attachments/` folder of the record's domain.
- **Validation (ADR 012):** each name is a plain file name, with no `/`, no `\` and no `..`, and the file must exist. A bad entry is reported with the new code `invalid_attachment`, and the record stays readable.
- **The Obsidian links in the body stay.** The field is for the server, and the links are for me in Obsidian.

### 2. Upload through a one-time link

1. **`create_upload_link(domain)`.** The model calls it when I want to keep an original. It returns a URL and an `upload_id`.
2. **I open the URL on the phone** and pick the file. The page is a single form, served by `brain-public`, with the same headers and CSP as the consent page (ADR 015).
3. **The server stores the file in a staging folder outside the repository** (`/data/uploads`, its own volume) and shows "file received". Nothing is committed yet.
4. **`add_entry(..., attachments=[upload_id])`** moves the staged file into `<domain>/attachments/` and commits it **in the same commit as the record**. The body gets an Obsidian link to the file, so the vault shows it.

Rules for the link:
- **Secret.** The token in the URL has 32 random bytes and is stored only as an HMAC digest with `TOKEN_PEPPER`, like the OAuth tokens.
- **Short-lived.** It is valid for 10 minutes, accepts one file, and works once.
- **Bound.** It is tied to the domain and to the OAuth subject that asked for it. `add_entry` refuses an `upload_id` from another domain.
- **Clean-up.** `add_entry` accepts an upload received at most 30 minutes earlier. A staged file that no `add_entry` claims within those 30 minutes is deleted, without a commit, by a purge that runs once an hour (so it can stay on disk up to about 90 minutes, but it can no longer be attached). A failed purge logs `uploads.purge_failed`.

Rules for the file:
- **Types:** PDF, JPEG, PNG and HEIC. The server detects the type from the first bytes and ignores both the name and the type sent by the phone.
- **Size:** at most 15 MB. The limit is enforced while reading the request, on the upload route only.
- **Name:** made by the server, `<record date>-<8 random characters>.<extension>`. The phone's file name is discarded, because it can carry a diagnosis.
- **Content:** stored byte for byte, because I want the original. Photo metadata, including location, is kept. The repository is private and never leaves my server and the backup.

**Errors:** `upload_not_received`, `upload_in_progress`, `upload_expired`, `upload_wrong_domain`, `unsupported_type` and `too_large`.

### 3. Download through a short-lived link

- **`read_entry`** returns, for each original, the name, the type and the size.
- **`create_download_link(id, name)`** returns a URL valid for 10 minutes. I tap it and the file opens on the phone.
- **The download response** is sent with:
  - `Content-Disposition: inline`, with a generic file name;
  - `Cache-Control: no-store`;
  - `X-Content-Type-Options: nosniff`;
  - `Content-Security-Policy: sandbox`.
- **Scopes:** downloading needs the read scope of the domain. Uploading needs the write scope (ADR 017).
- **The model never receives the file's bytes.** It only passes the link on to me. Letting the model read an original, for example to check a dose, is left to a later decision based on real use.

### 4. Migration of the existing originals

- **A one-time command,** `migrate-attachments`, fills `attachments` from the Obsidian links already in each body. It changes only the front matter and makes one commit.
- **`--dry-run`** prints counts only:
  - records changed;
  - files linked;
  - files that no record links to;
  - links to missing files.

  Names are never printed (ADR 012).
- **Files that no record links to stay where they are.** They are reported as a count, for me to decide in Obsidian.

### 5. Logs and annotations

- **Events:** `attachment.uploaded`, `attachment.rejected` (with the code) and `attachment.downloaded`. The format is the auth event format: time, event and result. They never carry the file name, the size or the type.
- **Annotations:**
  - `create_upload_link`: `readOnlyHint=False`, `destructiveHint=False`;
  - `create_download_link`: `readOnlyHint=True`.

## Alternatives considered

- **The model sends the file as base64 in a tool argument.** Not possible from the Claude app, and large arguments would fill the context.
- **Commit on upload, link afterwards.** Simpler, but an upload that no record claims would stay in the history forever.
- **Keep only the Obsidian links and parse them on every read.** No migration, but the server would depend on a link syntax meant for an editor. A missing file would also go unnoticed.
- **Strip photo metadata.** It removes the location, but then the file is no longer the original. The repository stays private, so I keep the original.
- **A download link that works once.** Safer, but phone browsers often request a file twice (preview, then open). Ten minutes and a single file is the balance.

## Consequences

- **What I can do:**
  - record a prescription with its photo in one step;
  - open the original from the phone, in a doctor's office;
  - keep the originals already migrated, now visible to the server.
- **`brain-public` changes:**
  - a new volume, `/data/uploads`;
  - two new routes, the upload page and the download;
  - a request size limit on the upload route only.
- **The repository grows with binary files.** The 15 MB limit and the private backup keep this manageable. Git LFS is not needed at this size.
- **Tests:**
  - type detection ignores the extension;
  - a 16 MB file is refused while it is still being read;
  - a used or expired link is refused;
  - an `upload_id` from another domain is refused;
  - the record and its original land in one commit, and a failed commit leaves neither behind;
  - an unclaimed staged file is deleted after 30 minutes;
  - a body cut before the closing boundary is refused as `upload_not_received` and leaves no file;
  - `invalid_attachment` covers a name with a path and a missing file;
  - the migration only changes the front matter;
  - a download needs the read scope;
  - the download carries the four headers;
  - no log line carries a file name.
- **Eval:** fictional records with fictional attachments. Search must report that a record has an original.
