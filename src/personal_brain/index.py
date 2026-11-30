"""SQLite FTS5 index built from the records directory.

The index is derived data: it can be deleted and rebuilt at any time without
losing information. A rebuild writes a new file and swaps it in atomically, so a
failed build never replaces a working index. See docs/adr/003-sqlite-fts5-index.md.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .filetypes import UNKNOWN_TYPE, detect_file_type
from .records import Record, attachment_path, load_records
from .search import date_bounds

SCHEMA = """
CREATE TABLE records (
    rowid INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL,
    event_type TEXT NOT NULL,
    date TEXT NOT NULL,
    date_start TEXT NOT NULL,  -- first day the partial date can mean
    date_end TEXT NOT NULL,    -- last day the partial date can mean
    review_status TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '[]',  -- JSON: name, type and size of each original
    origin TEXT,  -- where the text came from; NULL when the record has none or it is invalid
    tracks TEXT  -- tracked record id when event_type is tracking (ADR 020)
);
CREATE VIRTUAL TABLE records_fts USING fts5(
    title,
    body,
    content='records',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
"""


def _attachments_json(records_dir: Path, record: Record) -> str:
    """Name, detected type and size of each original. The bytes are never indexed."""
    items = []
    for name in record.attachments:
        path = attachment_path(records_dir, record.domain, name)
        if path is None or not path.is_file():
            continue
        try:
            size = path.stat().st_size
            media_type = detect_file_type(path) or UNKNOWN_TYPE
        except OSError:
            continue
        items.append({"name": name, "type": media_type, "size": size})
    return json.dumps(items)


def build_index(records_dir: Path, db_path: Path) -> int:
    """Rebuild the index from `records_dir`. Returns the number of records indexed."""
    records = load_records(records_dir)  # validation happens before anything is written

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_name(db_path.name + ".building")
    tmp_path.unlink(missing_ok=True)

    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO records"
            " (id, domain, event_type, date, date_start, date_end,"
            "  review_status, title, body, source, sha256, attachments, origin, tracks)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    r.id, r.domain, r.event_type, r.date, *date_bounds(r.date),
                    r.review_status,
                    r.title, r.body, r.source, r.sha256,
                    _attachments_json(records_dir, r),
                    r.origin,
                    r.tracks,
                )
                for r in records
            ],
        )
        conn.execute("INSERT INTO records_fts(records_fts) VALUES ('rebuild')")
        conn.commit()
    except Exception:
        conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    conn.close()

    os.replace(tmp_path, db_path)
    return len(records)
