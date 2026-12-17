"""Keep the index in step with the data repository (docs/adr/017-writes-from-chat.md, section 5).

Each service remembers the repository HEAD it indexed. At most once every
`interval` seconds it compares that HEAD with the current one and rebuilds the
index when it changed. A rebuild that fails keeps the previous index (ADR 012).
With `--semantic on` every rebuild also rebuilds the vector table, embedding only the
records the cache doesn't have (docs/adr/024-hybrid-search-and-answer-evaluation.md).
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .gitrepo import GitRepo
from .index import build_index
from .records import RecordError

if TYPE_CHECKING:
    from .semantic import EmbedStats, SemanticConfig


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
        semantic: SemanticConfig | None = None,
    ) -> None:
        self.records_dir = Path(records_dir)
        self.db_path = Path(db_path)
        self.repo = repo or GitRepo(self.records_dir)
        self.interval = interval
        self.clock = clock
        self.semantic = semantic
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
            build_index(  # atomic swap (ADR 003)
                self.records_dir, self.db_path, self.semantic, on_embed=report_embedding
            )
        except (RecordError, OSError, sqlite3.Error, UnicodeDecodeError):
            return False
        except Exception as error:  # the model runtime; keep the previous index
            if self.semantic is None:
                raise
            print(f"semantic_rebuild_failed: {type(error).__name__}", file=sys.stderr)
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


def report_embedding(stats: EmbedStats, seconds: float) -> None:
    """Counts and timing only (ADR 007, ADR 024 section 7)."""
    print(
        f"semantic: {stats.records} records, {stats.embedded} embedded, "
        f"{stats.pruned} cache entries pruned, {seconds:.2f} s",
        file=sys.stderr,
    )
