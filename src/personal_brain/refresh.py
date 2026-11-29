"""Keep the index in step with the data repository (docs/adr/017-writes-from-chat.md, section 5).

Each service remembers the repository HEAD it indexed. At most once every
`interval` seconds it compares that HEAD with the current one and rebuilds the
index when it changed. A rebuild that fails keeps the previous index (ADR 012).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .gitrepo import GitRepo
from .index import build_index
from .records import RecordError

REFRESH_INTERVAL_SECONDS = 30.0


class IndexRefresher:
    def __init__(
        self,
        records_dir: Path,
        db_path: Path,
        repo: GitRepo | None = None,
        *,
        interval: float = REFRESH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.records_dir = Path(records_dir)
        self.db_path = Path(db_path)
        self.repo = repo or GitRepo(self.records_dir)
        self.interval = interval
        self.clock = clock
        self.indexed_head: str | None = None
        self._last_check = clock()
        self._lock = threading.Lock()

    def mark_indexed(self, head: str | None = None) -> None:
        """Record that the current index matches `head` (default: the current HEAD)."""
        self.indexed_head = head if head is not None else self.repo.head()
        self._last_check = self.clock()

    def rebuild(self) -> bool:
        """Rebuild now. Used by the writer right after its own commit."""
        with self._lock:
            return self._rebuild(self.repo.head())

    def _rebuild(self, head: str | None) -> bool:
        try:
            build_index(self.records_dir, self.db_path)  # atomic swap (ADR 003)
        except (RecordError, OSError, sqlite3.Error, UnicodeDecodeError):
            return False
        self.indexed_head = head
        self._last_check = self.clock()
        return True

    def maybe_refresh(self) -> bool:
        """Rebuild when HEAD moved and the interval has passed. Returns True on rebuild."""
        now = self.clock()
        if now - self._last_check < self.interval:
            return False
        if not self._lock.acquire(blocking=False):
            return False  # another request is already rebuilding
        try:
            self._last_check = now
            head = self.repo.head()
            if head is None or head == self.indexed_head:
                return False
            return self._rebuild(head)
        finally:
            self._lock.release()
