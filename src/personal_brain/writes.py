"""Writes from chat: `add_entry`, `confirm_entry` and `attach_to_entry`.

docs/adr/017-writes-from-chat.md; `attach_to_entry` is docs/adr/019-attach-to-existing-record.md.

The model only fills fields. The server validates them, makes the id and the
path, serializes the front matter, checks the result with the reader's own
validation, creates the file without overwriting, and commits it. If the commit
fails, the change is undone. Originals staged through an upload link land in the
same commit as their record (docs/adr/018-attachments.md).
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import string
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import date as calendar_date
from pathlib import Path

import yaml

from . import events
from .byteedit import (
    LINK_PREFIX,
    UnsupportedFrontMatter,
    add_attachment_names,
    append_body_links,
    only_added_lines,
)
from .filetypes import EXTENSIONS
from .gitrepo import GitError, GitRepo
from .records import (
    ATTACHMENTS_FOLDER,
    DATE_PATTERN,
    DOMAIN_EVENT_TYPES,
    ID_PATTERN,
    ORIGIN_MAX_CHARS,
    Record,
    RecordError,
    _split_front_matter,
    attachments_dir,
    check_attachments,
    parse_record,
    validate_records,
)
from .refresh import IndexRefresher
from .uploads import StagedUpload, UploadStore

TITLE_MAX_CHARS = 120
BODY_MAX_BYTES = 20 * 1024
SOURCE_MAX_CHARS = ORIGIN_MAX_CHARS
MAX_ATTACHMENTS = 5
SLUG_MAX_CHARS = 40
ID_RANDOM_CHARS = 4
ATTACHMENT_RANDOM_CHARS = 8
_RANDOM_ALPHABET = string.ascii_lowercase + string.digits

# The folder of each event type inside its domain.
EVENT_TYPE_FOLDERS: dict[str, str] = {
    "encounter": "encounters",
    "exam": "exams",
    "prescription": "prescriptions",
    "medication_use": "medications",
    "follow_up": "follow-ups",
    "methodology": "methodology",
    "rule": "rules",
    "restriction": "restrictions",
}

_STATUS_LINE = re.compile(r"""^review_status:\s*(['"]?)(pending|confirmed)\1\s*$""")

# Error codes, safe to return and to log
INSUFFICIENT_SCOPE = "insufficient_scope"
NOT_FOUND = "not_found"
COMMIT_FAILED = "commit_failed"
INTERNAL_ERROR = "internal_error"
REPO_LOCKED = "repo_locked"


def attachments_rel(domain: str) -> str:
    return f"{domain}/{ATTACHMENTS_FOLDER}"


def _git_code(exc: GitError) -> str:
    return REPO_LOCKED if getattr(exc, "code", "") == REPO_LOCKED else COMMIT_FAILED


class WriteError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _random(n: int) -> str:
    return "".join(secrets.choice(_RANDOM_ALPHABET) for _ in range(n))


def _without_leading_date(slug: str, date: str) -> str:
    """Drop the record's own date from the start of a slug, so the id does not repeat it.

    Only the date of the record goes: another date stays in the slug. A shorter record date
    (YYYY or YYYY-MM) does not eat the start of a longer date written in the title.
    """
    if not date or not slug.startswith(date):
        return slug
    rest = slug[len(date):]
    if len(date) == len("YYYY-MM-DD"):
        return rest.lstrip("-") if not rest[:1].isdigit() else slug
    if rest == "":
        return ""
    if rest[0] == "-" and not re.match(r"-\d{2}(-|$)", rest):
        return rest.lstrip("-")
    return slug


def slugify(title: str, date: str | None = None) -> str:
    """The slug of a title for an id. With `date`, that date is removed from the start first."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")
    if date:
        slug = _without_leading_date(slug, date)
    slug = slug[:SLUG_MAX_CHARS].rstrip("-")
    return slug or "entry"


def new_record_id(date: str, title: str) -> str:
    return f"{date}-{slugify(title, date)}-{_random(ID_RANDOM_CHARS)}"


def record_path(domain: str, event_type: str, record_id: str) -> str:
    return f"{domain}/{EVENT_TYPE_FOLDERS[event_type]}/{record_id}.md"


def _has_control(text: str, allowed: str = "") -> bool:
    return any(unicodedata.category(ch) == "Cc" and ch not in allowed for ch in text)


def _one_line(text: str) -> bool:
    return len(text.splitlines()) == 1 and not _has_control(text)


def _valid_calendar_date(value: str) -> bool:
    if not DATE_PATTERN.match(value):
        return False
    parts = [int(p) for p in value.split("-")]
    try:
        calendar_date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class EntryInput:
    domain: str
    event_type: str
    date: str
    title: str
    body: str
    source: str
    attachments: tuple[str, ...] = ()


def validate_input(
    domain: str,
    event_type: str,
    date: str,
    title: str,
    body: str,
    source: str,
    attachments: Iterable[str] | None = None,
) -> EntryInput:
    """Every field is checked. Nothing is filled in or guessed: an unknown date is refused."""
    if not isinstance(domain, str) or domain not in DOMAIN_EVENT_TYPES:
        raise WriteError("unknown_domain")
    if not isinstance(event_type, str) or event_type not in DOMAIN_EVENT_TYPES[domain]:
        raise WriteError("unknown_event_type")
    if not isinstance(date, str) or not _valid_calendar_date(date.strip()):
        raise WriteError("invalid_date")
    if not isinstance(title, str):
        raise WriteError("invalid_title")
    title = title.strip()
    if not title or len(title) > TITLE_MAX_CHARS or not _one_line(title):
        raise WriteError("invalid_title")
    if not isinstance(body, str):
        raise WriteError("invalid_body")
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body or _has_control(body, "\n\t"):
        raise WriteError("invalid_body")
    if len(body.encode("utf-8")) > BODY_MAX_BYTES:
        raise WriteError("body_too_large")
    if not isinstance(source, str):
        raise WriteError("invalid_source")
    source = source.strip()
    if not source or len(source) > SOURCE_MAX_CHARS or not _one_line(source):
        raise WriteError("invalid_source")
    items = tuple(attachments or ())
    if len(items) > MAX_ATTACHMENTS:
        raise WriteError("too_many_attachments")
    if any(not isinstance(item, str) or not item for item in items) or len(set(items)) != len(items):
        raise WriteError("upload_not_received")
    return EntryInput(domain, event_type, date.strip(), title, body, source, items)


def render_record(meta: dict, body: str) -> str:
    """Front matter from a YAML serializer, never from string concatenation."""
    front = yaml.safe_dump(
        meta, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1_000_000
    )
    return f"---\n{front}---\n{body}\n"


def _attachment_links(names: Iterable[str]) -> str:
    return "\n".join(f"[[../{ATTACHMENTS_FOLDER}/{name}]]" for name in names)


def _utc_now() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Writer:
    """The single writer of the data repository (only `brain-public` runs one)."""

    def __init__(
        self,
        root: Path,
        refresher: IndexRefresher,
        *,
        repo: GitRepo | None = None,
        uploads: UploadStore | None = None,
        now: Callable[[], str] = _utc_now,
    ) -> None:
        self.root = Path(root)
        self.refresher = refresher
        self.repo = repo or GitRepo(self.root)
        self.uploads = uploads
        self.now = now

    # --- add_entry ----------------------------------------------------------

    def add_entry(
        self,
        *,
        domain: str,
        event_type: str,
        date: str,
        title: str,
        body: str,
        source: str,
        attachments: Iterable[str] | None = None,
        write_domains: Iterable[str],
        subject: str,
    ) -> dict:
        try:
            entry = validate_input(domain, event_type, date, title, body, source, attachments)
            if entry.domain not in set(write_domains):
                raise WriteError(INSUFFICIENT_SCOPE)
            with self.repo.write_lock():
                result = self._add_locked(entry, subject)
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code)
            return {"error": exc.code}
        except GitError as exc:
            code = _git_code(exc)
            events.event(events.ENTRY_REJECTED, code)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(events.ENTRY_REJECTED, INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(events.ENTRY_ADDED, "ok", result["id"])
        return result

    def _resolve_uploads(self, upload_ids: Iterable[str], domain: str, subject: str) -> list[StagedUpload]:
        upload_ids = list(upload_ids)
        if not upload_ids:
            return []
        if self.uploads is None:
            raise WriteError("upload_not_received")
        staged: list[StagedUpload] = []
        for upload_id in upload_ids:
            found = self.uploads.staged(upload_id, domain, subject)
            if isinstance(found, str):
                raise WriteError(found)
            if found.media_type not in EXTENSIONS:
                raise WriteError("unsupported_type")
            staged.append(found)
        return staged

    def _add_locked(self, entry: EntryInput, subject: str) -> dict:
        staged = self._resolve_uploads(entry.attachments, entry.domain, subject)
        existing_ids = {r.id for r in validate_records(self.root)[0]}
        for _ in range(5):
            record_id = new_record_id(entry.date, entry.title)
            rel = record_path(entry.domain, entry.event_type, record_id)
            if record_id not in existing_ids and not (self.root / rel).exists():
                break
        else:
            raise WriteError("id_collision")
        if not ID_PATTERN.match(record_id):
            raise WriteError("invalid_title")

        names = [
            f"{entry.date}-{_random(ATTACHMENT_RANDOM_CHARS)}.{EXTENSIONS[item.media_type]}"
            for item in staged
        ]
        body = entry.body
        if names:
            body = f"{body}\n\n{_attachment_links(names)}"
        meta: dict = {
            "id": record_id,
            "event_type": entry.event_type,
            "date": entry.date,
            "review_status": "pending",  # always set by the server (ADR 005)
            "title": entry.title,
            "origin": entry.source,
        }
        if names:
            meta["attachments"] = names
        text = render_record(meta, body)
        self._check_like_reader(text, rel, record_id, entry, body)

        if names and attachments_dir(self.root, entry.domain) is None:
            raise WriteError("invalid_attachment")  # the attachments folder is a symlink
        created: list[Path] = []
        rel_paths = [f"{entry.domain}/{ATTACHMENTS_FOLDER}/{name}" for name in names] + [rel]
        upload_ids = [item.upload_id for item in staged]
        claimed = False
        try:
            if upload_ids:
                # Claimed inside the lock, before the commit: whatever happens after the
                # commit, the same upload can never produce a second record.
                self.uploads.set_claimed(upload_ids)
                claimed = True
            for item, rel_attachment in zip(staged, rel_paths, strict=False):
                target = self.root / rel_attachment
                target.parent.mkdir(parents=True, exist_ok=True)
                with item.path.open("rb") as src, open(target, "xb") as dst:  # create-only
                    created.append(target)
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "x", encoding="utf-8", newline="\n") as handle:  # create-only
                created.append(target)
                handle.write(text)
            parsed = parse_record(target.read_text(encoding="utf-8"), rel)
            if check_attachments(self.root, parsed)[1]:
                raise WriteError("invalid_attachment")
            self.repo.commit(rel_paths, f"add {record_id}")
        except BaseException as exc:
            self._undo_add(rel_paths, created, upload_ids if claimed else [])
            if isinstance(exc, WriteError | GitError):
                raise
            if isinstance(exc, OSError | RecordError):
                raise WriteError(COMMIT_FAILED) from exc
            raise

        # The commit is in the history: nothing below may turn it into an error.
        if upload_ids:
            _best_effort(lambda: self.uploads.drop_staged(upload_ids))
        _best_effort(self.refresher.rebuild)
        return {
            "id": record_id,
            "review_status": "pending",
            "source": rel,
            "attachments": names,
        }

    def _undo_add(self, rel_paths: list[str], created: list[Path], upload_ids: list[str]) -> None:
        _best_effort(lambda: self.repo.unstage(rel_paths))
        for path in created:
            _best_effort(lambda path=path: path.unlink(missing_ok=True))
            try:
                path.parent.rmdir()  # only if this write left it empty
            except OSError:
                pass
        if upload_ids and self.uploads is not None:
            _best_effort(lambda: self.uploads.set_claimed(upload_ids, claimed=False))

    @staticmethod
    def _check_like_reader(text: str, rel: str, record_id: str, entry: EntryInput, body: str) -> None:
        """A record the reader would reject, or read differently, is never written."""
        try:
            parsed = parse_record(text, rel)
        except RecordError as exc:
            raise WriteError("invalid_record") from exc
        if (
            parsed.id != record_id
            or parsed.review_status != "pending"
            or parsed.title != entry.title
            or parsed.date != entry.date
            or parsed.event_type != entry.event_type
            or parsed.body != body
        ):
            raise WriteError("invalid_record")

    # --- confirm_entry ------------------------------------------------------

    def confirm_entry(
        self,
        record_id: str,
        *,
        read_domains: Iterable[str],
        write_domains: Iterable[str],
    ) -> dict:
        try:
            if not isinstance(record_id, str) or not ID_PATTERN.match(record_id):
                raise WriteError(NOT_FOUND)
            with self.repo.write_lock():
                result = self._confirm_locked(record_id, set(read_domains), set(write_domains))
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code, record_id if isinstance(record_id, str) else None)
            return {"error": exc.code}
        except GitError as exc:
            code = _git_code(exc)
            events.event(events.ENTRY_REJECTED, code, record_id)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(events.ENTRY_REJECTED, INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(events.ENTRY_CONFIRMED, "ok" if result["changed"] else "noop", record_id)
        return result

    def _find(self, record_id: str) -> Record | None:
        for record in validate_records(self.root)[0]:
            if record.id == record_id:
                return record
        return None

    def _confirm_locked(self, record_id: str, read_domains: set[str], write_domains: set[str]) -> dict:
        record = self._find(record_id)
        if record is None or record.domain not in read_domains:
            raise WriteError(NOT_FOUND)  # same answer as "outside your scope"
        if record.domain not in write_domains:
            raise WriteError(INSUFFICIENT_SCOPE)
        if record.review_status == "confirmed":
            return {"id": record_id, "review_status": "confirmed", "changed": False}

        path = self.root / record.source
        original = path.read_bytes()
        new_text = confirmed_text(original.decode("utf-8"), self.now())
        before = parse_record(original.decode("utf-8"), record.source)
        try:
            after = parse_record(new_text, record.source)
        except RecordError as exc:
            raise WriteError("invalid_record") from exc
        if after.review_status != "confirmed" or after.body != before.body or after.title != before.title:
            raise WriteError("invalid_record")

        tmp = path.with_name(f".{path.name}.confirm")
        try:
            tmp.write_bytes(new_text.encode("utf-8"))
            os.replace(tmp, path)
            self.repo.commit([record.source], f"confirm {record_id}")
        except (GitError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            path.write_bytes(original)
            self.repo.unstage([record.source])
            if isinstance(exc, GitError):
                raise
            raise WriteError(COMMIT_FAILED) from exc
        _best_effort(self.refresher.rebuild)
        return {"id": record_id, "review_status": "confirmed", "changed": True}

    # --- attach_to_entry ----------------------------------------------------

    def attach_to_entry(
        self,
        record_id: str,
        upload_ids: list[str],
        *,
        read_domains: Iterable[str],
        write_domains: Iterable[str],
        subject: str,
    ) -> dict:
        """Add 1 to 5 staged originals to a record that already exists (ADR 019)."""
        try:
            if not isinstance(record_id, str) or not ID_PATTERN.match(record_id):
                raise WriteError(NOT_FOUND)
            if not isinstance(upload_ids, list | tuple) or not upload_ids:
                raise WriteError("upload_not_received")
            if len(upload_ids) > MAX_ATTACHMENTS:
                raise WriteError("too_many_attachments")
            if not all(isinstance(item, str) for item in upload_ids) or len(set(upload_ids)) != len(upload_ids):
                raise WriteError("upload_not_received")
            with self.repo.write_lock():
                result = self._attach_locked(record_id, list(upload_ids), set(read_domains), set(write_domains), subject)
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code)
            return {"error": exc.code}
        except GitError as exc:
            code = _git_code(exc)
            events.event(events.ENTRY_REJECTED, code)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(events.ENTRY_REJECTED, INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(events.ATTACHMENT_ATTACHED, "ok")  # never the id, a name, a size or a type
        return result

    def _attach_locked(
        self, record_id: str, upload_ids: list[str], read_domains: set[str], write_domains: set[str], subject: str
    ) -> dict:
        # The record is read from the disk, inside the lock, never from the index.
        record = self._find(record_id)
        if record is None or record.domain not in read_domains:
            raise WriteError(NOT_FOUND)  # same answer as "outside your scope"
        if record.domain not in write_domains:
            raise WriteError(INSUFFICIENT_SCOPE)

        path = self.root / record.source
        original = path.read_bytes()
        try:
            old_text = original.decode("utf-8")
            before = parse_record(old_text, record.source)
        except (UnicodeDecodeError, RecordError) as exc:
            raise WriteError("invalid_record") from exc
        if len(before.attachments) + len(upload_ids) > MAX_ATTACHMENTS:
            raise WriteError("too_many_attachments")
        staged = self._resolve_uploads(upload_ids, record.domain, subject)
        if attachments_dir(self.root, record.domain) is None:
            raise WriteError("invalid_attachment")  # the attachments folder is a symlink

        names = self._new_names(record.date, record.domain, staged)
        try:
            new_text = append_body_links(add_attachment_names(old_text, names), names)
        except UnsupportedFrontMatter as exc:
            raise WriteError("unsupported_front_matter") from exc
        new_bytes = new_text.encode("utf-8")
        self._check_attach_edit(original, new_bytes, record, before, names)

        missing_before = len(check_attachments(self.root, before)[1])  # a missing old original is not ours
        created: list[Path] = []
        rel_files = [f"{record.domain}/{ATTACHMENTS_FOLDER}/{name}" for name in names]
        rel_paths = [*rel_files, record.source]
        tmp = path.with_name(f".{path.name}.attach")
        claimed = False
        replaced = False
        try:
            # Claimed inside the lock, before the commit, like add_entry.
            self.uploads.set_claimed(upload_ids)
            claimed = True
            for item, rel_file in zip(staged, rel_files, strict=True):
                target = self.root / rel_file
                target.parent.mkdir(parents=True, exist_ok=True)
                with item.path.open("rb") as src, open(target, "xb") as dst:  # create-only
                    created.append(target)
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
            tmp.write_bytes(new_bytes)
            os.replace(tmp, path)
            replaced = True
            written = path.read_bytes()
            parsed = parse_record(written.decode("utf-8"), record.source)
            if written != new_bytes or len(check_attachments(self.root, parsed)[1]) > missing_before:
                raise WriteError("invalid_attachment")
            self.repo.commit(rel_paths, f"attach {record_id}")
        except BaseException as exc:
            tmp.unlink(missing_ok=True)
            if replaced:
                path.write_bytes(original)  # byte for byte
            self._undo_add(rel_paths, created, upload_ids if claimed else [])
            if isinstance(exc, WriteError | GitError):
                raise
            if isinstance(exc, OSError | RecordError):
                raise WriteError(COMMIT_FAILED) from exc
            raise

        # The commit is in the history: nothing below may turn it into an error.
        _best_effort(lambda: self.uploads.drop_staged(upload_ids))
        _best_effort(self.refresher.rebuild)
        return {
            "id": record_id,
            "review_status": record.review_status,
            "source": record.source,
            "attachments": names,
            "attachments_total": len(before.attachments) + len(names),
        }

    def _new_names(self, date: str, domain: str, staged: list[StagedUpload]) -> list[str]:
        names: list[str] = []
        for item in staged:
            for _ in range(5):
                name = f"{date}-{_random(ATTACHMENT_RANDOM_CHARS)}.{EXTENSIONS[item.media_type]}"
                if name not in names and not (self.root / attachments_rel(domain) / name).exists():
                    names.append(name)
                    break
            else:
                raise WriteError("id_collision")
        return names

    @staticmethod
    def _check_attach_edit(old: bytes, new: bytes, record: Record, before: Record, names: list[str]) -> None:
        """The server checks its own diff before the commit (same line check as the migration)."""
        if not only_added_lines(old, new):
            raise WriteError("invalid_record")
        try:
            old_text, new_text = old.decode("utf-8"), new.decode("utf-8")
            after = parse_record(new_text, record.source)
            old_meta = _split_front_matter(old_text, record.source)[0]
            new_meta = _split_front_matter(new_text, record.source)[0]
        except (UnicodeDecodeError, RecordError) as exc:
            raise WriteError("invalid_record") from exc
        # review_status, confirmed_at and every other field stay as they were.
        expected_meta = {**old_meta, "attachments": [*before.attachments, *names]}
        added = after.body[len(before.body):] if after.body.startswith(before.body) else None
        expected_links = [f"{LINK_PREFIX}{name}]]" for name in names]
        if (
            {k: v for k, v in new_meta.items() if k != "attachments"} != {k: v for k, v in old_meta.items() if k != "attachments"}
            or list(new_meta.get("attachments") or []) != expected_meta["attachments"]
            or list(after.attachments) != expected_meta["attachments"]
            or after.review_status != before.review_status
            or added is None
            or [line.strip() for line in added.splitlines() if line.strip()] != expected_links
        ):
            raise WriteError("invalid_record")


def _best_effort(action: Callable[[], object]) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001, S110 - after a commit, a clean-up failure is not an error
        pass


def confirmed_text(text: str, confirmed_at: str) -> str:
    """Change only `review_status: pending` and add `confirmed_at`. The body is untouched."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise WriteError("unsupported_format")
    end = next((i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---"), None)
    if end is None:
        raise WriteError("unsupported_format")
    matches = [i for i in range(1, end) if _STATUS_LINE.match(lines[i].rstrip("\r\n"))]
    if len(matches) != 1 or any(lines[i].startswith("confirmed_at:") for i in range(1, end)):
        raise WriteError("unsupported_format")
    index = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    stamp = yaml.safe_dump({"confirmed_at": confirmed_at}, default_flow_style=False).strip()
    lines[index] = f"review_status: confirmed{newline}"
    lines.insert(index + 1, f"{stamp}{newline}")
    return "".join(lines)
