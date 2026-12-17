"""Embedding spike for ADR 024, phase 1. Not part of the server.

Measures each candidate embedding model on an index built by `personal-brain`:
indexing time, query latency, peak RAM, and the retrieval eval (ADR 013) with the
keyword path alone (`off`) and fused with a vector pass (`rrf`, `fill`) across a
sweep of similarity floors.

The keyword list is the server's own `search()`. The vector candidates are read
with the server's own scope and filter clauses, so scope violations mean the same
thing as in the official eval. The cases are scored by the official
`evaluate()`, with its `search` swapped for the hybrid one.

Privacy (ADR 007, ADR 009): the output has numbers, model names, case ids and
reason codes only. It never prints record text, record ids, queries or questions,
so it can run on the private index. The index is opened read-only and nothing is
written next to it. Vectors live in memory only.

Local, on the fictional records (write cases applied on a temporary copy):

    uv run --with fastembed==0.10.0 --with psutil python scripts/embedding_spike.py \
        --records examples/records --cases eval/cases.fictional.yaml

On the server, on an existing index (write cases are skipped and counted):

    uv run --no-dev --with fastembed==0.10.0 python scripts/embedding_spike.py \
        --db <path to index.db> --cases <path to private cases>

Without --cases on --db, only resources are measured (indexing, RAM, latency),
with the queries of the public fictional set. --anonymize-cases prints case-NN
instead of case ids, for a private set whose ids could hint at a real term.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PUBLIC_CASES = REPO / "eval" / "cases.fictional.yaml"
WRITE_KEYS = ("add_entry", "attach_to", "track")
RRF_K = 60
FUSION_DEPTH = 20  # length of each list fed to the fusion (the server's MAX_LIMIT)
MODES = ("off", "rrf", "fill")

# model key -> how to load it and how to build its inputs
MODELS: dict[str, dict] = {
    "e5-small": {
        "name": "intfloat/multilingual-e5-small",
        "custom": {"hf": "intfloat/multilingual-e5-small", "file": "onnx/model.onnx", "dim": 384},
        "query": "query: {q}",
        "passage": "passage: {title}\n\n{body}",
    },
    "e5-small-o4": {
        "name": "intfloat/multilingual-e5-small",
        "custom": {"hf": "intfloat/multilingual-e5-small", "file": "onnx/model_O4.onnx", "dim": 384},
        "query": "query: {q}",
        "passage": "passage: {title}\n\n{body}",
    },
    "e5-small-int8": {
        "name": "intfloat/multilingual-e5-small",
        "custom": {
            "hf": "intfloat/multilingual-e5-small",
            "file": "onnx/model_qint8_avx512_vnni.onnx",
            "dim": 384,
        },
        "query": "query: {q}",
        "passage": "passage: {title}\n\n{body}",
    },
    "minilm": {
        "name": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        "query": "{q}",
        "passage": "{title}\n\n{body}",
    },
    "gemma": {
        "name": "google/embeddinggemma-300m",
        "query": "task: search result | query: {q}",
        "passage": "title: {title} | text: {body}",
    },
}
DEFAULT_MODELS = "e5-small,minilm,gemma"


# --------------------------------------------------------------------------- utils


def _quiet() -> None:
    """No progress bars or library logs: they could carry file names, never needed here."""
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("TQDM_DISABLE", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    import logging
    import warnings

    warnings.filterwarnings("ignore")
    logging.disable(logging.CRITICAL)


def _rss_mb() -> float | None:
    try:
        import psutil

        return psutil.Process().memory_info().rss / 2**20
    except ImportError:
        try:
            with open("/proc/self/status", encoding="ascii") as status:
                for line in status:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024
        except OSError:
            return None
    return None


def _peak_rss_mb() -> float | None:
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # KiB on Linux
    except ImportError:
        pass
    try:
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20  # Windows
    except (ImportError, AttributeError):
        return None


def _mb(value: float | None) -> int | str:
    return "n/a" if value is None else round(value)


def _load_model(key: str, cache_dir: str, threads: int):
    from fastembed import TextEmbedding

    spec = MODELS[key]
    custom = spec.get("custom")
    if custom:
        from fastembed.common.model_description import ModelSource, PoolingType

        name = f"{spec['name']}::{custom['file']}"
        known = {m["model"] for m in TextEmbedding.list_supported_models()}
        if name not in known:
            TextEmbedding.add_custom_model(
                model=name,
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf=custom["hf"]),
                dim=custom["dim"],
                model_file=custom["file"],
            )
    else:
        name = spec["name"]
    return TextEmbedding(model_name=name, cache_dir=cache_dir, threads=threads)


def _embed(model, texts: list[str]):
    import numpy as np

    vectors = np.asarray(list(model.embed(texts, batch_size=32)), dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.where(norms == 0, 1, norms)


# ------------------------------------------------------------------ hybrid search


class Hybrid:
    """The server's keyword search, fused with a vector pass over the same scope."""

    def __init__(self, db: Path, model, spec: dict, rowid_vectors):
        from personal_brain import search as kw

        self.kw = kw
        self.db = db
        self.model = model
        self.spec = spec
        self.ids, self.matrix = rowid_vectors  # record ids in matrix order
        self.row_of = {record_id: i for i, record_id in enumerate(self.ids)}
        self.query_vectors: dict[str, object] = {}
        self.mode = "off"
        self.floor = 1.0
        self.memo: dict[tuple, tuple] = {}

    def query_vector(self, query: str):
        if query not in self.query_vectors:
            text = self.spec["query"].format(q=query)
            self.query_vectors[query] = _embed(self.model, [text])[0]
        return self.query_vectors[query]

    def candidates(self, domains, date_from, date_to, review_status) -> list[dict]:
        """Every record the keyword path could see for this caller, as search() results."""
        kw = self.kw
        scope_where, scope_params = kw._domain_filter(domains)
        filter_where, filter_params = kw._extra_filters(date_from, date_to, review_status)
        type_where, _ = kw._event_type_filter(None)
        with closing(kw._connect(self.db)) as conn:
            rows = conn.execute(
                f"SELECT {kw._COLUMNS}, '' AS snippet FROM records r"
                f" WHERE 1{scope_where}{filter_where}{type_where}",
                (*scope_params, *filter_params),
            ).fetchall()
        return [kw._result(row) for row in rows]

    def similarities(self, query: str, domains=None, date_from=None, date_to=None, review_status=None):
        """(similarity, result) for every in-scope candidate, best first."""
        candidates = self.candidates(domains, date_from, date_to, review_status)
        if not candidates:
            return []
        vector = self.query_vector(query)
        rows = [self.row_of[c["id"]] for c in candidates]
        sims = self.matrix[rows] @ vector
        order = sims.argsort()[::-1]
        return [(float(sims[i]), candidates[i]) for i in order]

    def search(self, db, query, limit=5, domains=None, date_from=None, date_to=None,
               review_status=None, event_type=None):
        # The sweep repeats each search once per floor: both lists are computed once.
        key = (query, None if domains is None else tuple(sorted(domains)),
               date_from, date_to, review_status, event_type)
        if key not in self.memo:
            keyword = self.kw.search(
                db, query, self.kw.MAX_LIMIT, domains, date_from=date_from, date_to=date_to,
                review_status=review_status, event_type=event_type,
            )
            scored = None
            if self.kw._tokens(query) and not event_type:
                scored = self.similarities(query, domains, date_from, date_to, review_status)
            self.memo[key] = (keyword, scored)
        keyword, scored = self.memo[key]
        if self.mode == "off" or scored is None:
            return keyword[:limit]  # filter-only searches never use vectors (ADR 024, section 1)
        vector = [r for sim, r in scored if sim >= self.floor][:FUSION_DEPTH]
        if self.mode == "fill":
            results = keyword[:limit]
            seen = {r["id"] for r in results}
            for r in vector:
                if len(results) >= limit:
                    break
                if r["id"] not in seen:
                    seen.add(r["id"])
                    results.append(r)
            return results
        # RRF, k = 60. Ties go to the record in the keyword list.
        score: dict[str, float] = {}
        by_id: dict[str, dict] = {}
        kw_rank: dict[str, int] = {}
        for rank, r in enumerate(keyword, start=1):
            score[r["id"]] = score.get(r["id"], 0) + 1 / (RRF_K + rank)
            by_id[r["id"]] = r
            kw_rank[r["id"]] = rank
        for rank, r in enumerate(vector, start=1):
            score[r["id"]] = score.get(r["id"], 0) + 1 / (RRF_K + rank)
            by_id.setdefault(r["id"], r)
        ordered = sorted(score, key=lambda i: (-score[i], i not in kw_rank, kw_rank.get(i, 0)))
        return [by_id[i] for i in ordered[:limit]]


