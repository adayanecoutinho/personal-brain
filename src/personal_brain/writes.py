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
import sqlite3
import string
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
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
from .notice import count_skipped, index_notice, read_skipped
from .records import (
    ATTACHMENTS_FOLDER,
    DOMAIN_EVENT_TYPES,
    ID_PATTERN,
    ORIGIN_MAX_CHARS,
    UNREADABLE_FOLDER,
    Record,
    RecordError,
    _split_front_matter,
    attachments_dir,
    check_attachments,
    ids_in_use,
    is_calendar_date,
    parse_record,
    validate_records,
)
from .refresh import IndexRefresher
from .search import reading
from .tracking import (
    MAX_ITEMS_PER_RECORD,
    TRACKABLE_TYPES,
    TrackingItem,
    append_item_lines,
    counts_of,
    expected_item,
    format_item_line,
    only_appended_item_lines,
    only_target_item_lines_changed,
    parse_checklist,
    replace_item_lines,
    tracking_path,
    tracking_record_id,
    tracking_title,
    validate_new_items,
    validate_status_update,
)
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
    "source": "sources",
    "course": "courses",
    "tracking": "tracking",
}

_STATUS_LINE = re.compile(r"""^review_status:\s*(['"]?)(pending|confirmed)\1\s*$""")

# Error codes, safe to return and to log
INSUFFICIENT_SCOPE = "insufficient_scope"
NOT_FOUND = "not_found"
COMMIT_FAILED = "commit_failed"
INTERNAL_ERROR = "internal_error"
REPO_LOCKED = "repo_locked"
# The answers that can be read as "it is not there" or "it cannot be used" (ADR 027).
NOTICE_ERRORS = frozenset({NOT_FOUND, "item_not_found", "invalid_record"})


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
    if (
        not isinstance(event_type, str)
        or event_type not in DOMAIN_EVENT_TYPES[domain]
        or event_type == "tracking"  # only track_items creates these (ADR 020)
    ):
        raise WriteError("unknown_event_type")
    if not isinstance(date, str) or not is_calendar_date(date.strip()):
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


class _Scan:
    """What one write read from the disk. `errors` stays None until it does (ADR 027)."""

    def __init__(self) -> None:
        self.records: list[Record] = []
        self.errors: list[RecordError] | None = None

    def find(self, root: Path, record_id: str) -> Record | None:
        self.records, self.errors = validate_records(root)
        return next((record for record in self.records if record.id == record_id), None)

    def require_indexed(self, source: str) -> None:
        """Refuse a checklist that search does not show, for example one with a repeated id."""
        if all(record.source != source for record in self.records):
            raise WriteError("invalid_record")


