"""Write and attachment events, in the auth event format (ADR 007, 017, 018).

One line per event: '<UTC ISO-8601> <event> <result>', optionally followed by a
reference to the record. Titles, bodies, `source`, dates, file names, sizes and
types never reach these lines.

The record id itself is `<date>-<slug of title>-<random>` (ADR 017), so logging it
would log the date and part of the title. The line carries `ref=<12 hex>` instead:
the first 12 hex digits of the SHA-256 of the id. Anyone holding the repository can
find the record (`sha256(id)`); the log alone reveals nothing about it.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from typing import TextIO

from .auth.logging import AuthEventFormatter
from .records import ID_PATTERN

logger = logging.getLogger("personal_brain.events")

ENTRY_ADDED = "entry.added"
ENTRY_CONFIRMED = "entry.confirmed"
ENTRY_REJECTED = "entry.rejected"
ATTACHMENT_UPLOADED = "attachment.uploaded"
ATTACHMENT_REJECTED = "attachment.rejected"
ATTACHMENT_DOWNLOADED = "attachment.downloaded"

_MARK = "_personal_brain_events"
_SAFE_CODE = frozenset("abcdefghijklmnopqrstuvwxyz_")


def configure_event_logging(*, stream: TextIO | None = None) -> None:
    """Emit events at INFO to stderr. Call once, when --writable is on."""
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


def record_ref(record_id: str) -> str:
    return hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:12]


def event(name: str, result: str = "ok", record_id: str | None = None) -> None:
    """Log one event. `result` is "ok" or an error code; a ref only for a well-formed id."""
    if not result or not set(result) <= _SAFE_CODE:
        result = "error"
    if record_id is not None and ID_PATTERN.match(record_id):
        logger.info("%s %s ref=%s", name, result, record_ref(record_id))
    else:
        logger.info("%s %s", name, result)