# ------------------------------------------------------------------------- worker


def _floors(args) -> list[float]:
    count = round((args.floor_max - args.floor_min) / args.floor_step)
    return [round(args.floor_min + i * args.floor_step, 4) for i in range(count + 1)]


def _summary(report: dict) -> dict:
    cats = report["categories"]

    def cat(name):
        stats = cats.get(name)
        return [stats["passed"], stats["total"]] if stats else [0, 0]

    return {
        "gating": [report["gating_passed"], report["gating_cases"]],
        "scope_violations": report["scope_violations"],
        "mrr": report["mrr"],
        "paraphrase_en": cat("paraphrase"),
        "paraphrase_pt": cat("paraphrase_pt"),
        "expect_empty": None,  # filled by the caller
        "failures": [
            {"id": f["id"], "gating": f["gating"], "reasons": f["reasons"]}
            for f in report["failures"]
        ],
    }


def _separation(hybrid: Hybrid, cases: list[dict]) -> dict:
    """How far apart the right answers and the near misses sit, before any fusion."""
    positives, paraphrases, negatives = [], [], []
    for case in cases:
        query = case.get("query", "")
        if not hybrid.kw._tokens(query):
            continue
        scored = hybrid.similarities(
            query, case.get("scope"), case.get("date_from"), case.get("date_to"),
            case.get("review_status"),
        )
        if case.get("expect_empty"):
            if scored:
                negatives.append((scored[0][0], case["id"]))
            continue
        sims = {r["id"]: (sim, rank) for rank, (sim, r) in enumerate(scored, start=1)}
        expected = [sims[i] for i in case.get("expected_ids", []) if i in sims]
        if not expected or len(expected) < len(case.get("expected_ids", [])):
            continue
        worst = min(expected)
        entry = {"id": case["id"], "sim": round(worst[0], 4), "vector_rank": max(r for _, r in expected)}
        if case["category"].startswith("paraphrase"):
            paraphrases.append(entry)
        elif case.get("gating", True):
            positives.append(entry)
    worst_negative = max(negatives) if negatives else None
    lowest_para = min(paraphrases, key=lambda e: e["sim"]) if paraphrases else None
    lowest_pos = min(positives, key=lambda e: e["sim"]) if positives else None
    out = {
        "near_miss_max": None if worst_negative is None else {
            "id": worst_negative[1], "sim": round(worst_negative[0], 4)},
        "paraphrase_min": lowest_para,
        "gating_answer_min": lowest_pos,
        "paraphrases": sorted(paraphrases, key=lambda e: e["id"]),
        "near_misses": sorted(
            ({"id": i, "sim": round(s, 4)} for s, i in negatives), key=lambda e: e["id"]),
    }
    if worst_negative is not None:
        above = [e for e in paraphrases if e["sim"] > worst_negative[0]]
        out["paraphrases_above_near_miss_max"] = [len(above), len(paraphrases)]
        if lowest_para is not None:
            out["paraphrase_margin"] = round(lowest_para["sim"] - worst_negative[0], 4)
    return out


