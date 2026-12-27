"""One-time upload links and short-lived download links for originals (docs/adr/018-attachments.md).

Link tokens have 32 random bytes and are stored only as an HMAC digest with
TOKEN_PEPPER, like the OAuth tokens. Staged files live outside the data
repository, in their own volume, until `add_entry` claims them.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import events
from .auth.security import digest, new_id, new_token

LINK_TTL_SECONDS = 10 * 60
# add_entry claims a received file within 30 minutes (a stale upload is not reused). The
# hourly purge deletes what is still unclaimed after the same 30 minutes.
CLAIM_TTL_SECONDS = 30 * 60
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_PENDING_LINKS = 5
# A link is "free", "receiving" (a POST is streaming a file) or "used" (the file arrived whole).
# A receiving link that is older than this was abandoned and is free again.
RECEIVING_STALE_SECONDS = 2 * 60
MAX_ATTEMPTS = 3
MAX_STAGING_BYTES = 200 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_links (
    token_digest TEXT PRIMARY KEY,
    upload_id TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL,
    subject TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    received_at INTEGER,
    media_type TEXT,
    claimed INTEGER NOT NULL DEFAULT 0,
    receiving_since INTEGER,
    attempt_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS download_links (
    token_digest TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    name TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""

# Error codes (ADR 018 / ADR 012 style)
UPLOAD_NOT_RECEIVED = "upload_not_received"
UPLOAD_IN_PROGRESS = "upload_in_progress"
UPLOAD_USED = "upload_used"  # the link already received a file (page text only)
UPLOAD_EXPIRED = "upload_expired"
UPLOAD_WRONG_DOMAIN = "upload_wrong_domain"
UNSUPPORTED_TYPE = "unsupported_type"
TOO_LARGE = "too_large"
LINK_EXPIRED = "link_expired"
STAGING_FULL = "staging_full"
TOO_MANY_PENDING_UPLOADS = "too_many_pending_uploads"


@dataclass(frozen=True)
class Attempt:
    """One try at a link. `attempt_id` is random and lives in the database while it holds the link."""

    upload_id: str
    attempt_id: str


@dataclass(frozen=True)
class StagedUpload:
    upload_id: str
    path: Path
    media_type: str


class UploadStore:
    def __init__(
        self,
        directory: Path,
        pepper: str,
        *,
        clock: Callable[[], float] = time.time,
        create: bool = True,
    ) -> None:
        """`create=False` (`auth revoke-all --uploads`) refuses a folder without uploads.db."""
        if not create and not (Path(directory) / "uploads.db").is_file():
            raise FileNotFoundError(f"no uploads.db in {directory}")
        self.directory = Path(directory)
        self.pepper = pepper
        self.clock = clock
        self.staging = self.directory / "staging"
        self.staging.mkdir(parents=True, exist_ok=True)
        os.chmod(self.staging, 0o700)
        self.db_path = self.directory / "uploads.db"
        self._lock = threading.Lock()
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(upload_links)")}
            if "receiving_since" not in columns:  # a database from before the retry rules
                conn.execute("ALTER TABLE upload_links ADD COLUMN receiving_since INTEGER")
            if "attempt_id" not in columns:
                conn.execute("ALTER TABLE upload_links ADD COLUMN attempt_id TEXT")
            if "attempts" not in columns:
                conn.execute("ALTER TABLE upload_links ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        os.chmod(self.db_path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _now(self) -> int:
        return int(self.clock())

    def _staged_path(self, upload_id: str) -> Path:
        return self.staging / upload_id

    # --- upload links -----------------------------------------------------

    def _pending(self, conn: sqlite3.Connection, subject: str, now: int) -> int:
        row = conn.execute(
            "SELECT COUNT(*) FROM upload_links WHERE subject = ? AND claimed = 0 AND ("
            " (used = 0 AND expires_at >= ?)"
            " OR (received_at IS NOT NULL AND received_at >= ?))",
            (subject, now, now - CLAIM_TTL_SECONDS),
        ).fetchone()
        return int(row[0])

    def pending_count(self, subject: str) -> int:
        """Links of `subject` still open: not used yet, or received and not claimed."""
        with closing(self._connect()) as conn:
            return self._pending(conn, subject, self._now())

    def staging_bytes(self) -> int:
        total = 0
        for item in self.staging.iterdir():
            try:
                total += item.stat().st_size
            except OSError:
                pass
        return total

    def create_upload(self, domain: str, subject: str) -> tuple[str, str] | str:
        """Return (token for the URL, upload_id for add_entry), or an error code.

        The count and the insert share one write transaction, so two requests cannot
        both pass the limit.
        """
        token = new_token()
        upload_id = new_id(12)
        now = self._now()
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._pending(conn, subject, now) >= MAX_PENDING_LINKS:
                conn.rollback()
                return TOO_MANY_PENDING_UPLOADS
            conn.execute(
                "INSERT INTO upload_links (token_digest, upload_id, domain, subject, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (digest(self.pepper, token), upload_id, domain, subject, now, now + LINK_TTL_SECONDS),
            )
            conn.commit()
        return token, upload_id

    def upload_link_error(self, token: str) -> str | None:
        """None if the link can still receive a file, else an error code."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT used, expires_at, received_at, attempts FROM upload_links WHERE token_digest = ?",
                (digest(self.pepper, token),),
            ).fetchone()
        if row is not None and row["received_at"] is not None:
            return UPLOAD_USED  # a second visit to a link that worked: say so, do not call it expired
        if row is None or row["used"] or row["expires_at"] < self._now() or row["attempts"] >= MAX_ATTEMPTS:
            return UPLOAD_EXPIRED
        return None

    def begin_upload(self, token: str) -> Attempt | str:
        """Start receiving a file on the link: an Attempt, or an error code.

        The link goes from free to receiving in one UPDATE that also stores a new random
        attempt_id, so of two POSTs at the same time only one wins and the other gets
        `upload_in_progress`. A receiving link older than RECEIVING_STALE_SECONDS was
        abandoned and counts as free: its old attempt may still be running, but it no
        longer holds the link (its attempt_id is gone), so it cannot stage a file or free it.
        Each start is an attempt; after MAX_ATTEMPTS the link is dead. The link is used only
        by `stage`.
        """
        now = self._now()
        key = digest(self.pepper, token)
        attempt_id = new_id(12)
        with self._lock, closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE upload_links SET receiving_since = ?, attempt_id = ?, attempts = attempts + 1"
                " WHERE token_digest = ? AND used = 0 AND expires_at >= ? AND attempts < ?"
                " AND (receiving_since IS NULL OR receiving_since < ?)",
                (now, attempt_id, key, now, MAX_ATTEMPTS, now - RECEIVING_STALE_SECONDS),
            )
            conn.commit()
            row = conn.execute(
                "SELECT upload_id, used, expires_at, attempts FROM upload_links WHERE token_digest = ?",
                (key,),
            ).fetchone()
        if cursor.rowcount == 1:
            return Attempt(row["upload_id"], attempt_id)
        if row is not None and not row["used"] and row["expires_at"] >= now and row["attempts"] < MAX_ATTEMPTS:
            return UPLOAD_IN_PROGRESS
        return UPLOAD_EXPIRED

    def release_link(self, attempt: Attempt) -> bool:
        """The attempt failed or was cancelled: free the link, but only if it still holds it.

        False means another attempt took over, and the link is left alone.
        """
        with self._lock, closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE upload_links SET receiving_since = NULL, attempt_id = NULL"
                " WHERE upload_id = ? AND attempt_id = ? AND used = 0",
                (attempt.upload_id, attempt.attempt_id),
            )
            conn.commit()
        return cursor.rowcount == 1

    def incoming_path(self, attempt: Attempt) -> Path:
        """The partial file of one attempt: two attempts never share a file."""
        return self.staging / f".incoming-{attempt.upload_id}-{attempt.attempt_id}"

    def stage(self, attempt: Attempt, media_type: str) -> bool:
        """Promote the attempt's whole file into staging, if it still holds the link.

        The link row is updated first, with `WHERE attempt_id = ?`, and the file is moved
        before the transaction commits. False means another attempt took over: nothing was
        promoted, and the caller deletes its own partial file. Nothing is committed to the
        data repository either way.
        """
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE upload_links SET received_at = ?, media_type = ?, used = 1,"
                " receiving_since = NULL, attempt_id = NULL"
                " WHERE upload_id = ? AND attempt_id = ? AND used = 0",
                (self._now(), media_type, attempt.upload_id, attempt.attempt_id),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return False
            try:
                os.replace(self.incoming_path(attempt), self._staged_path(attempt.upload_id))
            except OSError:
                conn.rollback()
                raise
            conn.commit()
        return True

    def staged(self, upload_id: str, domain: str, subject: str) -> StagedUpload | str:
        """The staged file for `add_entry`, or an error code."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM upload_links WHERE upload_id = ?", (upload_id,)
            ).fetchone()
        if row is None or row["subject"] != subject or row["claimed"]:
            return UPLOAD_NOT_RECEIVED
        if row["domain"] != domain:
            return UPLOAD_WRONG_DOMAIN
        if row["received_at"] is None:
            return UPLOAD_EXPIRED if row["expires_at"] < self._now() else UPLOAD_NOT_RECEIVED
        path = self._staged_path(upload_id)
        if not path.is_file() or row["received_at"] < self._now() - CLAIM_TTL_SECONDS:
            return UPLOAD_EXPIRED
        return StagedUpload(upload_id=upload_id, path=path, media_type=row["media_type"])

    def set_claimed(self, upload_ids: list[str], claimed: bool = True) -> None:
        """Mark uploads as used by a record. Done before the commit, undone on rollback."""
        with self._lock, closing(self._connect()) as conn:
            for upload_id in upload_ids:
                conn.execute(
                    "UPDATE upload_links SET claimed = ? WHERE upload_id = ?", (int(claimed), upload_id)
                )
            conn.commit()

    def drop_staged(self, upload_ids: list[str]) -> None:
        for upload_id in upload_ids:
            self._staged_path(upload_id).unlink(missing_ok=True)

    def mark_claimed(self, upload_ids: list[str]) -> None:
        self.set_claimed(upload_ids)
        self.drop_staged(upload_ids)

    def revoke_all(self) -> tuple[int, int]:
        """Panic button (`auth revoke-all`): every open upload and download link stops working.

        Staged files that no record claimed are deleted, so they cannot be claimed either.
        Returns how many (upload, download) links were revoked.
        """
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT upload_id FROM upload_links WHERE claimed = 0").fetchall()
            conn.execute("UPDATE upload_links SET used = 1, claimed = 1, expires_at = 0 WHERE claimed = 0")
            downloads = conn.execute("DELETE FROM download_links").rowcount
            conn.commit()
        self.drop_staged([row["upload_id"] for row in rows])
        for leftover in self.staging.glob(".incoming-*"):
            leftover.unlink(missing_ok=True)
        return len(rows), downloads

    def purge(self) -> int:
        """Delete staged files no add_entry claimed within 30 minutes, and stale links."""
        now = self._now()
        cutoff = now - CLAIM_TTL_SECONDS
        removed = 0
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT upload_id FROM upload_links WHERE claimed = 0 AND received_at IS NOT NULL"
                " AND received_at < ?",
                (cutoff,),
            ).fetchall()
            for row in rows:
                path = self._staged_path(row["upload_id"])
                if path.exists():
                    path.unlink()
                    removed += 1
            conn.execute(
                "DELETE FROM upload_links WHERE claimed = 1 AND created_at < ?"
                " OR (received_at IS NULL AND expires_at < ?)"
                " OR (received_at IS NOT NULL AND received_at < ?)",
                (cutoff, cutoff, cutoff),
            )
            conn.execute("DELETE FROM download_links WHERE expires_at < ?", (now,))
            conn.commit()
        for leftover in self.staging.glob(".incoming-*"):
            try:
                if leftover.stat().st_mtime < cutoff:
                    leftover.unlink()
            except OSError:
                pass
        return removed

    # --- download links ---------------------------------------------------

    def create_download(self, record_id: str, domain: str, name: str) -> str:
        token = new_token()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO download_links (token_digest, record_id, domain, name, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (digest(self.pepper, token), record_id, domain, name, self._now() + LINK_TTL_SECONDS),
            )
            conn.commit()
        return token

    def download(self, token: str) -> tuple[str, str] | None:
        """(domain, name) for a fresh download link, else None."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT domain, name, expires_at FROM download_links WHERE token_digest = ?",
                (digest(self.pepper, token),),
            ).fetchone()
        if row is None or row["expires_at"] < self._now():
            return None
        return row["domain"], row["name"]


PURGE_INTERVAL_SECONDS = 60 * 60
PURGE_POLL_SECONDS = 60


class PurgeScheduler:
    """Runs `UploadStore.purge()` once an hour, from a background thread in the process.

    `tick()` holds the logic and takes an injectable clock, so tests can move time.
    """

    def __init__(
        self,
        store: UploadStore,
        *,
        interval: float = PURGE_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.interval = interval
        self.clock = clock
        self._last: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> bool:
        """Purge if an interval has passed since the last purge. Returns True when it ran."""
        now = self.clock()
        if self._last is not None and now - self._last < self.interval:
            return False
        self._last = now
        try:
            self.store.purge()
        except Exception:  # noqa: BLE001 - a failed purge must not stop the loop or log a path
            events.event(events.UPLOADS_PURGE_FAILED, "error")
        return True

    def start(self, poll_seconds: float = PURGE_POLL_SECONDS) -> None:
        def loop() -> None:
            self.tick()
            while not self._stop.wait(poll_seconds):
                self.tick()

        self._thread = threading.Thread(target=loop, name="personal-brain-purge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
