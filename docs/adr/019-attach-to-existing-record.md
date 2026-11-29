# 019. Attach an original to an existing record

- **Status:** Accepted
- **Date:** 2026-11-29
- **Amends:** [ADR 017](017-writes-from-chat.md) (a third write tool), [ADR 018](018-attachments.md) (uploads can be claimed by an existing record)
- **Builds on:** [ADR 002](002-git-repository-as-source-of-truth.md) (one commit per change), [ADR 005](005-pending-before-confirmed.md) (pending before confirmed), [ADR 012](012-invalid-records-degrade-gracefully.md) (error codes)

## Context

ADR 018 lets an original enter the repository only together with a new record: `add_entry(..., attachments=[upload_id])`. ADR 017 rules out an edit tool, so a record that already exists can never gain an original from the chat.

The first test from the phone showed that this case is real. I uploaded the PDF of a prescription that was already recorded. The assistant could only offer to create a second record, a duplicate that can't be deleted from the chat. It declined, correctly, and the upload was left unclaimed.

The cases are common:
- a record written from a photo, when the PDF from the lab arrives days later;
- a record typed in Obsidian, when the scan is made later;
- a second page of the same prescription.

There are limits on what such a tool may change:
- **The transcription is what I confirmed** (ADR 005). Changing it from the chat would bypass the confirmation.
- **Records written in Obsidian on Windows use CRLF line endings.** The first run of `migrate-attachments` rewrote whole files with LF, and the run was rolled back. A tool that touches existing files must preserve every byte it does not add.

## Decision

### 1. One more tool: `attach_to_entry(id, attachments)`

- **`attachments`** is a list of `upload_id` values from `create_upload_link`, at least one and at most 5.
- **The tool:**
  - moves each staged file to `<domain>/attachments/`, with a name made by the server (ADR 018);
  - adds the names to the record's `attachments` list, creating the list if it is missing;
  - appends one Obsidian link per file at the end of the body, in the format `add_entry` already uses;
  - makes **one commit** with the record and the files, with the message `attach <id>`.
- **Nothing else changes.** The title, the date, the body text, `review_status`, `confirmed_at` and `origin` stay as they were.
- **The review status does not change.** A `confirmed` record stays `confirmed`, because the transcription is the same. The original is evidence for it, not a new claim.

### 2. Byte-preserving edits

- **The file is read and written as bytes.** The line ending of each file (CRLF or LF) is detected and used for every added line.
- **Only lines are added.** No existing line is changed, moved or removed, with one exception: an empty `attachments:` line (`[]`, `null`, `~` or nothing) is replaced by the list.
- **An existing `attachments` list is extended** only in block style (`- name` lines). A list in flow style (`[a, b]`) or any other form is refused with `unsupported_front_matter`, and I fix it in Obsidian.
- **Before the commit, the server checks its own edit.** The diff must contain only added lines, plus the one allowed replacement. The parsed record must equal the old one, with the new names appended to `attachments`. If the check fails, nothing is written.
- **`migrate-attachments` uses the same code.** That fixes the CRLF problem in both places and gives the edit a single set of tests.

### 3. Rules

- **Scopes:** the write scope and the read scope of the record's domain, as for `add_entry`.
- **Uploads:** each `upload_id` must be bound to the same domain and the same OAuth subject, and must not be claimed yet (ADR 018). Errors: `upload_not_received`, `upload_expired`, `upload_wrong_domain`.
- **Record:** the record must exist in the index and on disk and be valid (ADR 012). Errors: `not_found`, `invalid_record`.
- **Limit:** a record holds at most 5 originals in total. Error: `too_many_attachments`.
- **Concurrency:** the tool takes the same write lock as `add_entry` and `confirm_entry`, and reads the file from disk under the lock, never from the index.
- **Failure:** if the commit fails, the record file is restored byte for byte, the moved files are removed, and the uploads stay unclaimed until they expire.
- **The tool never accepts a file name from the model.** It only accepts `upload_id` values. Only I can upload, through a link that only I open (ADR 018). A prompt injection can at most attach a file that I uploaded myself.

### 4. Annotations, logs and the assistant

- **Annotations:** `readOnlyHint=False`, `destructiveHint=False`, `idempotentHint=False`.
- **Log event:** `attachment.attached`, in the auth event format (time, event and result). Like the other `attachment.*` events, it never carries the record id, the file name, the size or the type.
- **Tool description:** before calling `add_entry` with an upload, the assistant searches for an existing record of the same event. If one exists, it offers `attach_to_entry` instead of a new record.

## Alternatives considered

- **A general edit tool.** It would let the chat change a confirmed transcription. ADR 017 rejects that, and this case does not need it.
- **Create a new record that points to the old one.** This is what the assistant could do on the first test. It duplicates the record in search, and there is no delete tool.
- **Attach only to `pending` records.** It would leave out the main case: a confirmed record whose PDF arrives later.
- **Set a confirmed record back to `pending` when an original is added.** The transcription did not change, so there is nothing new to review. It would also hide the record from searches filtered on `confirmed`.
- **Rewrite the front matter with a YAML library.** Simpler code, but it reorders keys, changes quoting and line endings, and turns a small change into a whole-file diff in the vault's history.

## Consequences

- **What I can do:** add an original to any record from the phone, when it arrives later, without a duplicate.
- **The edit is visible in the vault.** The Git history shows one commit per attachment with only added lines, so I can check it in Obsidian.
- **`migrate-attachments` changes.** It switches to the byte-preserving edit before its real run.
- **Tests:**
  - a CRLF record keeps CRLF on every line, and the diff only adds lines;
  - an LF record keeps LF, and a last line without a line ending stays as it was;
  - a record with a block-style list is extended, a record with an empty `attachments:` line gets the list, and a flow-style list is refused;
  - a `confirmed` record stays `confirmed`, with `confirmed_at` unchanged;
  - an `upload_id` from another domain or another subject is refused;
  - a sixth original is refused;
  - a failed commit leaves the record and the attachments folder byte for byte as they were;
  - two concurrent calls for the same record produce two commits, and the record lists both names;
  - running the migration twice changes nothing on the second run;
  - no log line carries a record id or a file name.
- **Eval:** a fictional record gets a fictional attachment, and search reports that it now has an original.
