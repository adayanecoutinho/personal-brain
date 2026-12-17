"""Answer evaluation, level 1 (ADR 024, section 5). Fictional data only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from personal_brain.answer_eval import (
    evaluate_answers,
    is_passing,
    load_answers,
    run_question,
)
from personal_brain.cli import main

ANSWERS = Path(__file__).resolve().parent.parent / "eval" / "answers.fictional.yaml"


def test_the_fictional_key_passes_in_off_mode(db):
    report = evaluate_answers(db, load_answers(ANSWERS))
    assert is_passing(report)
    assert report["scope_violations"] == 0
    # Questions whose words are not in the record are informational without vectors.
    informational = {f["id"] for f in report["failures"] if not f["gating"]}
    assert informational == {
        q["id"] for q in load_answers(ANSWERS) if q.get("needs_semantic")
    }


def test_a_missing_fact_fails(db):
    question = {
        "id": "q", "query": "blood count", "cite": ["exam-2026-04-02-blood"],
        "facts": ["a value that is not in the record"],
    }
    result = run_question(db, question)
    assert not result.passed and result.reasons == ["missing_fact"]


def test_facts_are_read_from_the_cited_records_only(db):
    # "omeprazole 20 mg" is in the prescription, not in the dermatology visit.
    question = {
        "id": "q", "query": "dermatology", "cite": ["enc-2026-03-12-derm"], "facts": ["20 mg"],
    }
    assert run_question(db, question).reasons == ["missing_fact"]


def test_a_missing_citation_fails(db):
    question = {"id": "q", "query": "blood count", "cite": ["enc-2026-03-12-derm"]}
    assert run_question(db, question).reasons == ["missing_citation"]


def test_a_pending_answer_needs_a_pending_record(db):
    question = {
        "id": "q", "query": "blood count", "cite": ["exam-2026-04-02-blood"], "pending": True,
    }
    assert run_question(db, question).reasons == ["pending_not_flagged"]


def test_expect_empty(db):
    assert run_question(db, {"id": "q", "query": "MRI", "expect_empty": True}).passed
    result = run_question(db, {"id": "q", "query": "omeprazole", "expect_empty": True})
    assert result.reasons == ["expected_empty"]


def test_scope_holds(db):
    question = {
        "id": "q", "query": "blood count", "scope": ["training"],
        "cite": ["exam-2026-04-02-blood"],
    }
    result = run_question(db, question)
    assert result.reasons == ["missing_citation"]


def test_needs_semantic_is_gating_only_with_vectors(db):
    question = {"id": "q", "query": "zzz", "cite": ["enc-2026-03-12-derm"], "needs_semantic": True}
    assert run_question(db, question).gating is False


def test_the_key_is_validated(tmp_path):
    path = tmp_path / "answers.yaml"
    path.write_text("questions:\n  - id: a\n    query: x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="needs cite or expect_empty"):
        load_answers(path)
    path.write_text(
        "questions:\n  - {id: a, query: x, cite: [r]}\n  - {id: a, query: y, cite: [r]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_answers(path)


def test_cli_prints_ids_and_reason_codes_only(tmp_path, examples_dir, capsys):
    out = tmp_path / "report.json"
    code = main([
        "answer-eval", "--answers", str(ANSWERS), "--records", str(examples_dir),
        "--json", str(out),
    ])
    assert code == 0
    printed = capsys.readouterr().out
    for question in load_answers(ANSWERS):
        assert question["query"] not in printed
        assert question.get("question", "\0") not in printed
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["gating_passed"] == report["gating_questions"]
