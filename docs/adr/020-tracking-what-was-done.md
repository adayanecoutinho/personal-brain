# 020. Tracking what was done: a checklist next to the record

- **Status:** Accepted, amended by [ADR 023](023-studies-domain.md) and [ADR 027](027-serve-without-invalid-records.md) (`invalid_record` also covers a checklist left out of the index)
- **Date:** 2026-11-30
- **Amends:** [ADR 011](011-domains-and-scopes.md) (a new event type, `tracking`), [ADR 017](017-writes-from-chat.md) (two more write tools)
- **Builds on:** [ADR 002](002-git-repository-as-source-of-truth.md) (one commit per change), [ADR 005](005-pending-before-confirmed.md) (pending before confirmed), [ADR 012](012-invalid-records-degrade-gracefully.md) (error codes), [ADR 019](019-attach-to-existing-record.md) (byte-preserving edits)

## Context

A prescription or an exam order records what a doctor asked for. It does not say whether I did it. Months later I can't tell from the Brain whether I took a medication, whether I did an exam, or whether a referral was dropped. That gap is the question I most often want answered: "what was asked of me that I never did?"

`review_status` does not answer it. `pending` means the transcription has not been checked against the paper (ADR 005). A confirmed prescription can still be one I never followed.

The design is constrained by how people actually behave:
- **Nobody reports progress in detail.** I will not tell the assistant "started today", "skipped today", "stopped on the 15th". Neither would anyone else using a tool like this. A system that only works with complete reports gets abandoned.
- **Most of the past is fuzzy.** For many records already in the vault I know I did it, but not when.
- **The transcription stays as I confirmed it.** Marking "done" inside the prescription would mix what the doctor wrote with what I did, and would need an edit tool for confirmed records, which ADR 017 rejects.

## Decision

### 1. A tracking checklist, one per record, next to it

- **A new event type, `tracking`,** in the `health` domain, stored in `health/tracking/`.
- **One tracking file per tracked record.** The path comes from the tracked record id: `health/tracking/<id>.md`. Create-only, so there is never a second one.
- **Only records that ask for something can be tracked:** `prescription`, `exam`, `encounter` and `follow_up`. Anything else is refused with `untrackable_type`.
- **The tracked record is never touched.** It keeps its body, its review status and its history.

The file is Markdown with a front matter, like every record, and the body is an Obsidian checklist, so I can also tick items by hand in Obsidian:

```markdown
---
id: 2026-05-08-vitamin-d-ab12-tracking
event_type: tracking
date: 2026-05-08
tracks: 2026-05-08-vitamin-d-ab12
review_status: confirmed
title: "Tracking: Prescription: vitamin D 2,000 IU (fictional)"
---
- [x] Vitamin D 2,000 IU daily (medication) | done: 2026-05-10
- [ ] Blood panel in three months (exam)
- [-] Allergist referral (referral) | note: doctor changed the plan
```

### 2. Three states, and nothing is required

| Marker | State | Meaning |
|---|---|---|
| `[ ]` | `open` | I haven't said anything about it yet. This is the initial state |
| `[x]` | `done` | I took it, did the exam, went to the appointment |
| `[-]` | `wont_do` | I gave up, or the doctor changed the plan |

- **The date is optional.** If I say "I did it today", the assistant resolves the date and it is stored as `done: <date>`. If I only say "I did it", no date is stored. The date is never invented, as in ADR 017.
- **A note is optional,** one line, for example the reason I stopped.
- **An open item blocks nothing.** It only shows up when I ask what is still open.
- **Items are only added, never removed or reordered by the tools.** An item is addressed by its position (1, 2, 3...) among the checklist lines.

### 3. Item kinds

Each item has a kind: `medication`, `exam`, `referral` or `other`. The kind helps answers like "which exams are still open?" and nothing else depends on it.

### 4. Tools

- **`track_items(id, items, status="open", date=None)`**
  - Creates the tracking file for record `id`, or appends items to the existing one.
  - `items` is a list of `{text, kind}`, 1 to 20 per call and at most 30 per record. `text` is one line of at most 200 characters, copied from the record. It may not contain `|`.
  - `status` and `date` apply to every new item. This covers the past in one sentence: "from that prescription I did everything" creates the checklist already `done`.
- **`set_item_status(id, items, status, date=None, note=None)`**
  - `id` is the tracked record. `items` is a list of positions, so several items change in one call.
  - Only the lines of those items change. Setting the same status again only updates the date or the note, if given.
- **`open_items(before=None)`**, read-only.
  - Lists every `open` item across the tracking files: the tracked record id, title and date, the position, the text and the kind, oldest record first.
  - `before` limits it to records older than a date, for questions like "what from last year is still open?".