def _recommend(sweep: dict) -> dict:
    """Per mode: the floors where every gate passes, and the best paraphrase count there."""
    out = {}
    for mode in ("rrf", "fill"):
        ok = [
            row for row in sweep[mode]
            if row["gating"][0] == row["gating"][1] and row["scope_violations"] == 0
            and row["expect_empty"][0] == row["expect_empty"][1]
            and (row["mrr"] or 0) >= (sweep["off"][0]["mrr"] or 0)
        ]
        if not ok:
            out[mode] = None
            continue
        best = max(r["paraphrase_en"][0] + r["paraphrase_pt"][0] for r in ok)
        plateau = [r["floor"] for r in ok if r["paraphrase_en"][0] + r["paraphrase_pt"][0] == best]
        out[mode] = {
            "paraphrases": best,
            "floor_range": [min(plateau), max(plateau)],
            "floor": round((min(plateau) + max(plateau)) / 2, 3),
            "lowest_safe_floor": min(r["floor"] for r in ok),
        }
    return out


def worker(args) -> dict:
    _quiet()

    from personal_brain import evaluation
    from personal_brain.search import _connect

    result: dict = {"model": args.model, "name": MODELS[args.model]["name"],
                    "file": MODELS[args.model].get("custom", {}).get("file"),
                    "threads": args.threads}
    rss_before = _rss_mb()
    started = time.perf_counter()
    model = _load_model(args.model, args.cache_dir, args.threads)
    _embed(model, ["warm up"])
    result["load_s"] = round(time.perf_counter() - started, 2)
    result["rss_after_load_mb"] = _mb(_rss_mb())
    if args.download_only:
        return result

    db = Path(args.db)
    with closing(_connect(db)) as conn:
        rows = conn.execute("SELECT id, title, body FROM records ORDER BY rowid").fetchall()
    spec = MODELS[args.model]
    passages = [spec["passage"].format(title=r["title"], body=r["body"]) for r in rows]
    started = time.perf_counter()
    matrix = _embed(model, passages)
    index_s = time.perf_counter() - started
    result.update({
        "records": len(rows),
        "dim": int(matrix.shape[1]),
        "index_s": round(index_s, 2),
        "index_ms_per_record": round(1000 * index_s / max(1, len(rows)), 1),
    })

    cases = evaluation.load_cases(Path(args.cases))
    skipped = [c for c in cases if args.skip_writes and any(k in c for k in WRITE_KEYS)]
    cases = [c for c in cases if c not in skipped]
    if args.anonymize_cases:
        # Case ids become their position in the file: case-01 is the first case kept.
        for number, case in enumerate(cases, start=1):
            case["id"] = f"case-{number:02d}"
    result["cases"] = len(cases)
    result["cases_skipped_writes"] = len(skipped)
    hybrid = Hybrid(db, model, spec, ([r["id"] for r in rows], matrix))

    # Latency: one fresh query embedding plus the scoped vector pass, per query.
    queries = [c for c in cases if hybrid.kw._tokens(c.get("query", ""))]
    timings = []
    for _ in range(args.repeat):
        for case in queries:
            hybrid.query_vectors.clear()
            started = time.perf_counter()
            hybrid.similarities(case["query"], case.get("scope"))
            timings.append(1000 * (time.perf_counter() - started))
    hybrid.query_vectors.clear()
    if timings:
        timings.sort()
        result["query_ms_p50"] = round(statistics.median(timings), 1)
        result["query_ms_p95"] = round(timings[min(len(timings) - 1, int(0.95 * len(timings)))], 1)
        result["query_ms_max"] = round(timings[-1], 1)

    if not args.resources_only:
        empty_ids = {c["id"] for c in cases if c.get("expect_empty")}
        evaluation.search = hybrid.search  # evaluate() now runs the hybrid search

        def run(mode: str, floor: float) -> dict:
            hybrid.mode, hybrid.floor = mode, floor
            row = _summary(evaluation.evaluate(db, cases))
            failed_empty = {f["id"] for f in row["failures"] if f["id"] in empty_ids}
            row["expect_empty"] = [len(empty_ids) - len(failed_empty), len(empty_ids)]
            row["floor"] = floor
            return row

        sweep = {"off": [run("off", 1.0)]}
        for mode in ("rrf", "fill"):
            sweep[mode] = [run(mode, floor) for floor in _floors(args)]
        result["sweep"] = sweep
        result["separation"] = _separation(hybrid, cases)
        result["recommended"] = _recommend(sweep)
        evaluation.search = hybrid.kw.search

    result["peak_rss_mb"] = _mb(_peak_rss_mb())
    result["rss_before_model_mb"] = _mb(rss_before)
    return result


