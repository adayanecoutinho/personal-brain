"""The three numbers in the Overview must match the evaluation results (ADR 025)."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_overview_numbers", ROOT / "scripts" / "check_overview_numbers.py"
)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

OVERVIEW = (
    "# Title\n\n**9/9** required cases · **0** results outside the caller's scope · "
    "**0.900** mean reciprocal rank (fictional evaluation set)\n"
)
SUMMARY = "Cases: 12 · gating passed: 9/9 · scope violations: 0 · MRR: 0.900\n"


def _root(tmp_path, overview=OVERVIEW, results=SUMMARY * 2):
    for name, text in ((check.OVERVIEW, overview), (check.RESULTS, results)):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def test_the_repository_numbers_match():
    assert check.main(ROOT) == 0


def test_equal_numbers_pass(tmp_path):
    assert check.main(_root(tmp_path)) == 0


@pytest.mark.parametrize(
    ("old", "new", "name"),
    [("9/9", "8/9", "required cases"), ("violations: 0", "violations: 1", "scope violations"), ("0.900", "0.899", "MRR")],
)
@pytest.mark.parametrize("mode", [0, 1])
def test_a_number_that_differs_in_either_mode_fails(tmp_path, capsys, old, new, name, mode):
    lines = [SUMMARY, SUMMARY]
    lines[mode] = lines[mode].replace(old, new)
    assert check.main(_root(tmp_path, results="".join(lines))) == 1
    assert f"FAIL {name}:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("overview", "results"),
    [("# Title\n", SUMMARY * 2), (OVERVIEW * 2, SUMMARY * 2), (OVERVIEW, SUMMARY), (OVERVIEW, "")],
)
def test_a_missing_or_repeated_line_fails(tmp_path, overview, results):
    assert check.main(_root(tmp_path, overview, results)) == 1
