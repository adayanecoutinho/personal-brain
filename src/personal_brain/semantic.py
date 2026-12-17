"""Vector side of hybrid search (docs/adr/024-hybrid-search-and-answer-evaluation.md).

Off by default. With `--semantic off` nothing here is imported by the search path, no model
is loaded and no vector table is built.

- The model is `intfloat/multilingual-e5-small`, fp32 ONNX, run by `fastembed` on CPU. Its
  files are fetched at image build time at a pinned revision and checked by sha256
  (`scripts/fetch_model.py`). At run time the loader never touches the network: it reads a
  local directory, and a missing file fails at start.
- Vectors are float32, L2-normalised, so cosine similarity is a dot product.
- `embeddings.db`, next to the index, caches vectors by (model id, record sha256), so a
  rebuild embeds only new or changed records. It is derived data, like the index.
- Nothing here logs a query, a vector, a similarity or record text (ADR 007). Callers log
  counts and timings only.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # numpy is imported lazily: the off mode never loads it
    import numpy as np

# The model, pinned. A change here is a model swap: every cache lookup misses once and the
# similarity floor has to be calibrated again (ADR 024, section 3 and Consequences).
E5_REPO = "intfloat/multilingual-e5-small"
E5_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
E5_DIM = 384
E5_MODEL_ID = f"{E5_REPO}@{E5_REVISION[:12]}:onnx/model.onnx"
# Not the int8 file: it is built for AVX-512 VNNI CPUs, and the server has none (phase 1).
E5_FILES: dict[str, str] = {
    "onnx/model.onnx": "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",  # gitleaks:allow (a public checksum)
    "tokenizer_config.json": "a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b",  # gitleaks:allow (a public checksum)
    "special_tokens_map.json": "d05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7",  # gitleaks:allow (a public checksum)
    "config.json": "69137736cab8b8903a07fe8afaafdda25aac55415a12a55d1bffa9f581abf959",
}

# Minimum cosine similarity for a vector-only result. Calibrated in phase 1 on the fictional
# set, fill mode: every gate passes from 0.846 to 0.850, and 0.848 is the middle of that
# window. Below it the near-miss cases ("MRI" when only an ultrasound order exists) stop
# being empty; above it paraphrases are lost. A model change needs a new calibration.
DEFAULT_FLOOR = 0.848

FUSION_MODES = ("fill", "rrf")
DEFAULT_FUSION = "fill"
RRF_K = 60

MODEL_DIR_ENV = "PERSONAL_BRAIN_MODEL_DIR"
DEFAULT_MODEL_DIR = Path("/opt/models/multilingual-e5-small")
CACHE_FILE = "embeddings.db"
SNIPPET_WORDS = 30


class SemanticError(RuntimeError):
    """The model can't be loaded or run. The message never carries record or query text."""


class Embedder(Protocol):
    """What the index and the search need from a model."""

    model_id: str

    def embed_passages(self, passages: Sequence[tuple[str, str]]) -> np.ndarray:
        """One normalised float32 row per (title, body)."""
        ...

    def embed_query(self, query: str) -> np.ndarray:
        """One normalised float32 vector."""
        ...


def normalise(vectors: np.ndarray) -> np.ndarray:
    import numpy as np

    vectors = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return vectors / np.where(norms == 0, 1, norms)


class E5Embedder:
    """multilingual-e5-small from a local directory. Needs the `semantic` extra."""

    model_id = E5_MODEL_ID

    def __init__(self, model_dir: Path, threads: int | None = None, batch_size: int = 8) -> None:
        model_dir = Path(model_dir)
        missing = [name for name in E5_FILES if not (model_dir / name).is_file()]
        if missing:
            raise SemanticError(f"model files missing in the model directory: {len(missing)}")
        os.environ.setdefault("HF_HUB_OFFLINE", "1")  # never a download at run time
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        try:
            from fastembed import TextEmbedding
            from fastembed.common.model_description import ModelSource, PoolingType
        except ImportError as error:
            raise SemanticError("fastembed is not installed (the 'semantic' extra)") from error
        name = f"{E5_REPO}::{E5_REVISION[:12]}"
        if name not in {m["model"] for m in TextEmbedding.list_supported_models()}:
            TextEmbedding.add_custom_model(
                model=name,
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf=E5_REPO),
                dim=E5_DIM,
                model_file="onnx/model.onnx",
            )
        try:
            self._model = TextEmbedding(
                model_name=name,
                specific_model_path=str(model_dir),
                threads=threads,
                local_files_only=True,
            )
        except Exception as error:  # noqa: BLE001 - only the class name leaves this module
            raise SemanticError(f"model failed to load: {type(error).__name__}") from None
        self._batch_size = batch_size

    def _embed(self, texts: list[str]) -> np.ndarray:
        import numpy as np

        if not texts:
            return np.zeros((0, E5_DIM), dtype=np.float32)
        return normalise(np.asarray(list(self._model.embed(texts, batch_size=self._batch_size))))

    def embed_passages(self, passages: Sequence[tuple[str, str]]) -> np.ndarray:
        # The model's tokenizer cuts the text at 512 tokens (no chunking yet, ADR 024).
        return self._embed([f"passage: {title}\n\n{body}" for title, body in passages])

    def embed_query(self, query: str) -> np.ndarray:
        return self._embed([f"query: {query}"])[0]


