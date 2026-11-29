"""One-time migration: fill `attachments` from the Obsidian links in each body.

docs/adr/018-attachments.md, section 4. Only the front matter changes, and the
whole migration is one commit. `--dry-run` prints four counts and never a name.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .gitrepo import GitError, GitRepo
from .records import (
    ATTACHMENTS_FOLDER,
    RecordError,
    attachment_path,
    is_plain_file_name,
    parse_record,
)

_LINK = re.compile(r"!?\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
COMMIT_MESSAGE = "migrate attachments"


@dataclass
class MigrationPlan:
    changes: dict[str, str] = field(default_factory=dict)  # relative path -> new text
    linked: set[tuple[str, str]] = field(default_factory=set)
    unlinked: int = 0
    missing_links: int = 0

    def counts(self) -> dict[str, int]:
        return {
            "records_changed": len(self.changes),
            "files_linked": len(self.linked),
            "files_unlinked": self.unlinked,
            "links_to_missing_files": self.missing_links,
        }


def _linked_names(rel: str, domain: str, body: str) -> tuple[list[str], int]:
    """Names in `<domain>/attachments/` that the body links to, and the missing-link count."""
    names: list[str] = []
    missing = 0
    folder = posixpath.dirname(rel)
    for match in _LINK.finditer(body):
        target = match.group(1).strip()
        if f"{ATTACHMENTS_FOLDER}/" not in target:
            continue  # a link to another note, not to an original
        resolved = posixpath.normpath(posixpath.join(folder, target))
        prefix = f"{domain}/{ATTACHMENTS_FOLDER}/"
        name = resolved[len(prefix):] if resolved.startswith(prefix) else ""
        if name and is_plain_file_name(name):
            if name not in names:
                names.append(name)
        else:
            missing += 1
    return names, missing


_EMPTY_KEY = re.compile(r"^attachments:\s*(\[\s*\]|null|~|Null|NULL)?\s*$")


def _empty_key_line(lines: list[str], end: int) -> int | None:
    """Index of an empty `attachments:` line (`[]`, `null`, `~` or nothing), else None.

    Raises ValueError when the key exists in another form: never write a second key.
    """
    found = None
    for i in range(1, end):
        if lines[i].startswith("attachments:"):
            nxt = lines[i + 1] if i + 1 < end else ""
            if found is not None or not _EMPTY_KEY.match(lines[i].rstrip("\r\n")) or nxt[:1] in ("-", " ", "\t"):
                raise ValueError("attachments key in an unexpected form")
            found = i
    return found


def with_attachments(text: str, names: list[str]) -> str:
    """Set the `attachments` list just before the closing `---`. Nothing else changes.

    An empty `attachments:` line (`[]`, `null`) is replaced, so the key never repeats.
    """
    lines = text.splitlines(keepends=True)
    end = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    empty = _empty_key_line(lines, end)
    if empty is not None:
        del lines[empty]
        end -= 1
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    block = yaml.safe_dump({"attachments": names}, sort_keys=False, allow_unicode=True,
                           default_flow_style=False, width=1_000_000)
    inserted = [line + newline for line in block.splitlines()]
    return "".join(lines[:end] + inserted + lines[end:])


def plan_migration(root: Path) -> MigrationPlan:
    plan = MigrationPlan()
    listed: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root).as_posix()
        parts = rel.split("/")
        if len(parts) > 2 and parts[1] == ATTACHMENTS_FOLDER:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            record = parse_record(text, rel)
        except (RecordError, UnicodeDecodeError):
            continue
        names, missing = _linked_names(rel, record.domain, record.body)
        existing = [
            n for n in names
            if (path := attachment_path(root, record.domain, n)) is not None and path.is_file()
        ]
        plan.missing_links += missing + len(names) - len(existing)
        plan.linked.update((record.domain, n) for n in existing)
        listed.update((record.domain, n) for n in record.attachments)
        if existing and not record.attachments:
            try:
                plan.changes[rel] = with_attachments(text, existing)
            except ValueError:
                continue  # left for a manual edit; never a duplicate key
    for folder in sorted(root.glob(f"*/{ATTACHMENTS_FOLDER}")):
        domain = folder.parent.name
        for item in folder.iterdir():
            if item.is_file() and not item.is_symlink() and not item.name.startswith("."):
                key = (domain, item.name)
                if key not in plan.linked and key not in listed:
                    plan.unlinked += 1
    return plan


def _check_only_front_matter(old: str, new: str, rel: str, names: list[str]) -> None:
    before = parse_record(old, rel)
    after = parse_record(new, rel)
    if (
        after.body != before.body
        or after.id != before.id
        or after.title != before.title
        or after.date != before.date
        or after.review_status != before.review_status
        or list(after.attachments) != names
    ):
        raise RecordError("migration_mismatch", rel, "migration would change more than attachments")


def run_migration(root: Path, repo: GitRepo | None = None) -> dict[str, int]:
    """Apply the plan and make one commit. On failure, every file is restored."""
    repo = repo or GitRepo(root)
    with repo.write_lock():
        plan = plan_migration(root)
        if not plan.changes:
            return plan.counts()
        originals: dict[str, bytes] = {}
        try:
            for rel, text in plan.changes.items():
                path = root / rel
                old = path.read_bytes()
                names = [n for n in parse_record(text, rel).attachments]
                _check_only_front_matter(old.decode("utf-8"), text, rel, names)
                originals[rel] = old
                path.write_bytes(text.encode("utf-8"))
            repo.commit(sorted(plan.changes), COMMIT_MESSAGE)
        except (GitError, OSError, ValueError):  # RecordError is a ValueError
            for rel, old in originals.items():
                (root / rel).write_bytes(old)
            repo.unstage(sorted(plan.changes))
            raise
        return plan.counts()
