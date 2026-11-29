"""One-time upload and download links for originals (docs/adr/018-attachments.md).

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

from .auth.security import digest, new_id, new_token

LINK_TTL_SECONDS = 10 * 60
STAGED_TTL_SECONDS = 24 * 60 * 60
MAX_FILE_BYTES = 15 * 1024 * 1024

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
    claimed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS download_links (
    token_digest TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    name TEXT NOT NULL,
    subject TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""

# Error codes (ADR 018 / ADR 012 style)
UPLOAD_NOT_RECEIVED = "upload_not_received"
UPLOAD_EXPIRED = "upload_expired"
UPLOAD_WRONG_DOMAIN = "upload_wrong_domain"
UNSUPPORTED_TYPE = "unsupported_type"
TOO_LARGE = "too_large"
LINK_EXPIRED = "link_expired"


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
    ) -> None:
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

    def create_upload(self, domain: str, subject: str) -> tuple[str, str]:
        """Return (token for the URL, upload_id for add_entry)."""
        token = new_token()
        upload_id = new_id(12)
        now = self._now()
        with self._lock, closing(self._connect()) as conn:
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
                "SELECT used, expires_at FROM upload_links WHERE token_digest = ?",
                (digest(self.pepper, token),),
            ).fetchone()
        if row is None or row["used"] or row["expires_at"] < self._now():
            return UPLOAD_EXPIRED
        return None

    def claim_link(self, token: str) -> str | None:
        """Use the link once. Returns the upload_id, or None if used, expired or unknown."""
        now = self._now()
        key = digest(self.pepper, token)
        with self._lock, closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE upload_links SET used = 1 WHERE token_digest = ? AND used = 0 AND expires_at >= ?",
                (key, now),
            )
            conn.commit()
            if cursor.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT upload_id FROM upload_links WHERE token_digest = ?", (key,)
            ).fetchone()
        return row["upload_id"]

    def incoming_path(self, upload_id: str) -> Path:
        return self.staging / f".incoming-{upload_id}"

    def stage(self, upload_id: str, media_type: str) -> None:
        """Move a fully received file into staging. Nothing is committed."""
        os.replace(self.incoming_path(upload_id), self._staged_path(upload_id))
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "UPDATE upload_links SET received_at = ?, media_type = ? WHERE upload_id = ?",
                (self._now(), media_type, upload_id),
            )
            conn.commit()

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
        if not path.is_file() or row["received_at"] < self._now() - STAGED_TTL_SECONDS:
            return UPLOAD_EXPIRED
        return StagedUpload(upload_id=upload_id, path=path, media_type=row["media_type"])

    def mark_claimed(self, upload_ids: list[str]) -> None:
        with self._lock, closing(self._connect()) as conn:
            for upload_id in upload_ids:
                conn.execute("UPDATE upload_links SET claimed = 1 WHERE upload_id = ?", (upload_id,))
            conn.commit()
        for upload_id in upload_ids:
            self._staged_path(upload_id).unlink(missing_ok=True)

    def purge(self) -> int:
        """Delete staged files no add_entry claimed within 24 hours, and stale links."""
        cutoff = self._now() - STAGED_TTL_SECONDS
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
                "DELETE FROM upload_links WHERE created_at < ? AND (claimed = 1 OR received_at IS NULL"
                " OR received_at < ?)",
                (cutoff, cutoff),
            )
            conn.execute("DELETE FROM download_links WHERE expires_at < ?", (self._now(),))
            conn.commit()
        for leftover in self.staging.glob(".incoming-*"):
            try:
                if leftover.stat().st_mtime < cutoff:
                    leftover.unlink()
            except OSError:
                pass
        return removed

    # --- download links ---------------------------------------------------

    def create_download(self, record_id: str, domain: str, name: str, subject: str) -> str:
        token = new_token()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO download_links (token_digest, record_id, domain, name, subject, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (digest(self.pepper, token), record_id, domain, name, subject, self._now() + LINK_TTL_SECONDS),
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
