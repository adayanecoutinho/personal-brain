"""Read-only queries over the index. Every result carries its source.

`allowed_domains` is the scope of the caller: records outside it are invisible,
including whether they exist (docs/adr/011-domains-and-scopes.md).
Queries are never logged (docs/adr/007-no-content-in-logs.md).
Prefix matching, period and status filters: docs/adr/014-prefix-matching-and-filters.md.
"""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

from .records import DATE_PATTERN, DOMAIN_EVENT_TYPES, REVIEW_STATUSES
from .tracking import counts_of, older_than, parse_checklist, valid_item_date

MAX_LIMIT = 20
_TOKEN = re.compile(r"\w+", re.UNICODE)

# Prefix matching: a word of PREFIX_MIN_WORD or more letters also matches words that
# share its first max(PREFIX_MIN_STEM, len - PREFIX_TRIM) letters. This lets
# "ginecologista" find "ginecologia" without a language-specific stemmer.
PREFIX_MIN_WORD = 6
PREFIX_MIN_STEM = 5
PREFIX_TRIM = 4


class FilterError(ValueError):
    """Invalid filter value. The message is safe to return to a client."""


def date_bounds(date: str) -> tuple[str, str]:
    """First and last day a partial date can mean: '2026-05' -> ('2026-05-01', '2026-05-31')."""
    if not DATE_PATTERN.match(date):
        raise FilterError("dates must be YYYY, YYYY-MM or YYYY-MM-DD")
    parts = date.split("-")
    if len(parts) == 3:
        return date, date
    year = int(parts[0])
    if len(parts) == 2:
        month = int(parts[1])
        last = calendar.monthrange(year, month)[1]
        return f"{date}-01", f"{date}-{last:02d}"
    return f"{date}-01-01", f"{date}-12-31"


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _exact_query(tokens: list[str]) -> str:
    """Every word quoted and required. Quoting keeps user input out of FTS5 syntax."""
    return " ".join(f'"{token}"' for token in tokens)


def _prefix_query(tokens: list[str]) -> str | None:
    """Same words, long ones shortened to a stem with a prefix wildcard."""
    parts = []
    changed = False
    for token in tokens:
        if len(token) >= PREFIX_MIN_WORD:
            stem = token[: max(PREFIX_MIN_STEM, len(token) - PREFIX_TRIM)]
            parts.append(f'"{stem}"*')
            changed = True
        else:
            parts.append(f'"{token}"')
    return " ".join(parts) if changed else None


def _connect(db_path: Path) -> sqlite3.Connection:
    # Read-only connection: the query layer cannot modify the index.
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _domain_filter(domains: Iterable[str] | None) -> tuple[str, list[str]]:
    if domains is None:
        return "", []
    domains = sorted(set(domains))
    if not domains:
        return " AND 0", []  # an empty scope sees nothing
    return f" AND r.domain IN ({', '.join('?' for _ in domains)})", domains


def _extra_filters(
    date_from: str | None, date_to: str | None, review_status: str | None
) -> tuple[str, list[str]]:
    where, params = "", []
    # A record matches a period when its own (possibly partial) date overlaps it.
    if date_from:
        where += " AND r.date_end >= ?"
        params.append(date_bounds(date_from)[0])
    if date_to:
        where += " AND r.date_start <= ?"
        params.append(date_bounds(date_to)[1])
    if review_status:
        if review_status not in REVIEW_STATUSES:
            raise FilterError("review_status must be 'pending' or 'confirmed'")
        where += " AND r.review_status = ?"
        params.append(review_status)
    return where, params


def _event_type_filter(event_type: str | None) -> tuple[str, list[str]]:
    if not event_type:
        return " AND r.event_type != 'tracking'", []
    known = set().union(*DOMAIN_EVENT_TYPES.values())
    if event_type not in known:
        raise FilterError("event_type must be one of the known record types")
    return " AND r.event_type = ?", [event_type]


def effective_domains(
    allowed: Iterable[str] | None, requested: str | None
) -> list[str] | None:
    """Intersect the caller's scope with an optional requested domain."""
    if requested is None:
        return None if allowed is None else sorted(set(allowed))
    if allowed is not None and requested not in set(allowed):
        return []
    return [requested]


_COLUMNS = (
    "r.id, r.domain, r.event_type, r.date, r.review_status, r.title, r.source, r.sha256,"
    " r.attachments != '[]' AS has_original"
)