class Writer:
    """Writes to the data repository. Only a service that runs with `--writable` has one."""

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

    # --- index notice (ADR 027) ---------------------------------------------

    def _reindex(self) -> bool:
        """Rebuild after a commit. False when search does not show this change yet."""
        try:
            return self.refresher.rebuild()
        except Exception:  # noqa: BLE001 - after a commit, this is not an error of the write
            return False

    def _with_notice(
        self,
        result: dict,
        domains: Iterable[str],
        *,
        unindexed: bool = False,
        errors: list[RecordError] | None = None,
    ) -> dict:
        """`result` with `index_notice` when there is something to say.

        `errors` comes from the scan of a refused write: the disk may be ahead of the index.
        """
        # Before the index is opened: a rebuild in between can only add a notice, never drop it.
        failure = self.refresher.failure
        try:
            with reading(self.refresher.db_path) as conn:
                skipped = read_skipped(conn)
        except sqlite3.Error:
            skipped = None
        out_of_date = failure is not None or skipped is None
        if errors is not None:
            skipped = count_skipped(errors)
            if any(e.code == UNREADABLE_FOLDER for e in errors):
                out_of_date, failure = True, "other"  # this scan is newer than the last rebuild
        notice = index_notice(
            skipped,
            domains,
            out_of_date=out_of_date,
            unindexed=unindexed,
            mass_invalid=failure == "mass_invalid",
        )
        return {**result, "index_notice": notice} if notice else result

    def _refused(self, code: str, domains: Iterable[str], errors: list[RecordError] | None) -> dict:
        answer = {"error": code}
        return self._with_notice(answer, domains, errors=errors) if code in NOTICE_ERRORS else answer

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
        read_domains: Iterable[str] | None = None,
    ) -> dict:
        """`read_domains` is what the notice may count; by default, the write domains."""
        write_domains = set(write_domains)
        readable = write_domains if read_domains is None else set(read_domains)
        try:
            entry = validate_input(domain, event_type, date, title, body, source, attachments)
            if entry.domain not in write_domains:
                raise WriteError(INSUFFICIENT_SCOPE)
            with self.repo.write_lock():
                result = self._add_locked(entry, subject, readable)
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code)
            return self._refused(exc.code, readable, None)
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

    def _add_locked(self, entry: EntryInput, subject: str, readable: set[str]) -> dict:
        staged = self._resolve_uploads(entry.attachments, entry.domain, subject)
        existing_ids = ids_in_use(*validate_records(self.root))
        for _ in range(5):
            record_id = new_record_id(entry.date, entry.title)
            rel = record_path(entry.domain, entry.event_type, record_id)
            if record_id not in existing_ids and not (self.root / rel).exists():
                break
        else:
            raise WriteError("id_collision")
        if not ID_PATTERN.fullmatch(record_id):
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
        unindexed = not self._reindex()
        return self._with_notice(
            {
                "id": record_id,
                "review_status": "pending",
                "source": rel,
                "attachments": names,
            },
            readable,
            unindexed=unindexed,
        )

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
        read_domains = set(read_domains)
        scan = _Scan()
        try:
            if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
                raise WriteError(NOT_FOUND)
            with self.repo.write_lock():
                result = self._confirm_locked(record_id, read_domains, set(write_domains), scan)
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code, record_id if isinstance(record_id, str) else None)
            return self._refused(exc.code, read_domains, scan.errors)
        except GitError as exc:
            code = _git_code(exc)
            events.event(events.ENTRY_REJECTED, code, record_id)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(events.ENTRY_REJECTED, INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(events.ENTRY_CONFIRMED, "ok" if result["changed"] else "noop", record_id)
        return result

    def _confirm_locked(
        self, record_id: str, read_domains: set[str], write_domains: set[str], scan: _Scan
    ) -> dict:
        record = scan.find(self.root, record_id)
        if record is None or record.domain not in read_domains:
            raise WriteError(NOT_FOUND)  # same answer as "outside your scope"
        if record.domain not in write_domains:
            raise WriteError(INSUFFICIENT_SCOPE)
        if record.review_status == "confirmed":
            unchanged = {"id": record_id, "review_status": "confirmed", "changed": False}
            return self._with_notice(unchanged, read_domains)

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
        unindexed = not self._reindex()
        return self._with_notice(
            {"id": record_id, "review_status": "confirmed", "changed": True},
            read_domains,
            unindexed=unindexed,
        )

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
        read_domains = set(read_domains)
        scan = _Scan()
        try:
            if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
                raise WriteError(NOT_FOUND)
            if not isinstance(upload_ids, list | tuple) or not upload_ids:
                raise WriteError("upload_not_received")
            if len(upload_ids) > MAX_ATTACHMENTS:
                raise WriteError("too_many_attachments")
            if not all(isinstance(item, str) for item in upload_ids) or len(set(upload_ids)) != len(upload_ids):
                raise WriteError("upload_not_received")
            with self.repo.write_lock():
                result = self._attach_locked(
                    record_id, list(upload_ids), read_domains, set(write_domains), subject, scan
                )
        except WriteError as exc:
            events.event(events.ENTRY_REJECTED, exc.code)
            return self._refused(exc.code, read_domains, scan.errors)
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
        self, record_id: str, upload_ids: list[str], read_domains: set[str], write_domains: set[str],
        subject: str, scan: _Scan,
    ) -> dict:
        # The record is read from the disk, inside the lock, never from the index.
        record = scan.find(self.root, record_id)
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
        unindexed = not self._reindex()
        return self._with_notice(
            {
                "id": record_id,
                "review_status": record.review_status,
                "source": record.source,
                "attachments": names,
                "attachments_total": len(before.attachments) + len(names),
            },
            read_domains,
            unindexed=unindexed,
        )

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

    # --- track_items / set_item_status (ADR 020) ----------------------------

    def track_items(
        self,
        record_id: str,
        items: list[dict],
        status: str = "open",
        date: str | None = None,
        *,
        read_domains: Iterable[str],
        write_domains: Iterable[str],
    ) -> dict:
        """Create or extend the tracking checklist of a record (ADR 020)."""
        logged = [events.TRACKING_CREATED]
        read_domains = set(read_domains)
        scan = _Scan()
        try:
            new_items, _status, _item_date = validate_new_items(items, status, date)
            if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
                raise WriteError(NOT_FOUND)
            with self.repo.write_lock():
                result = self._track_locked(
                    record_id, new_items, read_domains, set(write_domains), logged, scan
                )
        except WriteError as exc:
            events.event(logged[0], exc.code)
            return self._refused(exc.code, read_domains, scan.errors)
        except ValueError as exc:
            # validate_new_items raises ValueError(code)
            code = str(exc)
            if code not in {
                "invalid_item", "invalid_status", "invalid_date", "too_many_items",
            }:
                events.event(logged[0], INTERNAL_ERROR)
                return {"error": INTERNAL_ERROR}
            events.event(logged[0], code)
            return {"error": code}
        except GitError as exc:
            code = _git_code(exc)
            events.event(logged[0], code)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(logged[0], INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(logged[0], "ok")
        return result

    def _track_locked(
        self,
        record_id: str,
        new_items: list[TrackingItem],
        read_domains: set[str],
        write_domains: set[str],
        logged: list[str],
        scan: _Scan,
    ) -> dict:
        # One scan of the records: it finds the tracked record and the ids already taken.
        record = scan.find(self.root, record_id)
        if record is None or record.domain not in read_domains:
            raise WriteError(NOT_FOUND)
        if record.domain not in write_domains:
            raise WriteError(INSUFFICIENT_SCOPE)
        if record.event_type not in TRACKABLE_TYPES:
            raise WriteError("untrackable_type")

        tracked_path = self.root / record.source
        tracked_original = tracked_path.read_bytes()
        rel = tracking_path(record.domain, record.id)
        path = self.root / rel
        created = not path.exists()
        logged[0] = events.TRACKING_CREATED if created else events.TRACKING_UPDATED

        if created:
            existing_items: list[TrackingItem] = []
            original = b""
            new_text = self._render_tracking(record, new_items, ids_in_use(scan.records, scan.errors))
            new_bytes = new_text.encode("utf-8")
        else:
            scan.require_indexed(rel)
            original = path.read_bytes()
            try:
                old_text = original.decode("utf-8")
                before = parse_record(old_text, rel)
            except (UnicodeDecodeError, RecordError) as exc:
                raise WriteError("invalid_record") from exc
            if before.tracks != record.id:
                raise WriteError("invalid_record")
            existing_items, _errors = parse_checklist(before.body, rel)
            if len(existing_items) + len(new_items) > MAX_ITEMS_PER_RECORD:
                raise WriteError("too_many_items")
            # Positions of the new items continue after the ones already there.
            shifted = [
                replace(item, position=len(existing_items) + item.position) for item in new_items
            ]
            new_text = append_item_lines(old_text, shifted)
            new_bytes = new_text.encode("utf-8")
            self._check_track_append(original, new_bytes, rel, existing_items, shifted)

        tmp = path.with_name(f".{path.name}.track")
        replaced = False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(new_bytes)
            if created and path.exists():
                raise WriteError(COMMIT_FAILED)  # create-only
            os.replace(tmp, path)
            replaced = True
            written = path.read_bytes()
            if written != new_bytes:
                raise WriteError("invalid_record")
            parse_record(written.decode("utf-8"), rel)
            if tracked_path.read_bytes() != tracked_original:
                raise WriteError("invalid_record")
            self.repo.commit([rel], f"track {record_id}")
        except BaseException as exc:
            tmp.unlink(missing_ok=True)
            if replaced:
                if created:
                    path.unlink(missing_ok=True)
                    try:
                        path.parent.rmdir()
                    except OSError:
                        pass
                else:
                    path.write_bytes(original)
            _best_effort(lambda: self.repo.unstage([rel]))
            if isinstance(exc, WriteError | GitError):
                raise
            if isinstance(exc, OSError | RecordError):
                raise WriteError(COMMIT_FAILED) from exc
            raise

        unindexed = not self._reindex()
        all_items = existing_items + [
            replace(item, position=len(existing_items) + item.position) for item in new_items
        ]
        return self._with_notice(
            {
                "id": record_id,
                "source": rel,
                "created": created,
                "items_added": len(new_items),
                "items_total": len(all_items),
                "tracking": counts_of(all_items),
            },
            read_domains,
            unindexed=unindexed,
        )

    def _render_tracking(
        self, record: Record, items: list[TrackingItem], existing_ids: set[str]
    ) -> str:
        record_id = tracking_record_id(record.id)
        if record_id is None or record_id in existing_ids:
            title = tracking_title(record.title)
            for _ in range(5):
                record_id = new_record_id(record.date, title)
                if record_id not in existing_ids:
                    break
            else:
                raise WriteError("id_collision")
        meta = {
            "id": record_id,
            "event_type": "tracking",
            "date": record.date,
            "tracks": record.id,
            "review_status": "confirmed",
            "confirmed_at": self.now(),
            "title": tracking_title(record.title),
        }
        body = "\n".join(format_item_line(item) for item in items)
        text = render_record(meta, body)
        try:
            parsed = parse_record(text, tracking_path(record.domain, record.id))
        except RecordError as exc:
            raise WriteError("invalid_record") from exc
        if (
            parsed.event_type != "tracking"
            or parsed.tracks != record.id
            or parsed.review_status != "confirmed"
            or parsed.date != record.date
        ):
            raise WriteError("invalid_record")
        return text

    @staticmethod
    def _check_track_append(
        old: bytes,
        new: bytes,
        rel: str,
        before_items: list[TrackingItem],
        added: list[TrackingItem],
    ) -> None:
        if not only_appended_item_lines(old, new, len(added)):
            raise WriteError("invalid_record")
        try:
            old_text, new_text = old.decode("utf-8"), new.decode("utf-8")
            after = parse_record(new_text, rel)
            before = parse_record(old_text, rel)
            old_meta = _split_front_matter(old_text, rel)[0]
            new_meta = _split_front_matter(new_text, rel)[0]
        except (UnicodeDecodeError, RecordError) as exc:
            raise WriteError("invalid_record") from exc
        after_items, _errors = parse_checklist(after.body, rel)
        expected = before_items + added
        if (
            new_meta != old_meta
            or after.review_status != before.review_status
            or after.tracks != before.tracks
            or after.body[: len(before.body)] != before.body
            or [(i.text, i.kind, i.status, i.date, i.note) for i in after_items]
            != [(i.text, i.kind, i.status, i.date, i.note) for i in expected]
        ):
            raise WriteError("invalid_record")

    def set_item_status(
        self,
        record_id: str,
        items: list[int],
        status: str,
        date: str | None = None,
        note: str | None = None,
        *,
        read_domains: Iterable[str],
        write_domains: Iterable[str],
    ) -> dict:
        """Change the state of one or more checklist items (ADR 020)."""
        read_domains = set(read_domains)
        scan = _Scan()
        try:
            if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
                raise WriteError(NOT_FOUND)
            with self.repo.write_lock():
                result = self._set_status_locked(
                    record_id, items, status, date, note, read_domains, set(write_domains), scan
                )
        except WriteError as exc:
            events.event(events.TRACKING_UPDATED, exc.code)
            return self._refused(exc.code, read_domains, scan.errors)
        except ValueError as exc:
            code = str(exc)
            if code not in {"invalid_item", "invalid_status", "invalid_date", "item_not_found"}:
                events.event(events.TRACKING_UPDATED, INTERNAL_ERROR)
                return {"error": INTERNAL_ERROR}
            events.event(events.TRACKING_UPDATED, code)
            return self._refused(code, read_domains, scan.errors)
        except GitError as exc:
            code = _git_code(exc)
            events.event(events.TRACKING_UPDATED, code)
            return {"error": code}
        except Exception:  # noqa: BLE001 - an OSError or sqlite3.Error message can name a path
            events.event(events.TRACKING_UPDATED, INTERNAL_ERROR)
            return {"error": INTERNAL_ERROR}
        events.event(events.TRACKING_UPDATED, "ok")
        return result

    def _set_status_locked(
        self,
        record_id: str,
        raw_positions: list[int],
        status: str,
        date: str | None,
        note: str | None,
        read_domains: set[str],
        write_domains: set[str],
        scan: _Scan,
    ) -> dict:
        record = scan.find(self.root, record_id)
        if record is None or record.domain not in read_domains:
            raise WriteError(NOT_FOUND)
        if record.domain not in write_domains:
            raise WriteError(INSUFFICIENT_SCOPE)
        if record.event_type not in TRACKABLE_TYPES:
            raise WriteError("untrackable_type")

        tracked_path = self.root / record.source
        tracked_original = tracked_path.read_bytes()
        rel = tracking_path(record.domain, record.id)
        path = self.root / rel
        if not path.exists():
            raise WriteError("item_not_found")
        scan.require_indexed(rel)

        original = path.read_bytes()
        try:
            old_text = original.decode("utf-8")
            before = parse_record(old_text, rel)
        except (UnicodeDecodeError, RecordError) as exc:
            raise WriteError("invalid_record") from exc
        if before.tracks != record.id:
            raise WriteError("invalid_record")
        existing, _errors = parse_checklist(before.body, rel)
        positions, status, item_date, new_note = validate_status_update(
            raw_positions, status, date, note, existing=existing
        )
        by_pos = {item.position: item for item in existing}
        edits = {pos: (status, item_date, new_note) for pos in positions}
        expected = {
            pos: expected_item(by_pos[pos], status, item_date, new_note) for pos in positions
        }
        new_text = replace_item_lines(old_text, edits)
        new_bytes = new_text.encode("utf-8")
        self._check_status_edit(original, new_bytes, rel, existing, expected)

        tmp = path.with_name(f".{path.name}.track")
        replaced = False
        try:
            tmp.write_bytes(new_bytes)
            os.replace(tmp, path)
            replaced = True
            written = path.read_bytes()
            if written != new_bytes:
                raise WriteError("invalid_record")
            if tracked_path.read_bytes() != tracked_original:
                raise WriteError("invalid_record")
            self.repo.commit([rel], f"track {record_id}")
        except BaseException as exc:
            tmp.unlink(missing_ok=True)
            if replaced:
                path.write_bytes(original)
            _best_effort(lambda: self.repo.unstage([rel]))
            if isinstance(exc, WriteError | GitError):
                raise
            if isinstance(exc, OSError | RecordError):
                raise WriteError(COMMIT_FAILED) from exc
            raise

        unindexed = not self._reindex()
        after_items, _ = parse_checklist(parse_record(new_text, rel).body, rel)
        return self._with_notice(
            {
                "id": record_id,
                "source": rel,
                "updated": positions,
                "tracking": counts_of(after_items),
            },
            read_domains,
            unindexed=unindexed,
        )

    @staticmethod
    def _check_status_edit(
        old: bytes,
        new: bytes,
        rel: str,
        before_items: list[TrackingItem],
        updates: dict[int, TrackingItem],
    ) -> None:
        if not only_target_item_lines_changed(old, new, set(updates)):
            raise WriteError("invalid_record")
        try:
            old_text, new_text = old.decode("utf-8"), new.decode("utf-8")
            after = parse_record(new_text, rel)
            before = parse_record(old_text, rel)
            old_meta = _split_front_matter(old_text, rel)[0]
            new_meta = _split_front_matter(new_text, rel)[0]
        except (UnicodeDecodeError, RecordError) as exc:
            raise WriteError("invalid_record") from exc
        after_items, _errors = parse_checklist(after.body, rel)
        expected = [updates.get(item.position, item) for item in before_items]
        if (
            new_meta != old_meta
            or after.review_status != before.review_status
            or after.tracks != before.tracks
            or [(i.text, i.kind) for i in after_items] != [(i.text, i.kind) for i in before_items]
            or [(i.status, i.date, i.note, i.text, i.kind) for i in after_items]
            != [(i.status, i.date, i.note, i.text, i.kind) for i in expected]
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
