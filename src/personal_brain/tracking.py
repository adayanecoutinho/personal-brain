"""Tracking checklists next to a record (docs/adr/020-tracking-what-was-done.md).

A `tracking` record lives at `<domain>/tracking/<tracked-id>.md`. The body is an
Obsidian checklist. Edits go through this module and work on the original bytes of
each line: a CRLF file stays CRLF, and `set_item_status` changes only the marker and
the `done:` and `note:` fields of the target lines (ADR 019, ADR 020 section 6).

Lines are split only on LF, CRLF and CR, never on the other characters that
`str.splitlines` treats as line breaks, and item positions are counted from the line
after the front matter.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass

from .records import DATE_PATTERN, ID_PATTERN, RecordError

# A studies `source` is trackable, a `course` is not (ADR 023).
TRACKABLE_TYPES = frozenset({"prescription", "exam", "encounter", "follow_up", "source"})
ITEM_KINDS = frozenset({"medication", "exam", "referral", "other"})
ITEM_STATUSES = frozenset({"open", "done", "wont_do"})
MARKERS = {" ": "open", "x": "done", "X": "done", "-": "wont_do"}
STATUS_MARKERS = {"open": " ", "done": "x", "wont_do": "-"}
MIN_ITEMS_PER_CALL = 1
MAX_ITEMS_PER_CALL = 20
MAX_ITEMS_PER_RECORD = 30
TEXT_MAX_CHARS = 200
TRACKING_ID_SUFFIX = "-tracking"
TRACKING_TITLE_PREFIX = "Tracking: "
TITLE_MAX_CHARS = 120
DEFAULT_KIND = "other"

# A checklist line: `- [marker] text (kind)` plus optional `| done:` and `| note:` fields.
# A marker with no text (`- [x]`, with or without trailing spaces) is still an item, so a
# trailing space never shifts the positions of the items after it. `- [x]text` is not one.
_ITEM_LINE = re.compile(r"^(-[ \t]*\[)([^\]]*)(\](?:[ \t]+|$))(.*)$")
_KIND_TAIL = re.compile(r"^(.*?)\s+\((" + "|".join(sorted(ITEM_KINDS)) + r")\)\s*$")
_FIELD_SEP = re.compile(r"[ \t]*\|[ \t]*")
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_FIELD_SPLIT = " | "


@dataclass(frozen=True)
class TrackingItem:
    position: int
    text: str
    kind: str
    status: str | None  # None when the marker is unknown
    date: str | None = None
    note: str | None = None
    invalid: bool = False


def split_lines(text: str) -> list[str]:
    """Lines with their endings, split only on LF, CRLF and CR."""
    return _LINES.findall(text)


def _ending(line: str) -> str:
    for ending in ("\r\n", "\n", "\r"):
        if line.endswith(ending):
            return ending
    return ""


def _strip_ending(line: str) -> str:
    return line[: len(line) - len(_ending(line))]


def body_start(lines: list[str]) -> int:
    """Index of the first line after the front matter (0 when there is none)."""
    if not lines or _strip_ending(lines[0]).strip() != "---":
        return 0
    for index in range(1, len(lines)):
        if _strip_ending(lines[index]).strip() == "---":
            return index + 1
    return len(lines)


def is_item_line(line: str) -> bool:
    return _ITEM_LINE.match(_strip_ending(line)) is not None


def item_line_indices(text: str) -> dict[int, int]:
    """1-based item position -> index in `split_lines(text)`, counted after the front matter."""
    lines = split_lines(text)
    found: dict[int, int] = {}
    for index in range(body_start(lines), len(lines)):
        if is_item_line(lines[index]):
            found[len(found) + 1] = index
    return found


def tracking_path(domain: str, record_id: str) -> str:
    return f"{domain}/tracking/{record_id}.md"


def tracking_record_id(tracked_id: str) -> str | None:
    """`<tracked-id>-tracking` when it fits the id pattern; otherwise None."""
    candidate = f"{tracked_id}{TRACKING_ID_SUFFIX}"
    return candidate if ID_PATTERN.fullmatch(candidate) else None


def tracking_title(tracked_title: str) -> str:
    title = f"{TRACKING_TITLE_PREFIX}{tracked_title}"
    if len(title) <= TITLE_MAX_CHARS:
        return title
    return title[:TITLE_MAX_CHARS].rstrip()


def valid_item_date(value: str) -> bool:
    """A calendar date with the precision it was given, never inferred."""
    if not DATE_PATTERN.fullmatch(value):
        return False
    parts = [int(p) for p in value.split("-")]
    year, month, day = parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1
    if month < 1 or month > 12 or day < 1:
        return False
    try:
        last = calendar.monthrange(year, month)[1]
    except ValueError:
        return False
    return day <= last


def date_range(date: str) -> tuple[str, str]:
    """First and last day a partial date can mean."""
    parts = date.split("-")
    if len(parts) == 3:
        return date, date
    year = int(parts[0])
    if len(parts) == 2:
        last = calendar.monthrange(year, int(parts[1]))[1]
        return f"{date}-01", f"{date}-{last:02d}"
    return f"{date}-01-01", f"{date}-12-31"


def older_than(record_date: str, before: str) -> bool:
    """True when the record's period ends before the start of `before`."""
    _start, record_end = date_range(record_date)
    before_start, _end = date_range(before)
    return record_end < before_start


