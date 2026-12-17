"""SQLite FTS5 index built from the records directory.

The index is derived data: it can be deleted and rebuilt at any time without
losing information. A rebuild writes a new file and swaps it in atomically, so a
failed build never replaces a working index. See docs/adr/003-sqlite-fts5-index.md.

With `--semantic on` the same file also gets `records_vec`, one vector per record with the
same rowid, built in the same temporary file and swapped in by the same rename, so the
vectors can never be out of step with the text (docs/adr/024-hybrid-search-and-answer-evaluation.md).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .filetypes import UNKNOWN_TYPE, detect_file_type
from .records import Record, attachment_path, load_records
from .search import date_bounds

if TYPE_CHECKING:
    from .semantic import EmbedStats, SemanticConfig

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

VECTOR_SCHEMA = """
CREATE TABLE records_vec (
    rowid INTEGER PRIMARY KEY,  -- same rowid as records
    vector BLOB NOT NULL        -- float32, L2-normalised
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


def build_index(
    records_dir: Path,
    db_path: Path,
    semantic: SemanticConfig | None = None,
    on_embed: Callable[[EmbedStats, float], None] | None = None,
) -> int:
    """Rebuild the index from `records_dir`. Returns the number of records indexed.

    With `semantic`, records are embedded (only cache misses) before anything is written,
    and `on_embed` receives the counts and the seconds it took. No text is passed to it.
    """
    records = load_records(records_dir)  # validation happens before anything is written

    vectors: list[bytes] | None = None
    if semantic is not None:
        from .semantic import cache_path_for, vectors_for

        started = time.perf_counter()
        vectors, stats = vectors_for(
            semantic.embedder,
            [(r.sha256, r.title, r.body) for r in records],
            cache_path_for(db_path),
        )
        if on_embed is not None:
            on_embed(stats, time.perf_counter() - started)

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
        if vectors is not None:
            conn.executescript(VECTOR_SCHEMA)
            by_id = {r.id: vector for r, vector in zip(records, vectors, strict=True)}
            conn.executemany(
                "INSERT INTO records_vec (rowid, vector) VALUES (?, ?)",
                [(rowid, by_id[record_id]) for rowid, record_id in conn.execute("SELECT rowid, id FROM records")],
            )
        conn.commit()
    except Exception:
        conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    conn.close()

    os.replace(tmp_path, db_path)
    return len(records)
