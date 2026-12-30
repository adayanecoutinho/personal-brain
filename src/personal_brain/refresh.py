"""Keep the index in step with the data repository (docs/adr/017-writes-from-chat.md, section 5).

Each service remembers the repository HEAD it indexed. At most once every
`interval` seconds it compares that HEAD with the current one and rebuilds the
index when it changed. Invalid records are left out, and a rebuild that fails keeps the
previous index, marks it as out of date and is tried again after the same interval, even
without a new commit (docs/adr/027-serve-without-invalid-records.md).
With `--semantic on` every rebuild also rebuilds the vector table, embedding only the
records the cache doesn't have (docs/adr/024-hybrid-search-and-answer-evaluation.md).
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .gitrepo import GitRepo
from .index import MassInvalidError, UnreadableFolderError, build_index
from .notice import read_skipped
from .search import reading

if TYPE_CHECKING:
    from .semantic import EmbedStats, SemanticConfig


REFRESH_INTERVAL_SECONDS = 30.0

# Why the last rebuild failed. Only in memory: a restart rebuilds, and finds out again.
Failure = Literal["mass_invalid", "other"]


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
        self.failure: Failure | None = None  # of the last rebuild; None when it worked
        self.indexed_count = 0
        self._logged: dict[str, str] = {}  # last line of each kind, to log only the changes
        self._last_check = clock()
        self._lock = threading.Lock()

    @property
    def out_of_date(self) -> bool:
        """The last rebuild failed: the index may be older than HEAD."""
        return self.failure is not None

    def mark_indexed(self, head: str | None = None) -> None:
        """Record that the current index matches `head` (default: the current HEAD)."""
        self.indexed_head = head if head is not None else self.repo.head()
        self.failure = None
        self._last_check = self.clock()

    def rebuild(self) -> bool:
        """Rebuild now. Used by the writer right after its own commit."""
        with self._lock:
            return self._rebuild(self.repo.head())

    def _rebuild(self, head: str | None) -> bool:
        self._last_check = self.clock()  # a failure also waits for the interval
        try:
            self.indexed_count = build_index(  # atomic swap (ADR 003)
                self.records_dir,
                self.db_path,
                self.semantic,
                on_embed=report_embedding,
                tolerant=True,
            )
        except Exception as error:  # noqa: BLE001 - whatever it is, the previous index serves
            self.failure = "mass_invalid" if isinstance(error, MassInvalidError) else "other"
            self._log("failure", _failure_line(error))
            return False
        self.failure = None
        self._logged.pop("failure", None)
        self.indexed_head = head
        self._last_check = self.clock()
        self._log_skipped()
        return True

    def _log(self, kind: str, line: str) -> None:
        if self._logged.get(kind) != line:
            self._logged[kind] = line
            print(line, file=sys.stderr)

    def _log_skipped(self) -> None:
        """Codes and counts, without the domain (ADR 007), and only when they change."""
        counts: Counter[str] = Counter()
        try:
            with reading(self.db_path) as conn:
                for _domain, code, count in read_skipped(conn) or []:
                    counts[code] += count
        except sqlite3.Error:
            return  # only a log line: the index is in place
        if counts or "skipped" in self._logged:
            codes = ", ".join(f"{code}: {count}" for code, count in sorted(counts.items()))
            self._log("skipped", f"INDEX_NOTES_SKIPPED: {counts.total()}" + (f" ({codes})" if codes else ""))

    def maybe_refresh(self) -> bool:
        """Rebuild when the interval has passed and HEAD moved or the last rebuild failed.

        Returns True on rebuild.
        """
        now = self.clock()
        if now - self._last_check < self.interval:
            return False
        if not self._lock.acquire(blocking=False):
            return False  # another request is already rebuilding
        try:
            self._last_check = now
            head = self.repo.head()
            if not self.out_of_date and (head is None or head == self.indexed_head):
                return False
            return self._rebuild(head)
        finally:
            self._lock.release()


def _failure_line(error: Exception) -> str:
    """Counts or the class name only: a message can name a file (ADR 007)."""
    if isinstance(error, MassInvalidError):
        return f"INDEX_MASS_INVALID: {error}"
    if isinstance(error, UnreadableFolderError):
        return "INDEX_REBUILD_FAILED: unreadable_folder"
    return f"INDEX_REBUILD_FAILED: {type(error).__name__}"


def report_embedding(stats: EmbedStats, seconds: float) -> None:
    """Counts and timing only (ADR 007, ADR 024 section 7)."""
    print(
        f"semantic: {stats.records} records, {stats.embedded} embedded, "
        f"{stats.pruned} cache entries pruned, {seconds:.2f} s",
        file=sys.stderr,
    )
