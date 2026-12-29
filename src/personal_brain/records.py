"""Record format: Markdown files with a YAML front matter header.

A record is the unit of memory. The front matter carries the structured fields
the index needs; the Markdown body carries the human-readable content. The first
folder of a record's path is its domain (health, training, studies).
See docs/adr/004-markdown-yaml-records.md, docs/adr/005-pending-before-confirmed.md
and docs/adr/011-domains-and-scopes.md. Originals listed in `attachments`:
docs/adr/018-attachments.md.
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import os
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date as calendar_date
from pathlib import Path

import yaml

# Each domain declares its own event types. Adding a domain is a deliberate change.
DOMAIN_EVENT_TYPES: dict[str, frozenset[str]] = {
    "health": frozenset({"encounter", "exam", "prescription", "medication_use", "follow_up", "tracking"}),
    "training": frozenset({"methodology", "rule", "restriction"}),
    # Study notes: one note per video, PDF or lesson, and a course index (ADR 023).
    "studies": frozenset({"source", "course", "tracking"}),
}
DOMAINS = frozenset(DOMAIN_EVENT_TYPES)
REVIEW_STATUSES = frozenset({"pending", "confirmed"})
REQUIRED_FIELDS = ("id", "event_type", "date", "review_status", "title")

# A date keeps the precision it was recorded with: year, year-month or full date.
# Nothing is inferred (a record dated "2026-03" never becomes "2026-03-01").
DATE_PATTERN = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
ATTACHMENTS_FOLDER = "attachments"
ORIGIN_MAX_CHARS = 200  # same limit as the writer's `source`
UNREADABLE_FOLDER = "unreadable_folder"
# The machine ran out of something: no file is to blame, so the whole read fails, as with
# MemoryError.
_SHORTAGES = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOMEM})


# A few aliases that repeat each other can stand for billions of values. Notes do not use them.
MAX_ALIASES = 20


class _FrontMatterLoader(yaml.SafeLoader):
    """The safe loader, with a limit on aliases: beyond it the header is invalid (ADR 027)."""

    aliases = 0

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            self.aliases += 1
            if self.aliases > MAX_ALIASES:
                raise yaml.YAMLError("too many aliases")
        return super().compose_node(parent, index)


def is_calendar_date(value: str) -> bool:
    """A date that exists, in one of the three precisions."""
    if not DATE_PATTERN.fullmatch(value):
        return False
    parts = [int(part) for part in value.split("-")]
    try:
        calendar_date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
    except ValueError:
        return False
    return True


class RecordError(ValueError):
    """Raised when a file is not a valid record.

    `code` is a fixed identifier that is safe to log. The message also names the
    source file, which may itself be sensitive: it is only shown on explicit request
    (docs/adr/007-no-content-in-logs.md).
    """

    def __init__(
        self, code: str, source: str, detail: str, *, fatal: bool = True, record_id: str | None = None
    ):
        super().__init__(f"{source}: {detail}")
        self.code = code
        self.source = source
        # Set on `duplicate_id`: the id is in use, although no record has it (ADR 027).
        self.record_id = record_id
        # A non-fatal error is reported, but the record stays readable (ADR 018).
        self.fatal = fatal


@dataclass(frozen=True)
class Record:
    id: str
    domain: str
    event_type: str
    date: str
    review_status: str
    title: str
    body: str
    source: str
    sha256: str
    attachments: tuple[str, ...] = ()
    origin: str | None = None  # where the text came from (the writer's `source`); None when absent or invalid
    origin_invalid: bool = False  # the field exists but is not one line of text (non-fatal, ADR 012)
    tracks: str | None = None  # id of the record this checklist follows (tracking only, ADR 020)



def _read_tracks(meta: dict, event_type: str, source: str) -> str | None:
    """The `tracks` field: required and an id on a tracking record, otherwise ignored."""
    if event_type != "tracking":
        return None
    raw = meta.get("tracks")
    if raw in (None, ""):
        raise RecordError("missing_fields", source, "missing required fields: tracks")
    tracks = str(raw)
    if not ID_PATTERN.fullmatch(tracks):
        raise RecordError("invalid_id", source, f"invalid tracks {tracks!r}")
    return tracks


def _read_origin(meta: dict) -> tuple[str | None, bool]:
    """The `origin` field as (value, invalid). Absent gives (None, False)."""
    if "origin" not in meta or meta["origin"] is None:
        return None, False
    value = meta["origin"]
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > ORIGIN_MAX_CHARS
        or len(value.splitlines()) != 1
        or not all(ch.isprintable() for ch in value)
    ):
        return None, True
    return value.strip(), False


def _date_does_not_exist(front: str) -> bool:
    """Whether the `date` field is what the YAML parser refused (an unquoted 2026-02-30)."""
    try:
        meta = yaml.load(front, Loader=yaml.BaseLoader)
    except Exception:  # noqa: BLE001 - reported as invalid_yaml by the caller
        return False
    date = meta.get("date") if isinstance(meta, dict) else None
    return isinstance(date, str) and not is_calendar_date(date)


def _split_front_matter(text: str, source: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise RecordError("missing_front_matter", source, "missing YAML front matter")
    try:
        end = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    except StopIteration:
        raise RecordError("unterminated_front_matter", source, "unterminated YAML front matter") from None
    try:
        meta = yaml.load("\n".join(lines[1:end]), Loader=_FrontMatterLoader) or {}
    except yaml.YAMLError as exc:
        raise RecordError("invalid_yaml", source, "invalid YAML front matter") from exc
    except MemoryError:
        raise  # the machine, not the file
    except Exception as exc:
        if _date_does_not_exist("\n".join(lines[1:end])):
            raise RecordError("invalid_date", source, "the date does not exist") from exc
        raise RecordError("invalid_yaml", source, "a front matter value cannot be read") from exc
    if not isinstance(meta, dict):
        raise RecordError("invalid_yaml", source, "front matter must be a mapping")
    body = "\n".join(lines[end + 1 :]).strip()
    return meta, body


def domain_of(source: str) -> str:
    """The domain is the first folder of the record's relative path."""
    parts = source.split("/")
    if len(parts) < 2:
        raise RecordError("outside_domain", source, "records must live inside a domain folder")
    if parts[0] not in DOMAINS:
        raise RecordError("unknown_domain", source, f"unknown domain {parts[0]!r}")
    return parts[0]


