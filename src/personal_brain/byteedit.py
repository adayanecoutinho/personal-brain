"""Byte-preserving edits of a record file (docs/adr/019-attach-to-existing-record.md).

`attach_to_entry` and `migrate-attachments` both add originals to a record that
already exists, and both go through this module, so the edit has one implementation
and one set of tests. The text always comes from `bytes.decode`, never from text mode,
so a CRLF record stays CRLF. An edit may only add lines, with these exceptions:

- an empty `attachments:` line (`[]`, `null`, `~` or nothing) is replaced by the list;
- the last line of a file with no final line ending gains one, because a line cannot be
  appended after it otherwise.
"""

from __future__ import annotations

import re

import yaml

from .records import ATTACHMENTS_FOLDER

_ENDINGS = ("\r\n", "\n", "\r")
_EMPTY_VALUE = re.compile(r"^attachments:\s*(\[\s*\]|null|~|Null|NULL)?\s*$")
_ITEM = re.compile(r"^(\s*)-\s+\S")
LINK_PREFIX = f"[[../{ATTACHMENTS_FOLDER}/"


class UnsupportedFrontMatter(ValueError):
    """The `attachments` key is in a form this edit does not touch (flow list, scalar, comment)."""


def line_ending(line: str) -> str:
    """The ending of `line`, or LF when it has none."""
    for ending in _ENDINGS:
        if line.endswith(ending):
            return ending
    return "\n"


def _front_matter_end(lines: list[str]) -> int:
    try:
        return next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    except StopIteration:
        raise UnsupportedFrontMatter("unterminated front matter") from None


def _find_key(lines: list[str], end: int) -> tuple[int | None, str]:
    """(index, kind) of the `attachments` key: kind is "absent", "empty" or "block".

    Raises UnsupportedFrontMatter for any other form, so a second key is never written.
    """
    found: int | None = None
    kind = "absent"
    for i in range(1, end):
        if not lines[i].startswith("attachments:"):
            continue
        match = _EMPTY_VALUE.match(lines[i].rstrip("\r\n"))
        next_is_item = i + 1 < end and _ITEM.match(lines[i + 1]) is not None
        if found is not None or match is None or (match.group(1) is not None and next_is_item):
            raise UnsupportedFrontMatter("attachments key in an unsupported form")
        found = i
        kind = "block" if next_is_item else "empty"
    return found, kind


def add_attachment_names(text: str, names: list[str]) -> str:
    """Add `names` to the `attachments` list in the front matter. Nothing else changes.

    - no key: a block list is added just before the closing `---`;
    - an empty key: it is replaced by the block list, so the key never repeats;
    - a block list (`- name` lines): the new items follow the last one, with its indent.
    """
    lines = text.splitlines(keepends=True)
    end = _front_matter_end(lines)
    index, kind = _find_key(lines, end)
    if kind == "block":
        assert index is not None
        last = index + 1
        indent = _ITEM.match(lines[last]).group(1)  # type: ignore[union-attr]
        while last + 1 < end and _ITEM.match(lines[last + 1]):
            last += 1
        newline = line_ending(lines[last])
        items = [f"{indent}{_item_line(name)}{newline}" for name in names]
        return "".join(lines[: last + 1] + items + lines[last + 1 :])
    if kind == "empty":
        assert index is not None
        del lines[index]
        end -= 1
    newline = line_ending(lines[end - 1])  # same ending as the line just before the new ones
    block = yaml.safe_dump(
        {"attachments": names}, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1_000_000
    )
    inserted = [line + newline for line in block.splitlines()]
    return "".join(lines[:end] + inserted + lines[end:])


def _item_line(name: str) -> str:
    """One `- name` line as the YAML serializer would write it."""
    dumped = yaml.safe_dump([name], allow_unicode=True, default_flow_style=False, width=1_000_000)
    return dumped.rstrip("\n")


def append_body_links(text: str, names: list[str]) -> str:
    """Append one Obsidian link per name at the end of the file, in the line ending of the file.

    A blank line comes first, unless the file already ends in a blank line or in a link. A file
    with no final line ending stays without one: only its old last line gains the ending.
    """
    lines = text.splitlines(keepends=True)
    last = lines[-1]
    had_final = last.endswith(("\n", "\r"))
    newline = line_ending(last if had_final else (lines[-2] if len(lines) > 1 else lines[0]))
    tail = next((line for line in reversed(lines) if line.strip()), "")
    needs_blank = last.strip() != "" and not tail.strip().startswith(LINK_PREFIX)
    links = newline.join(f"{LINK_PREFIX}{name}]]" for name in names)
    return text + ("" if had_final else newline) + (newline if needs_blank else "") + links + (newline if had_final else "")


def only_added_lines(old: bytes, new: bytes) -> bool:
    """Every old line is still in `new`, in order, byte for byte. Lines may only be added.

    Exceptions: one empty `attachments:` line that a new block replaces, and a last old line
    with no ending that gains one.
    """
    old_lines = old.splitlines(keepends=True)
    i = 0
    replaced = False
    for line in new.splitlines(keepends=True):
        if i < len(old_lines) and line != old_lines[i] and not replaced and old_lines[i].startswith(b"attachments:"):
            replaced = True  # the empty key that the new block replaces
            i += 1
        if i < len(old_lines) and (
            line == old_lines[i]
            or (
                i == len(old_lines) - 1
                and not old_lines[i].endswith((b"\n", b"\r"))
                and line.rstrip(b"\r\n") == old_lines[i]
                and line[len(old_lines[i]) :] in (b"\r\n", b"\n", b"\r")
            )
        ):
            i += 1  # an old line, untouched
    return i == len(old_lines)
