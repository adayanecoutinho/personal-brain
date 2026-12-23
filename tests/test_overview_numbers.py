"""The numbers in the Overview must match their sources (ADR 025)."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_overview_numbers", ROOT / "scripts" / "check_overview_numbers.py"
)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

OVERVIEW = """# Title

**9/9** required cases · **0** out-of-scope results · **MRR 0.900** (fictional evaluation set, [see Quality](quality.md))

| Result | Value | Measured on |
|---|---|---|
| Required retrieval cases | 9/9 | fictional set |
| Results outside the caller's scope | 0 | fictional set |
| Mean reciprocal rank (MRR) | 0.900 | fictional set |
| Overall hits, before and after hybrid search | 10% → 20% | private set |
| MRR, before and after hybrid search | 0.100 → 0.200 | private set |
| Portuguese paraphrases, before and after | 1/5 → 2/5 | private set |
| Backup restore, all files matched by SHA-256 | 7 s for 1.5 MB | one drill |
"""
QUALITY = """# Quality

| Retrieval, keyword and hybrid | 9/9 required cases, 0 scope violations, MRR 0.900 in both modes | results |
| Portuguese paraphrases | 7/7 | 7/7 |
| Recoverability | Restore | Rebuilt | 7 s for 1.5 MB, one drill |

## Private evaluation

| Metric | Keyword | Hybrid |
|---|---|---|
| Overall hits | 10% | 20% |
| MRR | 0.100 | 0.200 |
| Portuguese paraphrases | 1/5 | 2/5 |
"""
SUMMARY = "Cases: 12 · gating passed: 9/9 · scope violations: 0 · MRR: 0.900\n"


def run(tmp_path, capsys, overview=OVERVIEW, quality=QUALITY, results=SUMMARY * 2):
    for name, text in ((check.OVERVIEW, overview), (check.QUALITY, quality), (check.RESULTS, results)):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    code = check.main(tmp_path)
    return code, capsys.readouterr().err


def changed(text, old, new):
    assert text.count(old) == 1
    return text.replace(old, new)


def test_the_repository_numbers_match():
    assert check.main(ROOT) == 0


def test_equal_numbers_pass(tmp_path, capsys):
    assert run(tmp_path, capsys) == (0, "")


@pytest.mark.parametrize("mode", [0, 1])
@pytest.mark.parametrize(("old", "new"), [("9/9", "8/9"), ("violations: 0", "violations: 1"), ("0.900", "0.899")])
def test_a_measured_number_that_differs_in_either_mode_fails(tmp_path, capsys, old, new, mode):
    lines = [SUMMARY, SUMMARY]
    lines[mode] = changed(lines[mode], old, new)
    code, err = run(tmp_path, capsys, results="".join(lines))
    assert code == 1
    assert f"(summary {mode + 1})" in err


@pytest.mark.parametrize(
    ("old", "new", "where"),
    [
        ("**9/9**", "**8/9**", "(line)"),
        ("**0**", "**1**", "(line)"),
        ("**MRR 0.900**", "**MRR 0.899**", "(line)"),
        ("| 9/9 |", "| 8/9 |", "(table)"),
        ("| 0 |", "| 1 |", "(table)"),
        ("| 0.900 |", "| 0.899 |", "(table)"),
        ("10% → 20%", "10% → 21%", "Overall hits (private)"),
        ("0.100 → 0.200", "0.101 → 0.200", "MRR (private)"),
        ("1/5 → 2/5", "1/5 → 3/5", "Portuguese paraphrases (private)"),
        ("7 s for", "8 s for", "Restore"),
    ],
)
def test_a_number_that_differs_in_the_overview_fails(tmp_path, capsys, old, new, where):
    code, err = run(tmp_path, capsys, overview=changed(OVERVIEW, old, new))
    assert code == 1
    assert where in err


@pytest.mark.parametrize(
    ("old", "new", "where"),
    [
        ("9/9 required", "8/9 required", "Required retrieval cases: docs/quality.md"),
        ("0 scope", "1 scope", "Results outside the caller's scope: docs/quality.md"),
        ("MRR 0.900", "MRR 0.899", "Mean reciprocal rank (MRR): docs/quality.md"),
        ("| 10% | 20% |", "| 10% | 21% |", "Overall hits (private)"),
        ("7 s for", "8 s for", "Restore"),
        ("MRR 0.900 in both modes", "same as above", "numbers in"),
    ],
)
def test_a_number_that_differs_in_quality_fails(tmp_path, capsys, old, new, where):
    code, err = run(tmp_path, capsys, quality=changed(QUALITY, old, new))
    assert code == 1
    assert where in err


@pytest.mark.parametrize(
    "texts",
    [
        {"overview": "# Title\n"},
        {"overview": OVERVIEW * 2},
        {"overview": OVERVIEW.replace("**", "")},
        {"quality": "# Quality\n"},
        {"results": SUMMARY},
        {"results": ""},
    ],
)
def test_a_missing_or_repeated_number_fails(tmp_path, capsys, texts):
    assert run(tmp_path, capsys, **texts)[0] == 1