def parse_record(text: str, source: str) -> Record:
    """Parse one record. `source` is the path relative to the records root."""
    domain = domain_of(source)
    meta, body = _split_front_matter(text, source)

    missing = [field for field in REQUIRED_FIELDS if meta.get(field) in (None, "")]
    if missing:
        raise RecordError("missing_fields", source, f"missing required fields: {', '.join(missing)}")

    record_id = str(meta["id"])
    event_type = str(meta["event_type"])
    date = str(meta["date"])
    review_status = str(meta["review_status"])

    if not ID_PATTERN.fullmatch(record_id):
        raise RecordError("invalid_id", source, f"invalid id {record_id!r}")
    if event_type not in DOMAIN_EVENT_TYPES[domain]:
        raise RecordError(
            "unknown_event_type", source, f"unknown event_type {event_type!r} for domain {domain!r}"
        )
    if review_status not in REVIEW_STATUSES:
        raise RecordError("unknown_review_status", source, f"unknown review_status {review_status!r}")
    if not DATE_PATTERN.fullmatch(date):
        raise RecordError("invalid_date", source, "date must be YYYY, YYYY-MM or YYYY-MM-DD")
    if not is_calendar_date(date):
        raise RecordError("invalid_date", source, "the date does not exist")
    title = str(meta["title"])
    try:
        title.encode("utf-8")
    except UnicodeEncodeError as exc:  # an escape such as "\\ud800": the index cannot store it
        raise RecordError("invalid_yaml", source, "the title is not valid text") from exc
    tracks = _read_tracks(meta, event_type, source)
    raw_attachments = meta.get("attachments")
    if raw_attachments is None:
        attachments: tuple[str, ...] = ()
    elif isinstance(raw_attachments, list):
        attachments = tuple(str(name) for name in raw_attachments)
    else:
        attachments = (str(raw_attachments),)  # reported as invalid_attachment by the caller

    origin, origin_invalid = _read_origin(meta)

    return Record(
        id=record_id,
        domain=domain,
        event_type=event_type,
        date=date,
        review_status=review_status,
        title=title,
        body=body,
        source=source,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        attachments=attachments,
        origin=origin,
        origin_invalid=origin_invalid,
        tracks=tracks,
    )


def is_plain_file_name(name: str) -> bool:
    """A bare file name: no folder, no parent reference, nothing hidden."""
    return (
        bool(name)
        and "/" not in name
        and "\\" not in name
        and ".." not in name
        and not name.startswith(".")
        and name.strip() == name
        and all(ch.isprintable() for ch in name)
    )


def attachments_dir(root: Path, domain: str) -> Path | None:
    """`<root>/<domain>/attachments`, or None if the domain folder or it is a link elsewhere."""
    domain_dir = root / domain
    folder = domain_dir / ATTACHMENTS_FOLDER
    if domain_dir.is_symlink() or folder.is_symlink():
        return None
    try:
        real_root = root.resolve()
        if domain_dir.exists() and domain_dir.resolve() != real_root / domain:
            return None
        if folder.exists() and folder.resolve() != real_root / domain / ATTACHMENTS_FOLDER:
            return None
    except OSError:
        return None
    return folder


def attachment_path(root: Path, domain: str, name: str) -> Path | None:
    """The original's path, or None if the name, a symlink or the resolved path is unsafe."""
    if not is_plain_file_name(name):
        return None
    folder = attachments_dir(root, domain)
    if folder is None:
        return None
    path = folder / name
    if path.is_symlink():
        return None
    try:
        if path.exists() and path.resolve().parent != folder.resolve():
            return None
    except OSError:
        return None
    return path


