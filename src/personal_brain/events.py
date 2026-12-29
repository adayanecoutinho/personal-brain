"""Write and attachment events, in the auth event format (ADR 007, 017, 018).

One line per event: '<UTC ISO-8601> <event> <result>', optionally followed by a
reference to the record. Titles, bodies, `source`, dates, file names, sizes and
types never reach these lines.

The record id itself is `<date>-<slug of title>-<random>` (ADR 017), so logging it
would log the date and part of the title. A plain hash would not help either: dates
and titles have few variations, so it could be guessed. The line carries
`ref=<16 hex>` instead: an HMAC-SHA256 of `log-ref:<id>` keyed with TOKEN_PEPPER,
truncated to 16 hex digits. Without the pepper, the log reveals nothing about the record.
Without a key (a local writer with no TOKEN_PEPPER), no reference is logged.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import sys
from typing import TextIO

from .auth.logging import AuthEventFormatter
from .records import ID_PATTERN

logger = logging.getLogger("personal_brain.events")

ENTRY_ADDED = "entry.added"
ENTRY_CONFIRMED = "entry.confirmed"
ENTRY_REJECTED = "entry.rejected"
ATTACHMENT_ATTACHED = "attachment.attached"
ATTACHMENT_UPLOADED = "attachment.uploaded"
ATTACHMENT_REJECTED = "attachment.rejected"
ATTACHMENT_DOWNLOADED = "attachment.downloaded"
UPLOADS_PURGE_FAILED = "uploads.purge_failed"
TRACKING_CREATED = "tracking.created"
TRACKING_UPDATED = "tracking.updated"

_MARK = "_personal_brain_events"
REF_HEX_CHARS = 16
REF_PREFIX = b"log-ref:"  # domain separation: the pepper is also the key of other digests
_ref_key: bytes | None = None
_SAFE_CODE = frozenset("abcdefghijklmnopqrstuvwxyz_")

# Why an upload came back as `upload_not_received`. A closed list: no content, size or name.
REJECT_REASONS = frozenset(
    {"no_boundary", "no_file_part", "empty_file", "truncated_body", "client_disconnected"}
)


def set_ref_key(pepper: str | None) -> None:
    """Key for the record references in log lines (TOKEN_PEPPER)."""
    global _ref_key
    _ref_key = pepper.encode("utf-8") if pepper else None


def configure_event_logging(*, stream: TextIO | None = None, ref_key: str | None = None) -> None:
    """Emit events at INFO to stderr. Call once, when --writable is on."""
    if ref_key is not None:
        set_ref_key(ref_key)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if stream is None:
        for handler in logger.handlers:
            if getattr(handler, _MARK, False):
                return
    handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    handler.setLevel(logging.INFO)
    handler.setFormatter(AuthEventFormatter())
    setattr(handler, _MARK, True)
    logger.addHandler(handler)


def record_ref(record_id: str) -> str | None:
    if _ref_key is None:
        return None
    mac = hmac.new(_ref_key, REF_PREFIX + record_id.encode("utf-8"), hashlib.sha256)
    return mac.hexdigest()[:REF_HEX_CHARS]


def event(
    name: str, result: str = "ok", record_id: str | None = None, reason: str | None = None
) -> None:
    """Log one event. `result` is "ok" or an error code; a ref only for a well-formed id.

    `reason` must be one of REJECT_REASONS, else it is dropped: nothing else can reach the line.
    """
    if not result or not set(result) <= _SAFE_CODE:
        result = "error"
    if reason in REJECT_REASONS:
        logger.info("%s %s reason=%s", name, result, reason)
        return
    ref = record_ref(record_id) if record_id is not None and ID_PATTERN.fullmatch(record_id) else None
    if ref is not None:
        logger.info("%s %s ref=%s", name, result, ref)
    else:
        logger.info("%s %s", name, result)