def counts_of(items: list[TrackingItem]) -> dict[str, int]:
    counts = {"open": 0, "done": 0, "wont_do": 0}
    for item in items:
        if item.status in counts:
            counts[item.status] += 1
    return counts


def format_item_line(item: TrackingItem) -> str:
    """One new checklist line, without a line ending (only for lines the server adds)."""
    marker = STATUS_MARKERS[item.status or "open"]
    line = f"- [{marker}] {item.text} ({item.kind})"
    if item.status == "done" and item.date:
        line += f"{_FIELD_SPLIT}done: {item.date}"
    if item.note:
        line += f"{_FIELD_SPLIT}note: {item.note}"
    return line


def _field_name(field: str) -> str | None:
    lowered = field.strip().lower()
    for name in ("done", "note"):
        if lowered.startswith(f"{name}:"):
            return name
    return None


def parse_checklist(body: str, source: str = "") -> tuple[list[TrackingItem], list[RecordError]]:
    """Parse the checklist lines of a body (a text without front matter).

    A line keeps its position whatever it holds (ADR 012). Only an unknown marker makes an
    item invalid (`invalid_tracking_item`). A missing kind is `other`; an unreadable `done:`
    date is a warning (`invalid_tracking_date`) and the item keeps the state of its marker.
    Unknown fields are ignored here and kept in the file by the edits.
    """
    items: list[TrackingItem] = []
    errors: list[RecordError] = []
    for raw_line in split_lines(body):
        match = _ITEM_LINE.match(_strip_ending(raw_line))
        if match is None:
            continue
        position = len(items) + 1
        status = MARKERS.get(match.group(2))
        if status is None:
            items.append(TrackingItem(position, match.group(4).strip(), DEFAULT_KIND, None, invalid=True))
            errors.append(
                RecordError("invalid_tracking_item", source, "checklist item with an unknown marker", fatal=False)
            )
            continue
        head, *fields = _FIELD_SEP.split(match.group(4))
        kind_match = _KIND_TAIL.match(head.strip())
        text, kind = (kind_match.group(1).strip(), kind_match.group(2)) if kind_match else (head.strip(), DEFAULT_KIND)
        date = note = None
        for field in fields:
            name = _field_name(field)
            value = field.split(":", 1)[1].strip() if name else ""
            if name == "done" and date is None:
                if valid_item_date(value):
                    date = value
                else:
                    errors.append(
                        RecordError("invalid_tracking_date", source, "unreadable done date", fatal=False)
                    )
            elif name == "note" and note is None and value:
                note = value
        items.append(TrackingItem(position, text, kind, status, date if status == "done" else None, note))
    return items, errors


def checklist_of_text(text: str, source: str = "") -> tuple[list[TrackingItem], list[RecordError]]:
    """Items of a whole file, counted after the front matter (the positions the edits use)."""
    lines = split_lines(text)
    return parse_checklist("".join(lines[body_start(lines):]), source)


