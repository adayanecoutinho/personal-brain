"""Detect the type of an original from its first bytes (docs/adr/018-attachments.md).

The name and the type sent by the phone are never trusted.
"""

from __future__ import annotations

from pathlib import Path

HEAD_BYTES = 32
_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})

# media type -> extension used for the server-made file name
EXTENSIONS: dict[str, str] = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
}
UNKNOWN_TYPE = "application/octet-stream"


def detect_type(head: bytes) -> str | None:
    """Media type of a supported original, or None."""
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in _HEIC_BRANDS:
        return "image/heic"
    return None


def detect_file_type(path: Path) -> str | None:
    with path.open("rb") as handle:
        return detect_type(handle.read(HEAD_BYTES))