# ------------------------------------------------------------------------- report


def _pair(p) -> str:
    return f"{p[0]}/{p[1]}"


def _changes(rows: list[dict]) -> list[dict]:
    """Sweep rows where any metric changes, so the table stays short."""
    keep, last = [], None
    for row in rows:
        key = (tuple(row["gating"]), row["scope_violations"], row["mrr"],
               tuple(row["paraphrase_en"]), tuple(row["paraphrase_pt"]), tuple(row["expect_empty"]))
        if key != last:
            keep.append(row)
            last = key
    return keep


def _cell(result: dict, mode: str) -> str:
    if "recommended" not in result:
        return "n/a"
    m = result["recommended"].get(mode)
    if m is None:
        return "no safe floor"
    return f"{m['floor']} ({m['floor_range'][0]}-{m['floor_range'][1]}), {m['paraphrases']}"


def to_markdown(results: list[dict]) -> str:
    out = []
    ok = [r for r in results if "error" not in r]
    out.append("## Summary\n")
    out.append("| Model | File | Dim | Load s | Index s (ms/record) | Query p50 / p95 ms | Peak RSS MB |"
               " RRF: floor, paraphrases | Fill: floor, paraphrases |")
    out.append("|---|---|---|---|---|---|---|---|---|")
    for r in results:
        if "error" in r:
            out.append(f"| {r['model']} | error: {r['error']} | | | | | | | |")
            continue

        out.append(
            f"| {r['model']} | {r.get('file') or 'built-in'} | {r['dim']} | {r['load_s']} |"
            f" {r['index_s']} ({r['index_ms_per_record']}) |"
            f" {r.get('query_ms_p50', '-')} / {r.get('query_ms_p95', '-')} |"
            f" {r['peak_rss_mb']} | {_cell(r, 'rrf')} | {_cell(r, 'fill')} |"
        )
    if ok:
        first = ok[0]
        out.append(
            f"\nRecords: {first['records']}; cases: {first['cases']}"
            f" (write cases skipped: {first['cases_skipped_writes']}); threads: {first['threads']}"
        )
    for r in ok:
        if "sweep" not in r:
            continue
        sweep, sep = r["sweep"], r["separation"]
        base = sweep["off"][0]
        out.append(f"\n## {r['model']}\n")
        out.append(
            f"Keyword only: gating {_pair(base['gating'])}, scope {base['scope_violations']},"
            f" MRR {base['mrr']}, paraphrases en {_pair(base['paraphrase_en'])}"
            f" pt {_pair(base['paraphrase_pt'])}, expect_empty {_pair(base['expect_empty'])}"
        )
        if base["paraphrase_en"][1] + base["paraphrase_pt"][1] == 0:
            out.append("\nNo case in category paraphrase or paraphrase_pt: the floor columns"
                       " show safe floors only, not a calibrated choice.")
        nm, pm, gm = sep["near_miss_max"], sep["paraphrase_min"], sep["gating_answer_min"]
        out.append(
            "\nSimilarity: highest near miss "
            + (f"{nm['sim']} ({nm['id']})" if nm else "-")
            + "; lowest paraphrase hit "
            + (f"{pm['sim']} ({pm['id']})" if pm else "-")
            + "; lowest gating answer "
            + (f"{gm['sim']} ({gm['id']})" if gm else "-")
            + (f"; paraphrases above the highest near miss {_pair(sep['paraphrases_above_near_miss_max'])}"
               if "paraphrases_above_near_miss_max" in sep else "")
        )
        if sep["paraphrases"]:
            out.append("\n| Paraphrase case | Similarity | Vector rank |\n|---|---|---|")
            for e in sep["paraphrases"]:
                out.append(f"| {e['id']} | {e['sim']} | {e['vector_rank']} |")
        if sep["near_misses"]:
            out.append("\n| Empty case | Highest similarity |\n|---|---|")
            for e in sep["near_misses"]:
                out.append(f"| {e['id']} | {e['sim']} |")
        out.append("\n| Mode | Floor from | Gating | Scope | MRR | Para en | Para pt | Empty | Failing cases |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for mode in ("rrf", "fill"):
            for row in _changes(sweep[mode]):
                failing = ", ".join(
                    f"{f['id']}:{'+'.join(f['reasons'])}" for f in row["failures"] if f["gating"]
                ) or "-"
                out.append(
                    f"| {mode} | {row['floor']} | {_pair(row['gating'])} | {row['scope_violations']} |"
                    f" {row['mrr']} | {_pair(row['paraphrase_en'])} | {_pair(row['paraphrase_pt'])} |"
                    f" {_pair(row['expect_empty'])} | {failing} |"
                )
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- main


def _run_worker(args, model: str, db: Path, cases: Path, extra: list[str]) -> dict:
    command = [
        sys.executable, __file__, "--worker", "--model", model, "--db", str(db),
        "--cases", str(cases), "--cache-dir", args.cache_dir, "--threads", str(args.threads),
        "--repeat", str(args.repeat), "--floor-min", str(args.floor_min),
        "--floor-max", str(args.floor_max), "--floor-step", str(args.floor_step), *extra,
    ]
    if args.skip_writes:
        command.append("--skip-writes")
    if args.resources_only:
        command.append("--resources-only")
    if args.anonymize_cases:
        command.append("--anonymize-cases")
    # stderr is dropped: library messages are not needed and must not reach a log.
    done = subprocess.run(
        command, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return {"model": model, "error": f"worker_exit_{done.returncode}"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--records", type=Path, help="build a temporary index from these records")
    source.add_argument("--db", type=Path, help="an existing index.db (opened read-only)")
    parser.add_argument("--cases", type=Path, help="eval cases (default with --records: the public set)")
    parser.add_argument("--models", default=DEFAULT_MODELS, help=f"comma list of {', '.join(MODELS)}")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--repeat", type=int, default=3, help="latency passes over the queries")
    parser.add_argument("--floor-min", type=float, default=0.0)
    parser.add_argument("--floor-max", type=float, default=0.99)
    parser.add_argument("--floor-step", type=float, default=0.002,
                        help="fine enough for models whose similarities sit in a narrow band (e5)")
    parser.add_argument("--cache-dir", default=str(Path(tempfile.gettempdir()) / "pb-spike-models"),
                        help="where model files are downloaded (outside the repository)")
    parser.add_argument("--anonymize-cases", action="store_true",
                        help="print case-NN (order in the cases file, write cases left out) instead of case ids")
    parser.add_argument("--json", type=Path, help="write the full results here")
    parser.add_argument("--markdown", type=Path, help="write the tables here")
    # internal
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--model", help=argparse.SUPPRESS)
    parser.add_argument("--download-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--skip-writes", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--resources-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.worker:
        try:
            result = worker(args)
        except Exception as error:  # noqa: BLE001 - report only the class name: a message could hold text
            result = {"model": args.model, "error": type(error).__name__}
        print(json.dumps(result))
        return 0

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    unknown = [m for m in models if m not in MODELS]
    if unknown:
        parser.error(f"unknown models: {', '.join(unknown)}")

    with tempfile.TemporaryDirectory() as tmp:
        if args.records:
            from personal_brain.evaluation import apply_write_cases, load_cases
            from personal_brain.index import build_index

            cases_path = args.cases or PUBLIC_CASES
            cases = load_cases(cases_path)
            records = args.records
            if any(k in c for c in cases for k in WRITE_KEYS):
                # Same as `personal-brain eval`: write cases run on a temporary copy.
                records = apply_write_cases(args.records, cases, Path(tmp))
                # apply_write_cases fills in the expected ids of write cases: the
                # workers must read these cases, not the file.
                import yaml

                cases_path = Path(tmp) / "cases.applied.yaml"
                cases_path.write_text(yaml.safe_dump({"cases": cases}, allow_unicode=True), encoding="utf-8")
            db = Path(tmp) / "spike.db"
            build_index(records, db)
        else:
            db = args.db
            if not db.is_file():
                parser.error("--db: no such file")
            args.skip_writes = True
            cases_path = args.cases or PUBLIC_CASES
            args.resources_only = args.cases is None

        results = []
        for model in models:
            print(f"model {model}: download/load", file=sys.stderr, flush=True)
            loaded = _run_worker(args, model, db, cases_path, ["--download-only"])
            if "error" in loaded:
                results.append({"model": model, "error": f"download_or_load:{loaded['error']}"})
                continue
            print(f"model {model}: measure", file=sys.stderr, flush=True)
            results.append(_run_worker(args, model, db, cases_path, []))

    report = to_markdown(results)
    print(report)
    if args.markdown:
        args.markdown.write_text(report, encoding="utf-8")
    if args.json:
        args.json.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0 if all("error" not in r for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