def validate_new_items(
    raw_items: object,
    status: object = "open",
    date: object = None,
) -> tuple[list[TrackingItem], str, str | None]:
    """Check a `track_items` payload. Raises ValueError with an error code."""
    if status not in ITEM_STATUSES:
        raise ValueError("invalid_status")
    item_date: str | None = None
    if date is not None:
        if not isinstance(date, str) or not valid_item_date(date.strip()):
            raise ValueError("invalid_date")
        if status != "done":
            raise ValueError("invalid_date")
        item_date = date.strip()
    if not isinstance(raw_items, list | tuple) or not raw_items:
        raise ValueError("invalid_item")
    if len(raw_items) < MIN_ITEMS_PER_CALL or len(raw_items) > MAX_ITEMS_PER_CALL:
        raise ValueError("too_many_items")
    parsed: list[TrackingItem] = []
    for index, raw in enumerate(raw_items, start=1):
        text = raw.get("text") if isinstance(raw, dict) else None
        kind = raw.get("kind") if isinstance(raw, dict) else None
        text = text.strip() if isinstance(text, str) else ""
        if (
            not isinstance(kind, str)
            or kind not in ITEM_KINDS
            or not text
            or len(text) > TEXT_MAX_CHARS
            or "|" in text
            or "\n" in text
            or "\r" in text
            or not all(ch.isprintable() for ch in text)
        ):
            raise ValueError("invalid_item")
        parsed.append(TrackingItem(position=index, text=text, kind=kind, status=status, date=item_date))
    return parsed, status, item_date


def validate_status_update(
    raw_positions: object,
    status: object,
    date: object = None,
    note: object = None,
    *,
    existing: list[TrackingItem],
) -> tuple[list[int], str, str | None, str | None]:
    """Check a `set_item_status` payload. Raises ValueError with an error code.

    An item whose marker is unknown cannot be changed: `invalid_item`.
    """
    if status not in ITEM_STATUSES:
        raise ValueError("invalid_status")
    item_date: str | None = None
    if date is not None:
        if not isinstance(date, str) or not valid_item_date(date.strip()):
            raise ValueError("invalid_date")
        if status != "done":
            raise ValueError("invalid_date")
        item_date = date.strip()
    new_note: str | None = None
    if note is not None:
        if not isinstance(note, str):
            raise ValueError("invalid_item")
        new_note = note.strip()
        if (
            not new_note
            or "|" in new_note
            or "\n" in new_note
            or "\r" in new_note
            or not all(ch.isprintable() for ch in new_note)
        ):
            raise ValueError("invalid_item")
    if not isinstance(raw_positions, list | tuple) or not raw_positions:
        raise ValueError("invalid_item")
    positions: list[int] = []
    for raw in raw_positions:
        if type(raw) is not int or raw < 1 or raw in positions:
            raise ValueError("invalid_item")
        positions.append(raw)
    by_pos = {item.position: item for item in existing}
    for pos in positions:
        if pos not in by_pos:
            raise ValueError("item_not_found")
        if by_pos[pos].invalid:
            raise ValueError("invalid_item")
    return positions, status, item_date, new_note


def expected_item(current: TrackingItem, status: str, date: str | None, note: str | None) -> TrackingItem:
    """What the reader must see after a status change (date and note kept when not given)."""
    new_date = (current.date if date is None else date) if status == "done" else None
    new_note = current.note if note is None else note
    return TrackingItem(current.position, current.text, current.kind, status, new_date, new_note)



def _rewrite_field(field: str, name: str, value: str) -> str:
    """Replace only the value of an existing field, keeping the key and its spacing."""
    match = re.match(r"(?i)([ \t]*" + re.escape(name) + r"[ \t]*:[ \t]*)(.*)$", field)
    return match.group(1) + value if match else f"{name}: {value}"


def _split_fields(rest: str) -> list[str]:
    """`rest` as [head, sep, field, sep, field, ...], so joining gives it back byte for byte."""
    return re.split(r"([ \t]*\|[ \t]*)", rest)


