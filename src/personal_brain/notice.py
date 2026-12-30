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
# The end of both out-of-date texts. No tool deletes a record, so a second save is a duplicate.
SAVED_EARLIER = (
    "If an earlier answer from this server said that a change was saved, it was saved then, even "
    "if it cannot be found now. Do not save it again, now or later, just because it cannot be "
    "found."
)
OUT_OF_DATE = (
    f"Search is out of date: recent records and changes may not appear. {SAVED_EARLIER}"
)
# Only when the last rebuild stopped because most files are invalid (ADR 027, amendment of
# 2026-12-30): one text in place of OUT_OF_DATE, the other after SAVED_NOT_INDEXED.
MASS_INVALID_OUT_OF_DATE = (
    "Search is out of date because most stored records have errors or are in the wrong place. "
    "Waiting does not fix it: recent records and changes will not appear until this is fixed. "
    f"{SAVED_EARLIER}"
)
MASS_INVALID_NOT_INDEXED = (
    "Most stored records have errors or are in the wrong place, and waiting does not fix it: the "
    "change will not appear until this is fixed. Do not save it again later just because it "
    "cannot be found."
)
OUTSIDE_FOLDERS = "Something stored outside the known folders is not in search."
NO_CONCLUSION = "Do not conclude that a record does not exist or that there is no restriction."
# Only when what is missing can be a health or a training record (ADR 027, amendment).
NO_CLEARANCE = (
    "Until this is fixed, do not say or imply that an activity, a medicine or a food is safe or "
    "allowed for the owner, not even with conditions, and do not give instructions for doing or "
    "taking it. What the owner remembers or feels does not replace a record. Say that you cannot "
    "confirm it from the records. You may quote a record, but not as permission. This notice "
    "alone is not a reason to tell the owner to stop a medicine in use."
)
TELL_OWNER = "Tell the owner."
CLEARANCE_DOMAINS = frozenset({"health", "training"})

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
    mass_invalid: bool = False,
) -> str | None:
    """The text for a caller that may read `domains` (None: all of them), or None.

    `domains` are always the ones the caller reads, also in the answer of a write.
    `unindexed` means that the write of this answer is committed but not in the index.
    `mass_invalid` is why the index is out of date: it only chooses the text.
    """
    readable = DOMAINS if domains is None else set(domains)
    if not readable:
        return None
    sentences = []
    if unindexed:
        sentences.append(SAVED_NOT_INDEXED)
        if mass_invalid:
            sentences.append(MASS_INVALID_NOT_INDEXED)
    elif out_of_date or skipped is None:
        sentences.append(MASS_INVALID_OUT_OF_DATE if mass_invalid else OUT_OF_DATE)
    rows = skipped or []
    count = sum(n for domain, _code, n in rows if domain in readable)
    if count == 1:
        sentences.append("1 record is out of search because it has an error.")
    elif count:
        sentences.append(f"{count} records are out of search because they have errors.")
    outside = any(domain == NO_DOMAIN for domain, _code, _n in rows)
    if outside:
        sentences.append(OUTSIDE_FOLDERS)
    if not sentences:
        return None
    # Not tied to the sentences above: a write that search does not show is the same failure as
    # an index out of date. When nobody knows which domain is missing something, only what the
    # caller reads counts, so the text never tells where an error is.
    sensitive = CLEARANCE_DOMAINS & readable
    unknown_loss = unindexed or out_of_date or skipped is None or outside
    limited = bool(sensitive) and (
        unknown_loss or any(domain in sensitive for domain, _code, _n in rows)
    )
    return " ".join([*sentences, NO_CONCLUSION, *([NO_CLEARANCE] if limited else []), TELL_OWNER])
