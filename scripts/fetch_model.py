"""Fetch the embedding model for `--semantic on` (ADR 024, section 2). Build time only.

Downloads the files of `intfloat/multilingual-e5-small` at the pinned revision into a local
directory and checks each one against its sha256 in `personal_brain.semantic.E5_FILES`.
A file that is already there with the right hash is not downloaded again. Any mismatch
deletes the file and exits with an error, so an image is never built with a wrong model.

The Dockerfile runs it once; CI runs it into a cached directory. At run time the server
reads that directory and never touches the network (HF_HUB_OFFLINE=1).

    uv run --extra semantic python scripts/fetch_model.py /opt/models/multilingual-e5-small
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

from personal_brain.semantic import E5_FILES, E5_REPO, E5_REVISION


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch(target: Path) -> int:
    from huggingface_hub import hf_hub_download

    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name, expected in E5_FILES.items():
            path = target / name
            if path.is_file() and _sha256(path) == expected:
                print(f"ok (cached) {name}")
                continue
            downloaded = Path(
                hf_hub_download(E5_REPO, name, revision=E5_REVISION, cache_dir=tmp)
            )
            actual = _sha256(downloaded)
            if actual != expected:
                print(f"sha256 mismatch for {name}: {actual}", file=sys.stderr)
                return 1
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(downloaded, path)
            print(f"ok {name}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: fetch_model.py <target directory>", file=sys.stderr)
        sys.exit(2)
    sys.exit(fetch(Path(sys.argv[1])))
