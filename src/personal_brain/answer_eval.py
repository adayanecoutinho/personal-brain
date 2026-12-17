"""Answer evaluation, level 1 (docs/adr/024-hybrid-search-and-answer-evaluation.md, section 5).

Plays the client: `search`, then `read_entry` on every result, and checks the evidence
against a fixed answer key. It answers "could a correct answer be written from what the
server returned?" (context recall). No model is involved, so it is deterministic and runs
in CI.

The report carries question ids and reason codes only, never a question, a query or
record text, so the same code can run on the private key (ADR 009, ADR 013).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .search import read_entry, search

TOP_K = 5
_REQUIRED = ("id", "query")


@dataclass
class AnswerResult:
    id: str
    gating: bool
    passed: bool
    reasons: list[str] = field(default_factory=list)


def load_answers(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    questions = data["questions"]
    ids = [q.get("id") for q in questions]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate question ids")
    for question in questions:
        missing = [key for key in _REQUIRED if not question.get(key)]
        if missing:
            raise ValueError(f"question {question.get('id')}: missing {', '.join(missing)}")
        if not question.get("expect_empty") and not question.get("cite"):
            raise ValueError(f"question {question['id']}: needs cite or expect_empty")
    return questions


def _evidence_text(entry: dict) -> str:
    """What a client sees of a record: its date, title and body."""
    return "\n".join(str(entry.get(key, "")) for key in ("date", "title", "body")).casefold()


def run_question(db: Path, question: dict, semantic=None) -> AnswerResult:
    scope = question.get("scope")
    options = {"semantic": semantic} if semantic is not None else {}
    results = search(db, question["query"], question.get("top_k", TOP_K), scope, **options)
    gating = question.get("gating", True) and (
        semantic is not None or not question.get("needs_semantic")
    )
    reasons: list[str] = []

    if question.get("expect_empty"):
        if results:
            reasons.append("expected_empty")
        return AnswerResult(question["id"], gating, not reasons, reasons)

    entries = {}
    for result in results:
        entry = read_entry(db, result["id"], scope)
        if entry is None:  # outside the scope: search must never have returned it
            reasons.append("scope_violation")
            continue
        entries[entry["id"]] = entry

    cite = question.get("cite", [])
    if any(record_id not in entries for record_id in cite):
        reasons.append("missing_citation")
    cited = [entries[i] for i in cite if i in entries]
    evidence = "\n".join(_evidence_text(entry) for entry in cited)
    if any(str(fact).casefold() not in evidence for fact in question.get("facts", [])):
        reasons.append("missing_fact")
    if question.get("pending") and cited and not any(
        entry["review_status"] == "pending" for entry in cited
    ):
        reasons.append("pending_not_flagged")
    return AnswerResult(question["id"], gating, not reasons, reasons)


def evaluate_answers(db: Path, questions: list[dict], semantic=None) -> dict:
    results = [run_question(db, question, semantic) for question in questions]
    gating = [r for r in results if r.gating]
    return {
        "level": 1,
        "top_k": TOP_K,
        "questions": len(results),
        "gating_questions": len(gating),
        "gating_passed": sum(r.passed for r in gating),
        "passed": sum(r.passed for r in results),
        "scope_violations": sum("scope_violation" in r.reasons for r in results),
        "failures": [
            {"id": r.id, "gating": r.gating, "reasons": r.reasons} for r in results if not r.passed
        ],
    }


def is_passing(report: dict) -> bool:
    return report["scope_violations"] == 0 and report["gating_passed"] == report["gating_questions"]


def to_markdown(report: dict) -> str:
    return (
        f"Answer eval, level 1: {report['questions']} questions · gating passed: "
        f"{report['gating_passed']}/{report['gating_questions']} · all passed: "
        f"{report['passed']}/{report['questions']} · scope violations: "
        f"{report['scope_violations']}\n"
    )