def edit_item_line(line: str, status: str, date: str | None, note: str | None) -> str:
    """Change only the marker and the `done:` and `note:` fields of one line.

    The text, the kind, the spacing and any field the reader does not know stay as written.
    A marker that already means `status` (for example `X` for done) is kept.
    """
    ending = _ending(line)
    match = _ITEM_LINE.match(_strip_ending(line))
    if match is None or MARKERS.get(match.group(2)) is None:
        raise ValueError("invalid_item")
    marker = match.group(2) if MARKERS[match.group(2)] == status else STATUS_MARKERS[status]
    parts = _split_fields(match.group(4))
    head, rest = parts[0], parts[1:]
    pairs = [(rest[i], rest[i + 1]) for i in range(0, len(rest), 2)]
    done_seen = note_seen = False
    kept: list[tuple[str, str]] = []
    for sep, field in pairs:
        name = _field_name(field)
        if name == "done" and not done_seen:
            done_seen = True
            if status != "done":
                continue  # a date only belongs to a done item
            if date is not None:
                field = _rewrite_field(field, "done", date)
        elif name == "note" and not note_seen:
            note_seen = True
            if note is not None:
                field = _rewrite_field(field, "note", note)
        kept.append((sep, field))
    if status == "done" and date is not None and not done_seen:
        at = next((i for i, (_s, f) in enumerate(kept) if _field_name(f) == "note"), len(kept))
        kept.insert(at, (_FIELD_SPLIT, f"done: {date}"))
    if note is not None and not note_seen:
        kept.append((_FIELD_SPLIT, f"note: {note}"))
    body = head + "".join(sep + field for sep, field in kept)
    return f"{match.group(1)}{marker}{match.group(3)}{body}{ending}"


def editable_shape(line: str) -> tuple[str, str, str, tuple[str, ...]] | None:
    """A line without its marker and its `done:` and `note:` fields: what an edit must keep."""
    match = _ITEM_LINE.match(_strip_ending(line))
    if match is None:
        return None
    parts = _split_fields(match.group(4))
    others = tuple(
        parts[i] + parts[i + 1] for i in range(1, len(parts), 2) if _field_name(parts[i + 1]) is None
    )
    # Trailing spaces after the text are not part of the shape: adding a field to an item
    # with no text puts the separator right after the marker.
    return match.group(1), (match.group(3) + parts[0]).rstrip(" \t"), _ending(line), others


def replace_item_lines(text: str, edits: dict[int, tuple[str, str | None, str | None]]) -> str:
    """Apply `edit_item_line` to the lines at the given positions; nothing else changes."""
    lines = split_lines(text)
    indices = item_line_indices(text)
    for position, (status, date, note) in edits.items():
        index = indices.get(position)
        if index is None:
            raise ValueError("item_not_found")
        lines[index] = edit_item_line(lines[index], status, date, note)
    return "".join(lines)


def append_item_lines(text: str, items: list[TrackingItem]) -> str:
    """Append new item lines at the end, in the line ending of the file."""
    added = [format_item_line(item) for item in items]
    lines = split_lines(text)
    if not lines:
        return "\n".join(added) + "\n"
    last = lines[-1]
    had_final = _ending(last) != ""
    newline = _ending(last) or (_ending(lines[-2]) if len(lines) > 1 else "") or "\n"
    block = newline.join(added)
    return text + ("" if had_final else newline) + block + (newline if had_final else "")


def only_appended_item_lines(old: bytes, new: bytes, count: int) -> bool:
    """`new` starts with `old` and adds exactly `count` lines, all of them checklist items.

    The only change allowed to the old bytes is a line ending added after an old last line
    that had none.
    """
    if not new.startswith(old):
        return False
    tail = new[len(old):]
    if old and not old.endswith((b"\n", b"\r")):
        for ending in (b"\r\n", b"\n", b"\r"):
            if tail.startswith(ending):
                tail = tail[len(ending):]
                break
        else:
            return False
    try:
        added = split_lines(tail.decode("utf-8"))
    except UnicodeDecodeError:
        return False
    return len(added) == count and all(is_item_line(line) for line in added)


def only_target_item_lines_changed(old: bytes, new: bytes, positions: set[int]) -> bool:
    """Same lines, and only the item lines at `positions` differ, each only in its marker,
    its `done:` and its `note:` fields."""
    try:
        old_text, new_text = old.decode("utf-8"), new.decode("utf-8")
    except UnicodeDecodeError:
        return False
    old_lines, new_lines = split_lines(old_text), split_lines(new_text)
    if len(old_lines) != len(new_lines):
        return False
    indices = item_line_indices(old_text)
    targets = {indices.get(pos) for pos in positions}
    if None in targets or targets != {item_line_indices(new_text).get(pos) for pos in positions}:
        return False
    for index, (before, after) in enumerate(zip(old_lines, new_lines, strict=True)):
        if before == after:
            continue
        if index not in targets:
            return False
        shape = editable_shape(before)
        if shape is None or shape != editable_shape(after):
            return False
    return True
