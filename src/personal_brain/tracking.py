"""Tracking checklists next to a record (docs/adr/020-tracking-what-was-done.md).

A `tracking` record lives at `health/tracking/<tracked-id>.md`. The body is an
Obsidian checklist; edits go through this module so a CRLF file stays CRLF and
only the intended item lines change (ADR 019, via the same byte-level checks).
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace

from .byteedit import line_ending
from .records import DATE_PATTERN, ID_PATTERN, RecordError

TRACKABLE_TYPES = frozenset({"prescription", "exam", "encounter", "follow_up"})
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

# A checklist line: `- [marker] text (kind)` plus optional `| done:` and `| note:`.
_ITEM_LINE = re.compile(
    r"^-([ \t]*)\[([^\]]*)\]([ \t]+)(.*)$",
)
_KIND_TAIL = re.compile(
    r"^(.*?)\s+\((" + "|".join(sorted(ITEM_KINDS)) + r")\)\s*$",
)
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


def tracking_path(domain: str, record_id: str) -> str:
    return f"{domain}/tracking/{record_id}.md"


def tracking_record_id(tracked_id: str) -> str | None:
    """`<tracked-id>-tracking` when it fits the id pattern; otherwise None."""
    candidate = f"{tracked_id}{TRACKING_ID_SUFFIX}"
    return candidate if ID_PATTERN.match(candidate) else None


def tracking_title(tracked_title: str) -> str:
    title = f"{TRACKING_TITLE_PREFIX}{tracked_title}"
    if len(title) <= TITLE_MAX_CHARS:
        return title
    return title[:TITLE_MAX_CHARS].rstrip()


def valid_item_date(value: str) -> bool:
    """A calendar date with the precision it was given, never inferred."""
    if not DATE_PATTERN.match(value):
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
    """One checklist line, without a line ending."""
    marker = STATUS_MARKERS[item.status or "open"]
    line = f"- [{marker}] {item.text} ({item.kind})"
    if item.status == "done" and item.date:
        line += f"{_FIELD_SPLIT}done: {item.date}"
    if item.note:
        line += f"{_FIELD_SPLIT}note: {item.note}"
    return line


def parse_checklist(body: str, source: str = "") -> tuple[list[TrackingItem], list[RecordError]]:
    """Parse checklist-shaped lines. Unknown markers stay in position (ADR 012)."""
    items: list[TrackingItem] = []
    errors: list[RecordError] = []
    for line in body.splitlines():
        match = _ITEM_LINE.match(line)
        if match is None:
            continue
        position = len(items) + 1
        marker, rest = match.group(2), match.group(4).strip()
        status = MARKERS.get(marker)
        item, error = _parse_rest(position, status, rest, source)
        items.append(item)
        if error is not None:
            errors.append(error)
    return items, errors


def _parse_rest(
    position: int, status: str | None, rest: str, source: str
) -> tuple[TrackingItem, RecordError | None]:
    error = RecordError(
        "invalid_tracking_item", source, "checklist item with an unknown or invalid marker", fatal=False
    )
    if _FIELD_SPLIT in rest:
        head, *fields = rest.split(_FIELD_SPLIT)
    else:
        head, fields = rest, []
    kind_match = _KIND_TAIL.match(head.strip())
    date = None
    note = None
    bad = status is None or kind_match is None
    if kind_match is not None:
        text, kind = kind_match.group(1).strip(), kind_match.group(2)
    else:
        text, kind = head.strip(), "other"
    for field in fields:
        field = field.strip()
        if field.lower().startswith("done:"):
            value = field.split(":", 1)[1].strip()
            if not valid_item_date(value) or date is not None:
                bad = True
            else:
                date = value
        elif field.lower().startswith("note:"):
            value = field.split(":", 1)[1].strip()
            if not value or "|" in value or "\n" in value or note is not None:
                bad = True
            else:
                note = value
        else:
            bad = True
    if not text:
        bad = True
    item = TrackingItem(
        position=position,
        text=text,
        kind=kind,
        status=None if bad else status,
        date=None if bad else date,
        note=None if bad else note,
        invalid=bad,
    )
    return item, (error if bad else None)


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
        parsed.append(
            TrackingItem(position=index, text=text, kind=kind, status=status, date=item_date)
        )
    return parsed, status, item_date


def validate_status_update(
    raw_positions: object,
    status: object,
    date: object = None,
    note: object = None,
    *,
    existing: list[TrackingItem],
) -> tuple[list[int], str, str | None, str | None]:
    """Check a `set_item_status` payload. Raises ValueError with an error code."""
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
        if type(raw) is not int or isinstance(raw, bool) or raw < 1:
            raise ValueError("invalid_item")
        if raw in positions:
            raise ValueError("invalid_item")
        positions.append(raw)
    by_pos = {item.position: item for item in existing}
    for pos in positions:
        if pos not in by_pos:
            raise ValueError("item_not_found")
    return positions, status, item_date, new_note


def updated_item(
    current: TrackingItem, status: str, date: str | None, note: str | None
) -> TrackingItem:
    """Apply a status change, keeping date and note when they were not given."""
    new_date = current.date if date is None else date
    if status != "done":
        new_date = None
    new_note = current.note if note is None else note
    return replace(current, status=status, date=new_date, note=new_note, invalid=False)


def append_item_lines(text: str, items: list[TrackingItem]) -> str:
    """Append formatted item lines, keeping the file's line ending."""
    added = [format_item_line(item) for item in items]
    if not text:
        return "\n".join(added) + "\n"
    lines = text.splitlines(keepends=True)
    last = lines[-1]
    had_final = last.endswith(("\n", "\r"))
    newline = line_ending(last if had_final else (lines[-2] if len(lines) > 1 else last))
    prefix = "" if had_final else newline
    block = newline.join(added)
    suffix = newline if had_final else ""
    return text + prefix + block + suffix


