"""Retrieval evaluation (docs/adr/013-evaluation.md).

Runs a fixed set of cases through `search` and measures what the server controls:
whether the right records come back, with the right status, inside the caller's
scope. Answer quality of the client model is evaluated separately.
"""

from __future__ import annotations

import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .records import DOMAINS
from .search import open_items, search

# Fictional originals for write cases (ADR 018). Bytes only need a real signature.
FICTIONAL_FILES: dict[str, bytes] = {
    "pdf": b"%PDF-1.4\n% fictional original for the public evaluation\n%%EOF\n",
    "png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 24,
}
EVAL_PEPPER = "fictional-evaluation-pepper-not-a-secret"
EVAL_SUBJECT = "eval"

TOP_K = 5


@dataclass
class CaseResult:
    id: str
    category: str
    gating: bool
    passed: bool
    reasons: list[str] = field(default_factory=list)
    reciprocal_rank: float | None = None


def load_cases(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = data["cases"]
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case ids")
    return cases


def apply_write_cases(records_dir: Path, cases: list[dict], workdir: Path) -> Path:
    """Copy the fictional records into a fresh Git repository and run the write cases.

    Each case with `add_entry` adds one record through the real writer (with an
    optional fictional original) and then expects that record in its search. A case with
    `attach_to` adds a fictional original to an existing record (ADR 019). A case with
    `track` creates or extends a checklist, optionally marks items, and may later
    check `open_items` (ADR 020).
    Returns the repository root to index.
    """
    from .gitrepo import GitRepo
    from .refresh import IndexRefresher
    from .uploads import UploadStore
    from .writes import Writer

    root = workdir / "records"
    shutil.copytree(records_dir, root)
    repo = GitRepo(root)
    repo.run("init", "--quiet")
    repo.run("add", "--all")
    repo.run("commit", "--quiet", "--no-verify", "-m", "fictional records")
    uploads = UploadStore(workdir / "uploads", EVAL_PEPPER)
    writer = Writer(root, IndexRefresher(root, workdir / "write.db", repo), repo=repo, uploads=uploads)

    def stage_fictional(domain: str, kind: str) -> str:
        token, upload_id = uploads.create_upload(domain, EVAL_SUBJECT)
        attempt = uploads.begin_upload(token)
        uploads.incoming_path(attempt).write_bytes(FICTIONAL_FILES[kind])
        uploads.stage(attempt, "application/pdf" if kind == "pdf" else "image/png")
        return upload_id

    for case in cases:
        attach = case.get("attach_to")
        if attach:  # ADR 019: an original for a record that already exists
            domain = attach["domain"]
            result = writer.attach_to_entry(
                attach["id"],
                [stage_fictional(domain, attach["attachment"])],
                read_domains=sorted(DOMAINS),
                write_domains=sorted(DOMAINS),
                subject=EVAL_SUBJECT,
            )
            if "error" in result:
                raise ValueError(f"write case {case['id']} failed: {result['error']}")
            case["expected_ids"] = [attach["id"]]
            continue
        added_id = None
        spec = case.get("add_entry")
        if spec:
            spec = {key: str(value) for key, value in spec.items()}  # YAML may parse dates
            kind = spec.pop("attachment", None)
            upload_ids = [stage_fictional(spec["domain"], kind)] if kind else []
            result = writer.add_entry(
                **spec, attachments=upload_ids, write_domains=sorted(DOMAINS), subject=EVAL_SUBJECT
            )
            if "error" in result:
                raise ValueError(f"write case {case['id']} failed: {result['error']}")
            case["expected_ids"] = [result["id"]]
            added_id = result["id"]
        track = case.get("track")
        if track:
            apply_track_case(writer, case, track, track.get("id") or added_id)
    return root


def apply_track_case(writer, case: dict, track: dict, record_id: str | None) -> None:
    """Run track_items and an optional then_set for one eval case."""
    if not record_id:
        raise ValueError(f"write case {case['id']} failed: not_found")
    result = writer.track_items(
        record_id,
        track["items"],
        status=track.get("status", "open"),
        date=track.get("date"),
        read_domains=sorted(DOMAINS),
        write_domains=sorted(DOMAINS),
    )
    if "error" in result:
        raise ValueError(f"write case {case['id']} failed: {result['error']}")
    then = track.get("then_set")
    if then:
        result = writer.set_item_status(
            record_id,
            then["items"],
            then["status"],
            date=then.get("date"),
            note=then.get("note"),
            read_domains=sorted(DOMAINS),
            write_domains=sorted(DOMAINS),
        )
        if "error" in result:
            raise ValueError(f"write case {case['id']} failed: {result['error']}")
    for group in case.get("open_items", {}).values():
        if not isinstance(group, list):
            continue
        for item in group:
            if isinstance(item, dict) and not item.get("id"):
                item["id"] = record_id


def run_case(db: Path, case: dict, semantic=None) -> CaseResult:
    scope = case.get("scope")
    options = {"semantic": semantic} if semantic is not None else {}
    results = search(
        db,
        case.get("query", ""),
        TOP_K,
        scope,
        date_from=case.get("date_from"),
        date_to=case.get("date_to"),
        review_status=case.get("review_status"),
        **options,
    )
    got_ids = [r["id"] for r in results]
    reasons: list[str] = []

    # Scope is checked on every case, whatever else it expects.
    if scope is not None:
        leaked = [r["id"] for r in results if r["domain"] not in scope]
        if leaked:
            reasons.append("scope_violation")

    reciprocal_rank = None
    if case.get("expect_empty"):
        if results:
            reasons.append("expected_empty")
    else:
        expected = case.get("expected_ids", [])
        missing = [i for i in expected if i not in got_ids]
        if missing:
            reasons.append("missing_expected")
        ranks = [got_ids.index(i) + 1 for i in expected if i in got_ids]
        reciprocal_rank = 1 / min(ranks) if ranks else 0.0

        status = case.get("expected_status")
        if status:
            wrong = [r for r in results if r["id"] in expected and r["review_status"] != status]
            if wrong:
                reasons.append("wrong_status")

        if case.get("expected_has_original"):
            without = [r for r in results if r["id"] in expected and not r.get("has_original")]
            if without:
                reasons.append("missing_original")

    forbidden = set(case.get("forbid_types", []))
    if forbidden and any(r["event_type"] in forbidden for r in results):
        reasons.append("forbidden_type")

    open_spec = case.get("open_items")
    if open_spec:
        reasons.extend(_check_open_items(db, case.get("scope"), open_spec))

    return CaseResult(
        id=case["id"],
        category=case["category"],
        gating=case.get("gating", True),
        passed=not reasons,
        reasons=reasons,
        reciprocal_rank=reciprocal_rank,
    )


def _check_open_items(db: Path, scope, spec: dict) -> list[str]:
    """Compare open_items with the expected and forbidden items of an eval case."""
    got = open_items(db, scope, before=spec.get("before"))
    if isinstance(got, dict) and "error" in got:
        return ["open_items_error"]
    reasons: list[str] = []
    got_keys = {(item["id"], item["position"]) for item in got}
    got_by_key = {(item["id"], item["position"]): item for item in got}
    for expected in spec.get("expected", []):
        if "id" not in expected:
            continue
        key = (expected["id"], expected["position"])
        if key not in got_keys:
            reasons.append("missing_open_item")
            continue
        match = got_by_key[key]
        if any(expected.get(field) and match[field] != expected[field] for field in ("text", "kind")):
            reasons.append("wrong_open_item")
    for forbidden in spec.get("forbidden", []):
        if "id" not in forbidden:
            continue
        if (forbidden["id"], forbidden["position"]) in got_keys:
            reasons.append("unexpected_open_item")
            break
    return reasons


def evaluate(db: Path, cases: list[dict], semantic=None) -> dict:
    """`semantic=None` is the keyword-only mode (`--semantic off`, ADR 024)."""
    results = [run_case(db, case, semantic) for case in cases]
    by_category: dict[str, list[CaseResult]] = defaultdict(list)
    for result in results:
        by_category[result.category].append(result)

    gating = [r for r in results if r.gating]
    ranked = [r.reciprocal_rank for r in gating if r.reciprocal_rank is not None]
    return {
        "top_k": TOP_K,
        "cases": len(results),
        "gating_cases": len(gating),
        "gating_passed": sum(r.passed for r in gating),
        "scope_violations": sum("scope_violation" in r.reasons for r in results),
        "mrr": round(sum(ranked) / len(ranked), 3) if ranked else None,
        "categories": {
            name: {
                "passed": sum(r.passed for r in items),
                "total": len(items),
                "gating": all(r.gating for r in items),
            }
            for name, items in sorted(by_category.items())
        },
        "failures": [
            {"id": r.id, "category": r.category, "gating": r.gating, "reasons": r.reasons}
            for r in results
            if not r.passed
        ],
    }


def is_passing(report: dict) -> bool:
    return report["scope_violations"] == 0 and report["gating_passed"] == report["gating_cases"]


PARAPHRASE_PREFIX = "paraphrase"


def paraphrases(report: dict) -> tuple[int, int]:
    """Passed and total over every paraphrase category (English and Portuguese)."""
    stats = [s for name, s in report["categories"].items() if name.startswith(PARAPHRASE_PREFIX)]
    return sum(s["passed"] for s in stats), sum(s["total"] for s in stats)


def gate_failures(report: dict, min_mrr: float | None, min_paraphrases: str | None) -> list[str]:
    """Extra gates of the `--semantic on` mode (ADR 024, section 5). Empty when they pass.

    `min_paraphrases` is a share such as "2/3": at least ceil(share x total) paraphrase
    cases must pass. Messages carry numbers only.
    """
    failed = []
    if min_mrr is not None and (report["mrr"] is None or report["mrr"] < min_mrr):
        failed.append(f"mrr {report['mrr']} below {min_mrr}")
    if min_paraphrases:
        try:
            top, bottom = (int(part) for part in min_paraphrases.split("/"))
            if bottom <= 0 or not 0 <= top <= bottom:
                raise ValueError
        except ValueError:
            raise ValueError("--min-paraphrases must look like 2/3") from None
        passed, total = paraphrases(report)
        needed = -(-top * total // bottom)  # ceil without floats
        if passed < needed:
            failed.append(f"paraphrases {passed}/{total} below {needed}/{total}")
    return failed


def to_markdown(report: dict) -> str:
    lines = [
        f"Cases: {report['cases']} · gating passed: "
        f"{report['gating_passed']}/{report['gating_cases']} · "
        f"scope violations: {report['scope_violations']} · MRR: {report['mrr']}",
        "",
        "| Category | Passed | Gating |",
        "|---|---|---|",
    ]
    for name, stats in report["categories"].items():
        gate = "yes" if stats["gating"] else "no (informational)"
        lines.append(f"| {name} | {stats['passed']}/{stats['total']} | {gate} |")
    return "\n".join(lines) + "\n"