- **`read_entry`** of a tracked record also returns a short `tracking` summary: the number of items in each state.

Each write is one commit, with the message `track <id>`.

### 5. Who writes the checklist

- **The assistant proposes the items, and I approve the list in the conversation** before `track_items` is called. The tool description says so.
- **A tracking file holds my own statements, not a transcription.** ADR 005 exists because a misread dose must not be presented as fact. Here there is nothing to check against paper: the item texts are short labels I approved, and the states are what I said. So the server writes the file as `confirmed`, with `confirmed_at`, and there is no review step.
- **The wording keeps the two ideas apart.** The descriptions of `search`, `read_entry`, `open_items` and `confirm_entry` say: `pending` means "transcription not reviewed"; `open` means "not done yet". The assistant must never call an open item pending, or the other way round.
- **Past records get a checklist only when I talk about them.** There is no backfill. If one day I say "that March prescription, I took everything", the checklist is created then, already `done`.

### 6. Byte-preserving edits

The rules of ADR 019 apply, through the same `byteedit` module:
- the file is read and written as bytes, and its line ending is kept;
- `track_items` only adds lines;
- `set_item_status` replaces only the target item lines, and only their marker and their `done:` and `note:` fields;
- before the commit, the server checks its own diff: only the expected lines changed, and the parsed file equals the old one except for those items. Otherwise nothing is written.

A checklist edited by hand in Obsidian stays valid as long as each item line keeps the `- [ ]` shape. A checklist line with an unknown marker is reported as the non-fatal error `invalid_tracking_item`, keeps its position, and the rest of the file stays readable (ADR 012).

### 7. Rules

- **Scopes:** the write scope and the read scope of the domain for the two write tools; the read scope for `open_items`.
- **Concurrency:** the same write lock as the other write tools. The file is read from disk under the lock, never from the index.
- **Errors:** `not_found`, `invalid_record`, `untrackable_type`, `too_many_items`, `invalid_item`, `item_not_found`, `invalid_status` and `invalid_date`.
- **Annotations:** `readOnlyHint=False`, `destructiveHint=False`, `idempotentHint=False` for the write tools.
- **Prompt injection:** a document read in the conversation could ask the model to mark items as done. The harm is limited to a wrong checkbox in a file I can read, and every change is a commit that `git revert` undoes. The description says to change a state only when I state it in the conversation.
- **Logs:** the events `tracking.created` and `tracking.updated`, with the result code only. Like the `attachment.*` events, they never carry the record id, an item text or a note (ADR 007).

## Alternatives considered

- **Flags inside the prescription.** Mixes what the doctor wrote with what I did, and needs an edit tool for confirmed records (ADR 017).
- **One `medication_use` record per item.** The event type exists, but each record would go through `pending` and confirmation. Too heavy for "I did it". `medication_use` stays for when I want detail, such as the dose actually taken.
- **Detailed states** (scheduled, started, stopped, dose taken). They need reports nobody makes. Left for a later ADR if a real need shows up. The checklist format can gain fields without breaking the three states.
- **The list in the front matter as YAML.** Rewriting YAML reorders and requotes the block (ADR 019), and the list would not be a checklist in Obsidian.
- **A table in a separate database.** It would leave the Git repository as source of truth (ADR 002) and out of the backup.
- **Reminders.** The server only answers when asked. A reminder needs a channel that sends messages, which is out of scope.

## Consequences

- **What I can do:** say "I did it" or "I won't do it" for any item, with or without a date, and ask "what is still open?" at any time.
- **New code:** a `tracking` module with the parser and the edits, the two write tools, `open_items`, and the `tracking` summary in `read_entry`. The index learns the new event type.
- **Tests:**
  - a checklist is created with the given items, all `open`, and a second create for the same record appends instead of duplicating;
  - `status="done"` on creation marks every new item, with or without a date;
  - `set_item_status` changes only the target lines, keeps CRLF or LF, and the diff check rejects any other change;
  - an item position that doesn't exist returns `item_not_found`, and nothing is written;
  - a `|` in a text or a note is refused;
  - a record of another type returns `untrackable_type`;
  - `open_items` returns open items only, oldest record first, and respects `before`;
  - a hand-edited line with an unknown marker returns `invalid_tracking_item` without hiding the other items;
  - the tracked record is byte for byte the same after every tracking call;
  - no log line carries a record id, an item text or a note.
- **Eval:** a fictional prescription gets a checklist; `open_items` lists its items; after one item is marked `done`, it no longer appears; a `pending` record with all items `done` is still reported as `pending`, and the other way round.
- **Training domain:** the same checklist could later track a training plan. It is left out until the training domain has real data.
