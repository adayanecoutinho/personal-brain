"""Hybrid search behind --semantic (ADR 024). Fictional data only.

A fake, deterministic embedder stands in for the model, so pytest needs no model file.
The real model runs in CI through `personal-brain eval --semantic on`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from personal_brain.cli import main
from personal_brain.evaluation import evaluate, gate_failures, load_cases
from personal_brain.index import build_index
from personal_brain.refresh import IndexRefresher
from personal_brain.search import search
from personal_brain.semantic import (
    CACHE_FILE,
    SemanticConfig,
    body_snippet,
    rank_by_similarity,
)

GOLDEN = Path(__file__).resolve().parent / "golden"
CASES = Path(__file__).resolve().parent.parent / "eval" / "cases.fictional.yaml"
DIM = 1024
_WORD = re.compile(r"\w+", re.UNICODE)


class FakeEmbedder:
    """Bag of words hashed into DIM buckets. `synonyms` maps a query word to a record word."""

    def __init__(self, synonyms: dict[str, str] | None = None, model_id: str = "fake-1") -> None:
        self.synonyms = synonyms or {}
        self.model_id = model_id
        self.passages = 0
        self.queries = 0

    def _vector(self, text: str) -> np.ndarray:
        vector = np.zeros(DIM, dtype=np.float32)
        for word in _WORD.findall(text.lower()):
            word = self.synonyms.get(word, word)
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector

    def embed_passages(self, passages):
        self.passages += len(passages)
        return np.stack([self._vector(f"{title} {body}") for title, body in passages])

    def embed_query(self, query):
        self.queries += 1
        return self._vector(query)


class FixedEmbedder:
    """Every record of one domain sits exactly on the query: the worst case for scope."""

    model_id = "fixed-1"

    def __init__(self, near_word: str) -> None:
        self.near_word = near_word

    def embed_passages(self, passages):
        rows = []
        for title, body in passages:
            near = self.near_word in f"{title} {body}".lower()
            rows.append([1.0, 0.0] if near else [0.6, 0.8])
        return np.asarray(rows, dtype=np.float32)

    def embed_query(self, query):
        return np.asarray([1.0, 0.0], dtype=np.float32)


def _golden_cases():
    return load_cases(CASES)


# ------------------------------------------------------------------ off mode is today


def test_off_mode_results_are_byte_identical_to_the_keyword_search(db):
    expected = json.loads((GOLDEN / "search_off.json").read_text(encoding="utf-8"))
    cases = {case["id"]: case for case in _golden_cases()}
    got = []
    for item in expected:
        case = cases[item["case"]]
        got.append({
            "case": item["case"],
            "limit": item["limit"],
            "results": search(
                db, case.get("query", ""), item["limit"], case.get("scope"),
                date_from=case.get("date_from"), date_to=case.get("date_to"),
                review_status=case.get("review_status"),
            ),
        })
    dump = json.dumps(got, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    assert dump == (GOLDEN / "search_off.json").read_text(encoding="utf-8")


def test_off_mode_eval_report_is_unchanged(tmp_path, examples_dir):
    out = tmp_path / "report.json"
    code = main([
        "eval", "--cases", str(CASES), "--records", str(examples_dir), "--json", str(out),
        "--semantic", "off",
    ])
    assert code == 0
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(
        (GOLDEN / "eval_off.json").read_text(encoding="utf-8")
    )


def test_off_mode_builds_no_vector_table_and_no_cache(db):
    with sqlite3.connect(db) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert "records_vec" not in tables
    assert not (db.parent / CACHE_FILE).exists()


def test_off_mode_never_imports_the_model_runtime(tmp_path, examples_dir):
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from personal_brain import server\n"
        "from personal_brain.index import build_index\n"
        "from personal_brain.search import search\n"
        f"db = Path({str(tmp_path / 'i.db')!r})\n"
        f"build_index(Path({str(examples_dir)!r}), db)\n"
        "search(db, 'blood')\n"
        "server.create_server(db)\n"
        "print(sorted(m for m in ('fastembed', 'onnxruntime', 'tokenizers') if m in sys.modules))\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# ------------------------------------------------------------------ vectors and cache


def _semantic(embedder=None, **options) -> SemanticConfig:
    return SemanticConfig(embedder or FakeEmbedder(), **{"floor": 0.5, **options})


def test_on_mode_builds_one_vector_per_record_with_the_same_rowid(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    count = build_index(examples_dir, db, _semantic())
    with sqlite3.connect(db) as conn:
        vec = conn.execute("SELECT count(*) FROM records_vec").fetchone()[0]
        orphans = conn.execute(
            "SELECT count(*) FROM records_vec v LEFT JOIN records r ON r.rowid = v.rowid"
            " WHERE r.rowid IS NULL"
        ).fetchone()[0]
        size = conn.execute("SELECT length(vector) FROM records_vec LIMIT 1").fetchone()[0]
    assert vec == count and orphans == 0
    assert size == DIM * 4  # float32


def test_the_cache_embeds_only_new_or_changed_records(tmp_path, examples_dir):
    records = tmp_path / "records"
    shutil.copytree(examples_dir, records)
    db = tmp_path / "index" / "index.db"
    embedder = FakeEmbedder()
    stats = []
    count = build_index(records, db, _semantic(embedder), on_embed=lambda s, _: stats.append(s))
    assert stats[-1].embedded == count and (db.parent / CACHE_FILE).is_file()

    build_index(records, db, _semantic(embedder), on_embed=lambda s, _: stats.append(s))
    assert stats[-1].embedded == 0  # a rebuild with nothing changed embeds nothing

    note = records / "training" / "methodology" / "progressive-overload.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nOne more fictional line.\n", encoding="utf-8")
    build_index(records, db, _semantic(embedder), on_embed=lambda s, _: stats.append(s))
    assert stats[-1].embedded == 1
    assert stats[-1].pruned == 1  # the old version of that record left the cache

    other = FakeEmbedder(model_id="fake-2")
    build_index(records, db, _semantic(other), on_embed=lambda s, _: stats.append(s))
    assert stats[-1].embedded == count  # a model swap re-embeds everything once
    with sqlite3.connect(db.parent / CACHE_FILE) as conn:
        models = {row[0] for row in conn.execute("SELECT DISTINCT model FROM embeddings")}
    assert models == {"fake-2"}


def test_the_cache_holds_vectors_only(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic())
    with sqlite3.connect(db.parent / CACHE_FILE) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(embeddings)")]
    assert columns == ["model", "sha256", "vector"]


def test_a_failed_embedding_keeps_the_previous_index(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic())
    before = db.read_bytes()

    class Broken(FakeEmbedder):
        def embed_passages(self, passages):
            raise RuntimeError("runtime failure")

    refresher = IndexRefresher(examples_dir, db, semantic=_semantic(Broken(model_id="broken")))
    assert refresher._rebuild(None) is False
    assert db.read_bytes() == before
    assert not db.with_name(db.name + ".building").exists()


def test_every_rebuild_after_a_write_keeps_the_vectors(tmp_path):
    from writehelpers import make_repo

    root, repo = make_repo(tmp_path)
    db = tmp_path / "index.db"
    refresher = IndexRefresher(root, db, repo, semantic=_semantic())
    assert refresher.rebuild()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM records_vec").fetchone()[0] > 0


# ------------------------------------------------------------------ search, on mode


def test_scope_filter_runs_before_the_vectors_are_scored(tmp_path, examples_dir):
    """A health record that sits exactly on the query never reaches a training caller."""
    db = tmp_path / "index.db"
    build_index(examples_dir, db, SemanticConfig(FixedEmbedder("omeprazole"), floor=0.0))
    semantic = SemanticConfig(FixedEmbedder("omeprazole"), floor=0.0)

    open_results = search(db, "zzz nothing matches", 20, None, semantic=semantic)
    assert open_results[0]["domain"] == "health"  # without a scope it would rank first

    scoped = search(db, "zzz nothing matches", 20, ["training"], semantic=semantic)
    assert scoped and all(r["domain"] == "training" for r in scoped)

    # The ranking a training caller sees is the one of an index that has no health record.
    training_only = tmp_path / "training-only"
    shutil.copytree(examples_dir / "training", training_only / "training")
    db_training = tmp_path / "training.db"
    build_index(training_only, db_training, SemanticConfig(FixedEmbedder("omeprazole"), floor=0.0))
    alone = search(db_training, "zzz nothing matches", 20, ["training"], semantic=semantic)
    assert [r["id"] for r in scoped] == [r["id"] for r in alone]


def test_scope_holds_for_every_public_case_in_on_mode(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    semantic = SemanticConfig(FixedEmbedder("fictional"), floor=0.0)  # everything is near
    build_index(examples_dir, db, semantic)
    report = evaluate(db, load_cases(CASES), semantic=semantic)
    assert report["scope_violations"] == 0


def test_filters_and_tracking_exclusion_apply_to_the_vector_pass(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    semantic = SemanticConfig(FixedEmbedder("fictional"), floor=0.0)
    build_index(examples_dir, db, semantic)
    results = search(db, "zzz", 20, None, semantic=semantic, review_status="pending")
    assert results and all(r["review_status"] == "pending" for r in results)
    results = search(db, "zzz", 20, None, semantic=semantic, date_from="2026-03", date_to="2026-03")
    assert results and all(r["date"].startswith("2026-03") for r in results)
    results = search(db, "zzz", 20, None, semantic=semantic)
    assert all(r["event_type"] != "tracking" for r in results)


def test_a_paraphrase_is_found_by_meaning_and_marked_semantic(tmp_path, examples_dir):
    embedder = FakeEmbedder({"stomach": "gastroenterology", "doctor": "gastroenterology"})
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic(embedder))
    off = search(db, "stomach doctor", 5, ["health"])
    on = search(db, "stomach doctor", 5, ["health"], semantic=_semantic(embedder, floor=0.1))
    assert off == []
    assert on and all(r["match"] == "semantic" for r in on)
    assert "Gastroenterology" in on[0]["title"]
    words = on[0]["snippet"].rstrip("…").split()
    assert 0 < len(words) <= 30 and "[" not in on[0]["snippet"]


def test_fill_never_changes_the_keyword_results(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    semantic = SemanticConfig(FixedEmbedder("fictional"), floor=0.0)
    build_index(examples_dir, db, semantic)
    for case in _golden_cases():
        query = case.get("query", "")
        if not query:
            continue
        kwargs = {
            "date_from": case.get("date_from"), "date_to": case.get("date_to"),
            "review_status": case.get("review_status"),
        }
        off = search(db, query, 5, case.get("scope"), **kwargs)
        on = search(db, query, 5, case.get("scope"), semantic=semantic, **kwargs)
        assert [{k: v for k, v in r.items() if k != "match"} for r in on[: len(off)]] == off
        assert all(r["match"] in ("keyword", "both") for r in on[: len(off)])
        assert all(r["match"] == "semantic" for r in on[len(off):])


def test_below_the_floor_nothing_comes_back(tmp_path, examples_dir):
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic())
    assert search(db, "zzz qqq", 5, None, semantic=_semantic(floor=0.99)) == []


def test_a_filter_only_search_does_not_use_vectors(tmp_path, examples_dir):
    embedder = FakeEmbedder()
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic(embedder))
    semantic = _semantic(embedder)
    assert search(db, "", 5, None, review_status="pending", semantic=semantic) == search(
        db, "", 5, None, review_status="pending"
    )
    assert embedder.queries == 0


def test_an_index_without_vectors_falls_back_to_keywords(db):
    semantic = _semantic()
    on = search(db, "omeprazole", 5, None, semantic=semantic)
    off = search(db, "omeprazole", 5, None)
    assert [{k: v for k, v in r.items() if k != "match"} for r in on] == off
    assert {r["match"] for r in on} == {"keyword"}


def test_rrf_mode_is_available_and_ranks_records_found_by_both_first(tmp_path, examples_dir):
    embedder = FakeEmbedder()
    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic(embedder))
    results = search(db, "omeprazole", 5, None, semantic=_semantic(embedder, floor=0.2, fusion="rrf"))
    assert results and results[0]["match"] == "both"
    with pytest.raises(ValueError):
        SemanticConfig(embedder, fusion="weighted")


def test_a_failing_query_embedding_logs_no_query_text(tmp_path, examples_dir, caplog):
    class Broken(FakeEmbedder):
        def embed_query(self, query):
            raise RuntimeError(f"cannot embed {query}")

    db = tmp_path / "index.db"
    build_index(examples_dir, db, _semantic())
    with caplog.at_level(logging.DEBUG):
        results = search(db, "omeprazole secretword", 5, None, semantic=_semantic(Broken()))
    assert all(r["match"] == "keyword" for r in results)
    assert "secretword" not in caplog.text and "omeprazole" not in caplog.text
    assert "semantic_query_failed: RuntimeError" in caplog.text


def test_rank_by_similarity_orders_and_cuts_at_the_floor():
    a = np.asarray([1.0, 0.0], dtype=np.float32).tobytes()
    b = np.asarray([0.6, 0.8], dtype=np.float32).tobytes()
    c = np.asarray([0.0, 1.0], dtype=np.float32).tobytes()
    ranked = rank_by_similarity(np.asarray([1.0, 0.0]), [("c", c), ("b", b), ("a", a)], 0.5)
    assert [i for i, _ in ranked] == ["a", "b"]


def test_body_snippet_keeps_thirty_words():
    body = " ".join(f"w{i}" for i in range(40))
    assert body_snippet(body).split()[-1] == "w29…"
    assert body_snippet("short body") == "short body"


# ------------------------------------------------------------------ CLI and gates


def test_semantic_on_without_model_files_fails_at_start(tmp_path, examples_dir, capsys):
    code = main([
        "build", "--records", str(examples_dir), "--db", str(tmp_path / "i.db"),
        "--semantic", "on", "--model-dir", str(tmp_path / "no-model"),
    ])
    assert code == 1
    assert "model files missing" in capsys.readouterr().err
    assert not (tmp_path / "i.db").exists()


def test_gates_of_the_on_mode():
    report = {
        "mrr": 0.981,
        "categories": {
            "paraphrase": {"passed": 1, "total": 3, "gating": False},
            "paraphrase_pt": {"passed": 8, "total": 8, "gating": False},
            "scope": {"passed": 4, "total": 4, "gating": True},
        },
    }
    assert gate_failures(report, 0.981, "2/3") == []
    assert gate_failures(report, 0.99, None) == ["mrr 0.981 below 0.99"]
    report["categories"]["paraphrase_pt"]["passed"] = 6
    assert gate_failures(report, None, "2/3") == ["paraphrases 7/11 below 8/11"]
    with pytest.raises(ValueError):
        gate_failures(report, None, "two thirds")