def _result(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["has_original"] = bool(result["has_original"])
    return result


def search(
    db_path: Path,
    query: str,
    limit: int = 5,
    domains: Iterable[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    review_status: str | None = None,
    event_type: str | None = None,
) -> list[dict]:
    """Search records within a scope.

    Tracking checklists (ADR 020) are left out unless `event_type="tracking"` is asked for,
    so a checklist never ranks above the record it tracks.

    With words: exact matches first (bm25), then prefix matches to fill the limit.
    Without words but with a filter: every matching record, newest first.
    `domains=None` means no domain restriction.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    scope_where, scope_params = _domain_filter(domains)
    filter_where, filter_params = _extra_filters(date_from, date_to, review_status)
    type_where, type_params = _event_type_filter(event_type)
    if event_type:
        filter_where += type_where
        filter_params = [*filter_params, *type_params]
    where = scope_where + filter_where + ("" if event_type else type_where)
    params = [*scope_params, *filter_params]
    tokens = _tokens(query)

    with closing(_connect(db_path)) as conn:  # sqlite3's own context manager doesn't close
        if not tokens:
            if not filter_where:
                return []  # no words and no filter: nothing to look for
            rows = conn.execute(
                f"SELECT {_COLUMNS}, '' AS snippet FROM records r WHERE 1{where}"
                " ORDER BY r.date_start DESC, r.id LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [_result(row) for row in rows]

        results: list[dict] = []
        seen: set[str] = set()
        for match in (_exact_query(tokens), _prefix_query(tokens)):
            if match is None or len(results) >= limit:
                continue
            rows = conn.execute(
                f"""
                SELECT {_COLUMNS},
                       snippet(records_fts, 1, '[', ']', '…', 16) AS snippet
                FROM records_fts
                JOIN records r ON r.rowid = records_fts.rowid
                WHERE records_fts MATCH ?{where}
                ORDER BY bm25(records_fts)
                LIMIT ?
                """,
                (match, *params, limit),
            ).fetchall()
            for row in rows:
                if row["id"] not in seen and len(results) < limit:
                    seen.add(row["id"])
                    results.append(_result(row))
    return results


def read_entry(
    db_path: Path, record_id: str, domains: Iterable[str] | None = None
) -> dict | None:
    """One full record by id, or None if it doesn't exist or is outside `domains`.

    `attachments` lists the name, type and size of each original (ADR 018). `source` is the
    file path of the record; `origin` is where the text came from, and is left out when the
    record has none or it is not valid.
    """
    where, params = _domain_filter(domains)
    with closing(_connect(db_path)) as conn:  # sqlite3's own context manager doesn't close
        row = conn.execute(
            "SELECT r.id, r.domain, r.event_type, r.date, r.review_status, r.title, r.body,"
            f" r.source, r.sha256, r.attachments, r.origin, r.tracks FROM records r WHERE r.id = ?{where}",
            (record_id, *params),
        ).fetchone()
        if not row:
            return None
        entry = dict(row)
        entry["attachments"] = json.loads(entry["attachments"])
        if entry["origin"] is None:
            del entry["origin"]  # a record without an origin does not gain the field
        if entry["tracks"] is None:
            del entry["tracks"]
        summary = _tracking_summary(conn, entry["id"])
        if summary is not None:
            entry["tracking"] = summary
        return entry


def _tracking_summary(conn: sqlite3.Connection, record_id: str) -> dict[str, int] | None:
    """Item counts of the checklist that tracks `record_id`, or None when there is none."""
    row = conn.execute(
        "SELECT body FROM records WHERE event_type = 'tracking' AND tracks = ?",
        (record_id,),
    ).fetchone()
    if row is None:
        return None
    items, _errors = parse_checklist(row["body"])
    return counts_of(items)


def open_items(
    db_path: Path,
    domains: Iterable[str] | None = None,
    before: str | None = None,
) -> list[dict] | dict:
    """Open checklist items, oldest tracked record first (ADR 020).

    `before` keeps records whose period ends before the start of that date.
    """
    if before is not None:
        if not isinstance(before, str) or not valid_item_date(before.strip()):
            return {"error": "invalid_date"}
        before = before.strip()
    domain_where, domain_params = _domain_filter(domains)
    domain_where = domain_where.replace("r.", "t.")
    with closing(_connect(db_path)) as conn:  # sqlite3's own context manager doesn't close
        rows = conn.execute(
            """
            SELECT t.tracks, t.body, t.date AS tracking_date, t.title AS tracking_title,
                   r.title AS tracked_title, r.date AS tracked_date
            FROM records t
            LEFT JOIN records r ON r.id = t.tracks
            WHERE t.event_type = 'tracking'"""
            + domain_where
            + " ORDER BY COALESCE(r.date, t.date), t.tracks, t.id",
            domain_params,
        ).fetchall()
    found: list[dict] = []
    for row in rows:
        date = row["tracked_date"] or row["tracking_date"]
        if before is not None and not older_than(date, before):
            continue
        items, _errors = parse_checklist(row["body"])
        title = row["tracked_title"] or row["tracking_title"]
        for item in items:
            if item.status != "open":
                continue
            found.append(
                {
                    "id": row["tracks"],
                    "title": title,
                    "date": date,
                    "position": item.position,
                    "text": item.text,
                    "kind": item.kind,
                }
            )
    found.sort(key=lambda item: (item["date"], item["id"], item["position"]))
    return found