def replace_item_lines(text: str, updates: dict[int, TrackingItem]) -> str:
    """Replace only the checklist lines at the given 1-based positions."""
    lines = text.splitlines(keepends=True)
    position = 0
    had_final = bool(lines) and lines[-1].endswith(("\n", "\r"))
    out: list[str] = []
    for index, line in enumerate(lines):
        raw = line.rstrip("\r\n")
        if _ITEM_LINE.match(raw) is None:
            out.append(line)
            continue
        position += 1
        if position not in updates:
            out.append(line)
            continue
        ending = line[len(raw) :]
        if not ending and index == len(lines) - 1 and not had_final:
            ending = ""
        else:
            ending = ending or line_ending(line)
        out.append(format_item_line(updates[position]) + ending)
    return "".join(out)


def checklist_line_indices(text: str) -> dict[int, int]:
    """Map 1-based item positions to line indices in `text.splitlines(keepends=True)`."""
    found: dict[int, int] = {}
    position = 0
    for index, line in enumerate(text.splitlines(keepends=True)):
        if _ITEM_LINE.match(line.rstrip("\r\n")) is not None:
            position += 1
            found[position] = index
    return found


def only_appended_item_lines(old: bytes, new: bytes) -> bool:
    """Every old line is still in `new`, in order, byte for byte. Lines may only be added."""
    old_lines = old.splitlines(keepends=True)
    i = 0
    for line in new.splitlines(keepends=True):
        if i < len(old_lines) and (
            line == old_lines[i]
            or (
                i == len(old_lines) - 1
                and not old_lines[i].endswith((b"\n", b"\r"))
                and line.rstrip(b"\r\n") == old_lines[i]
                and line[len(old_lines[i]) :] in (b"\r\n", b"\n", b"\r")
            )
        ):
            i += 1
    return i == len(old_lines)


def only_target_item_lines_changed(old: bytes, new: bytes, positions: set[int]) -> bool:
    """Only the checklist lines at `positions` may differ; line count stays the same."""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    if len(old_lines) != len(new_lines):
        return False
    indices = {checklist_line_indices(old.decode("utf-8")).get(pos) for pos in positions}
    if None in indices:
        return False
    for index, (before, after) in enumerate(zip(old_lines, new_lines, strict=True)):
        if before != after and index not in indices:
            return False
    return True