@dataclass(frozen=True)
class SemanticConfig:
    """Everything `--semantic on` adds. `None` in its place means the off mode."""

    embedder: Embedder
    floor: float = DEFAULT_FLOOR
    fusion: str = DEFAULT_FUSION

    def __post_init__(self) -> None:
        if self.fusion not in FUSION_MODES:
            raise ValueError(f"fusion must be one of {', '.join(FUSION_MODES)}")
        if not -1.0 <= self.floor <= 1.0:
            raise ValueError("the similarity floor must be between -1 and 1")


def load_default(
    model_dir: Path | None = None,
    floor: float = DEFAULT_FLOOR,
    fusion: str = DEFAULT_FUSION,
) -> SemanticConfig:
    """The production configuration: e5-small from the model directory."""
    directory = model_dir or Path(os.environ.get(MODEL_DIR_ENV) or DEFAULT_MODEL_DIR)
    return SemanticConfig(E5Embedder(directory), floor=floor, fusion=fusion)


# ------------------------------------------------------------------------- cache


def cache_path_for(db_path: Path) -> Path:
    return Path(db_path).with_name(CACHE_FILE)


_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS embeddings (
    model TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (model, sha256)
) WITHOUT ROWID;
"""


@dataclass
class EmbedStats:
    records: int = 0
    embedded: int = 0  # records that missed the cache
    pruned: int = 0  # cache entries no record uses anymore


def vectors_for(
    embedder: Embedder,
    records: Sequence[tuple[str, str, str]],
    cache_path: Path,
) -> tuple[list[bytes], EmbedStats]:
    """Float32 vector bytes for each (sha256, title, body), embedding only cache misses.

    Entries no record uses (another model, or a record that changed or is gone) are deleted.
    """
    import numpy as np

    stats = EmbedStats(records=len(records))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache_path, timeout=30)) as conn:
        conn.executescript(_CACHE_SCHEMA)
        cached = {
            sha: blob
            for sha, blob in conn.execute(
                "SELECT sha256, vector FROM embeddings WHERE model = ?", (embedder.model_id,)
            )
        }
        missing: dict[str, tuple[str, str]] = {}
        for sha, title, body in records:
            if sha not in cached and sha not in missing:
                missing[sha] = (title, body)
        if missing:
            computed = embedder.embed_passages(list(missing.values()))
            for sha, row in zip(missing, computed, strict=True):
                cached[sha] = np.asarray(row, dtype=np.float32).tobytes()
            conn.executemany(
                "INSERT OR REPLACE INTO embeddings (model, sha256, vector) VALUES (?, ?, ?)",
                [(embedder.model_id, sha, cached[sha]) for sha in missing],
            )
        stats.embedded = len(missing)
        used = {sha for sha, _, _ in records}
        stale = [
            (model, sha)
            for model, sha in conn.execute("SELECT model, sha256 FROM embeddings")
            if model != embedder.model_id or sha not in used
        ]
        conn.executemany("DELETE FROM embeddings WHERE model = ? AND sha256 = ?", stale)
        stats.pruned = len(stale)
        conn.commit()
    # Same owner and permissions as index.db: both are created by this process in the same
    # folder (ADR 024, section 3). The cache is health data and is never backed up.
    return [cached[sha] for sha, _, _ in records], stats


# ------------------------------------------------------------------------ search


def rank_by_similarity(
    query_vector: np.ndarray, rows: Sequence[tuple[str, bytes]], floor: float
) -> list[tuple[str, float]]:
    """(id, similarity) of the rows at or above the floor, best first, ties by id."""
    import numpy as np

    if not rows:
        return []
    matrix = np.frombuffer(b"".join(blob for _, blob in rows), dtype=np.float32)
    matrix = matrix.reshape(len(rows), -1)
    sims = matrix @ np.asarray(query_vector, dtype=np.float32)
    kept = [(rows[i][0], float(sims[i])) for i in range(len(rows)) if sims[i] >= floor]
    kept.sort(key=lambda item: (-item[1], item[0]))
    return kept


def body_snippet(body: str, words: int = SNIPPET_WORDS) -> str:
    """First words of the body, for a result no keyword matched (ADR 024, section 1)."""
    parts = body.split()
    text = " ".join(parts[:words])
    return text + ("…" if len(parts) > words else "")
