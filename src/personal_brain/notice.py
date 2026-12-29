"""The notice that says what search is missing (docs/adr/027-serve-without-invalid-records.md).

It depends only on the state of the index and on the domains the caller may read, never on
the id or the words that were asked for: a notice about one id would confirm that it exists.
It never carries a name, an id, an error code or the name of a domain.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable

from .records import DOMAINS, UNREADABLE_FOLDER, RecordError

SAVED_NOT_INDEXED = (
    "This change was saved, but search does not show it yet. Do not save it again."
)
OUT_OF_DATE = "Search is out of date: recent records and changes may not appear."
OUTSIDE_FOLDERS = "Something stored outside the known folders is not in search."
CLOSING = (
    "Do not conclude that a record does not exist or that there is no restriction. "
    "Tell the owner."
)

NO_DOMAIN = ""  # a file outside the known folders: no scope can own it

# (domain, error code, count), as stored in `index_skipped`
Skipped = list[tuple[str, str, int]]


def _domain_of(source: str) -> str:
    """The domain by the path alone: an unreadable file has one too."""
    first, _, rest = source.partition("/")
    return first if rest and first in DOMAINS else NO_DOMAIN


def count_skipped(errors: Iterable[RecordError]) -> Skipped:
    """Records left out, by domain and code. A folder that cannot be listed is not a record."""
    counts = Counter(
        (_domain_of(error.source), error.code)
        for error in errors
        if error.fatal and error.code != UNREADABLE_FOLDER
    )
    return [(domain, code, count) for (domain, code), count in sorted(counts.items())]


def read_skipped(conn: sqlite3.Connection) -> Skipped | None:
    """What the index left out, or None when an older version built it and nobody knows."""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'index_skipped'"
    ).fetchone()
    if table is None:
        return None
    return [tuple(row) for row in conn.execute("SELECT domain, code, count FROM index_skipped")]


def index_notice(
    skipped: Skipped | None,
    domains: Iterable[str] | None,
    *,
    out_of_date: bool = False,
    unindexed: bool = False,
) -> str | None:
    """The text for a caller that may read `domains` (None: all of them), or None.

    `unindexed` means that the write of this answer is committed but not in the index.
    """
    readable = DOMAINS if domains is None else set(domains)
    if not readable:
        return None
    sentences = []
    if unindexed:
        sentences.append(SAVED_NOT_INDEXED)
    elif out_of_date or skipped is None:
        sentences.append(OUT_OF_DATE)
    rows = skipped or []
    count = sum(n for domain, _code, n in rows if domain in readable)
    if count == 1:
        sentences.append("1 record is out of search because it has an error.")
    elif count:
        sentences.append(f"{count} records are out of search because they have errors.")
    if any(domain == NO_DOMAIN for domain, _code, _n in rows):
        sentences.append(OUTSIDE_FOLDERS)
    return " ".join([*sentences, CLOSING]) if sentences else None