def check_attachments(root: Path, record: Record) -> tuple[Record, list[RecordError]]:
    """Keep the valid originals of a record. Bad entries become non-fatal errors."""
    if not record.attachments:
        return record, []
    good: list[str] = []
    errors: list[RecordError] = []
    raw = record.attachments
    for name in raw:
        try:
            path = attachment_path(root, record.domain, name)
            found = path is not None and path.is_file()
        except OSError:  # no permission on the folder
            found = False
        if not found:
            errors.append(
                RecordError("invalid_attachment", record.source, "invalid or missing attachment", fatal=False)
            )
            continue
        if name not in good:
            good.append(name)
    if tuple(good) == raw:
        return record, errors
    return replace(record, attachments=tuple(good)), errors


def _markdown_files(root: Path) -> tuple[list[Path], list[RecordError]]:
    """Every `*.md` entry under `root`, and an error per folder that cannot be listed.

    `Path.rglob` skips a folder without permission in silence, so a whole domain could
    vanish (ADR 027). A folder named `x.md` is returned too, and is reported as unreadable.
    """
    found: list[Path] = []
    errors: list[RecordError] = []

    def failed(error: OSError) -> None:
        folder = Path(error.filename) if error.filename else root
        if isinstance(error, FileNotFoundError) and folder != root:
            return  # removed while it was being walked
        try:
            source = folder.relative_to(root).as_posix()
        except ValueError:
            source = "."
        errors.append(RecordError(UNREADABLE_FOLDER, source, "the folder cannot be listed"))

    for folder, folders, files in os.walk(root, onerror=failed):
        if Path(folder) == root and ".git" in folders:
            folders.remove(".git")  # no records there, and its temporary folders come and go
        found += [Path(folder) / name for name in fnmatch.filter([*folders, *files], "*.md")]
    return sorted(found), errors


def _read_record(path: Path, source: str) -> Record:
    """Parse one file. Whatever is wrong with it becomes a `RecordError` of that file."""
    try:
        source.encode("utf-8")
    except UnicodeEncodeError:
        raise RecordError("invalid_file_name", source, "the file name is not valid UTF-8") from None
    try:
        return parse_record(path.read_text(encoding="utf-8"), source)
    except (RecordError, MemoryError):
        raise
    except UnicodeDecodeError:
        raise RecordError("not_utf8", source, "file is not valid UTF-8") from None
    except OSError as exc:
        if exc.errno in _SHORTAGES:
            raise OSError(exc.errno, exc.strerror) from None  # without the path (ADR 007)
        raise RecordError("unreadable", source, "the file cannot be read") from None
    except Exception:  # noqa: BLE001 - for example, a number too long to become text
        raise RecordError("invalid_yaml", source, "a front matter value cannot be read") from None


def _check_record(root: Path, record: Record) -> tuple[Record, list[RecordError]]:
    """The record with its valid originals, and its non-fatal errors."""
    errors: list[RecordError] = []
    if record.origin_invalid:
        errors.append(
            RecordError("invalid_origin", record.source, "origin must be one line of text", fatal=False)
        )
    if record.event_type == "tracking":
        from .tracking import parse_checklist

        _items, item_errors = parse_checklist(record.body, record.source)
        errors.extend(item_errors)
    record, attachment_errors = check_attachments(root, record)
    return record, errors + attachment_errors


def validate_records(root: Path) -> tuple[list[Record], list[RecordError]]:
    """Parse every `*.md` record under `root`, collecting all errors instead of stopping.

    Non-fatal errors (`fatal=False`) keep their record in the list. A repeated id leaves out
    every record that has it, and gives one error per file (ADR 027). No file can make this
    raise: only a failure of the machine does.
    """
    root = Path(root)
    records: list[Record] = []
    paths, errors = _markdown_files(root)
    parsed: list[Record] = []
    for path in paths:
        source = path.relative_to(root).as_posix()
        parts = source.split("/")
        if len(parts) > 2 and parts[1] == ATTACHMENTS_FOLDER:
            continue  # an original stored as Markdown is a file, not a record
        try:
            parsed.append(_read_record(path, source))
        except RecordError as exc:
            errors.append(exc)

    uses = Counter(record.id for record in parsed)
    for record in parsed:
        source = record.source
        if uses[record.id] > 1:
            errors.append(
                RecordError(
                    "duplicate_id",
                    source,
                    f"duplicate id {record.id!r} (in {uses[record.id]} files)",
                    record_id=record.id,
                )
            )
            continue
        try:
            record, record_errors = _check_record(root, record)
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - unexpected, but still of this file only
            errors.append(RecordError("unreadable", source, "the record cannot be checked"))
            continue
        errors.extend(record_errors)
        records.append(record)
    return records, errors


def ids_in_use(records: list[Record], errors: list[RecordError]) -> set[str]:
    """Ids a new record cannot take, including the ones of records left out as repeated."""
    return {record.id for record in records} | {e.record_id for e in errors if e.record_id}


def load_records(root: Path) -> list[Record]:
    """Load every `*.md` record under `root`. Any fatal error stops the load."""
    records, errors = validate_records(root)
    fatal = [error for error in errors if error.fatal]
    if fatal:
        raise fatal[0]
    return records
