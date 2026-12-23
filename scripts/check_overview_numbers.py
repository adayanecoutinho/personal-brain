"""Fail when the three numbers in the Overview differ from the evaluation results (ADR 025).

docs/overview.md repeats the required cases passed, the scope violations and the MRR on one
line. eval/results.fictional.md is their source. It reports two modes, keyword and hybrid,
and the Overview makes one claim, so both modes must match it.

    python scripts/check_overview_numbers.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

OVERVIEW = "docs/overview.md"
RESULTS = "eval/results.fictional.md"
MODES = 2

OVERVIEW_LINE = re.compile(
    r"^\*\*(\d+/\d+)\*\* required cases\b.*?\*\*(\d+)\*\* results outside the caller's scope\b"
    r".*?\*\*(\d+\.\d+)\*\* mean reciprocal rank\b.*\bfictional evaluation set\b",
    re.MULTILINE,
)
RESULTS_LINE = re.compile(
    r"^Cases: \d+ · gating passed: (\d+/\d+) · scope violations: (\d+) · MRR: (\d+\.\d+)\s*$",
    re.MULTILINE,
)
ROOT = Path(__file__).resolve().parent.parent
NAMES = ("required cases", "scope violations", "MRR")


def problems(overview: str, results: str) -> list[str]:
    """What is wrong, one line each. Empty when the numbers agree."""
    claims = OVERVIEW_LINE.findall(overview)
    measured = RESULTS_LINE.findall(results)
    found = []
    if len(claims) != 1:
        found.append(f"{OVERVIEW}: expected one line with the three numbers, found {len(claims)}")
    if len(measured) != MODES:
        found.append(f"{RESULTS}: expected {MODES} summary lines, found {len(measured)}")
    if found:
        return found
    for mode, values in enumerate(measured, start=1):
        for name, claim, value in zip(NAMES, claims[0], values, strict=True):
            if claim != value:
                found.append(f"{name}: {OVERVIEW} says {claim}, {RESULTS} says {value} (summary {mode})")
    return found


def main(root: Path = ROOT) -> int:
    found = problems(
        (root / OVERVIEW).read_text(encoding="utf-8"),
        (root / RESULTS).read_text(encoding="utf-8"),
    )
    for problem in found:
        print(f"FAIL {problem}", file=sys.stderr)
    if not found:
        print("PASS: the Overview numbers match the evaluation results")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
