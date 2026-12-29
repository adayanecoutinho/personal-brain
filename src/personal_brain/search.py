"""Read-only queries over the index. Every result carries its source.

`allowed_domains` is the scope of the caller: records outside it are invisible,
including whether they exist (docs/adr/011-domains-and-scopes.md).
Queries are never logged (docs/adr/007-no-content-in-logs.md).
Prefix matching, period and status filters: docs/adr/014-prefix-matching-and-filters.md.
Hybrid search behind `--semantic on`: docs/adr/024-hybrid-search-and-answer-evaluation.md.
With `semantic=None` (the default, `--semantic off`) the keyword path below is the whole
search, and results carry no `match` field.
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from .records import (
    DATE_PATTERN,
    DOMAIN_EVENT_TYPES,
    REVIEW_STATUSES,
    is_calendar_date,
)
from .tracking import counts_of, older_than, parse_checklist, valid_item_date

if TYPE_CHECKING:
    from .semantic import SemanticConfig

logger = logging.getLogger(__name__)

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
    if not DATE_PATTERN.fullmatch(date):
        raise FilterError("dates must be YYYY, YYYY-MM or YYYY-MM-DD")
    if not is_calendar_date(date):
        raise FilterError("dates must exist in the calendar")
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


@contextmanager
def reading(db: Path | sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A read-only connection to the index file, or `db` itself when it is already one.

    One connection keeps seeing the same index while a rebuild swaps the file, so an answer
    and its notice never describe different ones (ADR 027).
    """
    if isinstance(db, sqlite3.Connection):
        yield db
        return
    with closing(_connect(db)) as conn:  # sqlite3's own context manager doesn't close
        yield conn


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
    db_path: Path | sqlite3.Connection,
    query: str,
    limit: int = 5,
    domains: Iterable[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    review_status: str | None = None,
    event_type: str | None = None,
    semantic: SemanticConfig | None = None,
) -> list[dict]:
    """Search records within a scope.

    Tracking checklists (ADR 020) are left out unless `event_type="tracking"` is asked for,
    so a checklist never ranks above the record it tracks.

    With words: exact matches first (bm25), then prefix matches to fill the limit.
    Without words but with a filter: every matching record, newest first.
    `domains=None` means no domain restriction.
    With `semantic`, a vector pass runs next to the words (never for a filter-only search)
    and each result gains `match`: keyword, semantic or both.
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

    with reading(db_path) as conn:
        if not tokens:
            if not filter_where:
                return []  # no words and no filter: nothing to look for
            rows = conn.execute(
                f"SELECT {_COLUMNS}, '' AS snippet FROM records r WHERE 1{where}"
                " ORDER BY r.date_start DESC, r.id LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [_result(row) for row in rows]

        if semantic is not None:
            return _hybrid(conn, semantic, query, tokens, where, params, limit)
        return _keyword(conn, tokens, where, params, limit)


def _keyword(
    conn: sqlite3.Connection, tokens: list[str], where: str, params: list[str], limit: int
) -> list[dict]:
    """Exact matches first (bm25), then prefix matches to fill the limit (ADR 014)."""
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


def _hybrid(
    conn: sqlite3.Connection,
    semantic: SemanticConfig,
    query: str,
    tokens: list[str],
    where: str,
    params: list[str],
    limit: int,
) -> list[dict]:
    """Keyword list plus a vector pass over the same scope, fused (ADR 024, sections 1 and 4).

    The candidate vectors are read with the caller's `WHERE` (domains, filters, tracking
    exclusion) before any ranking: a record outside it is never scored.
    """
    from .semantic import RRF_K, body_snippet, rank_by_similarity

    # Fill keeps the keyword query exactly as in the off mode; RRF ranks a longer list.
    keyword = _keyword(conn, tokens, where, params, MAX_LIMIT if semantic.fusion == "rrf" else limit)
    try:
        rows = conn.execute(
            f"SELECT r.id, v.vector FROM records r JOIN records_vec v ON v.rowid = r.rowid"
            f" WHERE 1{where}",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        rows = None  # an index built with --semantic off: keyword only
    vector: list[str] = []
    if rows:
        try:
            ranked = rank_by_similarity(semantic.embedder.embed_query(query), rows, semantic.floor)
        except Exception as error:  # noqa: BLE001 - the class name only, never the query
            logger.warning("semantic_query_failed: %s", type(error).__name__)
            ranked = []
        vector = [record_id for record_id, _ in ranked][:MAX_LIMIT]

    in_vector = set(vector)
    by_id = {r["id"]: r for r in keyword}
    if semantic.fusion == "fill":
        order = [r["id"] for r in keyword]
        order += [i for i in vector if i not in by_id][: max(0, limit - len(order))]
    else:
        score: dict[str, float] = {}
        for ranked_ids in ([r["id"] for r in keyword], vector):
            for rank, record_id in enumerate(ranked_ids, start=1):
                score[record_id] = score.get(record_id, 0.0) + 1 / (RRF_K + rank)
        keyword_rank = {r["id"]: rank for rank, r in enumerate(keyword)}
        # Ties go to the record in the keyword list, then to the keyword order.
        order = sorted(
            score,
            key=lambda i: (-score[i], i not in keyword_rank, keyword_rank.get(i, 0), i),
        )[:limit]

    extra = [i for i in order if i not in by_id]
    if extra:
        found = conn.execute(
            f"SELECT {_COLUMNS}, r.body FROM records r"
            f" WHERE r.id IN ({', '.join('?' for _ in extra)})",
            extra,
        ).fetchall()
        for row in found:
            result = _result(row)
            result["snippet"] = body_snippet(result.pop("body"))
            by_id[row["id"]] = result

    results = []
    for record_id in order:
        result = dict(by_id[record_id])
        if record_id in in_vector:
            result["match"] = "both" if any(k["id"] == record_id for k in keyword) else "semantic"
        else:
            result["match"] = "keyword"
        results.append(result)
    return results


def read_entry(
    db_path: Path | sqlite3.Connection, record_id: str, domains: Iterable[str] | None = None
) -> dict | None:
    """One full record by id, or None if it doesn't exist or is outside `domains`.

    `attachments` lists the name, type and size of each original (ADR 018). `source` is the
    file path of the record; `origin` is where the text came from, and is left out when the
    record has none or it is not valid.
    """
    where, params = _domain_filter(domains)
    with reading(db_path) as conn:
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
    db_path: Path | sqlite3.Connection,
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
    with reading(db_path) as conn:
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
