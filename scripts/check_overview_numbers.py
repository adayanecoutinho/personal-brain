"""Fail when the numbers in the Overview differ from their source (ADR 025).

- The fictional ones: the line under the diagram and three rows of the results table, against
  eval/results.fictional.md. That file reports two modes, keyword and hybrid, and the
  Overview makes one claim, so both modes must match it.
- The private totals: three rows of the results table, against the "Private evaluation"
  section of docs/quality.md. Their source is private, so this only keeps the two pages equal.

    python scripts/check_overview_numbers.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OVERVIEW = "docs/overview.md"
QUALITY = "docs/quality.md"
RESULTS = "eval/results.fictional.md"
MODES = 2

OVERVIEW_LINE = re.compile(
    r"^\*\*(\d+/\d+)\*\* required cases · \*\*(\d+)\*\* out-of-scope results"
    r" · \*\*MRR (\d+\.\d+)\*\* \(fictional evaluation set\b",
    re.MULTILINE,
)
RESULTS_LINE = re.compile(
    r"^Cases: \d+ · gating passed: (\d+/\d+) · scope violations: (\d+) · MRR: (\d+\.\d+)\s*$",
    re.MULTILINE,
)
PRIVATE_SECTION = re.compile(r"^## Private evaluation\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)

# Row labels in the results table of the Overview.
FICTIONAL_ROWS = (
    "Required retrieval cases",
    "Results outside the caller's scope",
    "Mean reciprocal rank (MRR)",
)
# Row label in the Overview -> row label in the private table of the Quality page.
PRIVATE_ROWS = {
    "Overall hits, before and after hybrid search": "Overall hits",
    "MRR, before and after hybrid search": "MRR",
    "Portuguese paraphrases, before and after": "Portuguese paraphrases",
}


def rows(markdown: str, label: str) -> list[list[str]]:
    """The cells after `label`, for every table row that starts with it."""
    cells = ([c.strip() for c in line.strip().strip("|").split("|")]
             for line in markdown.splitlines() if line.startswith("|"))
    return [row[1:] for row in cells if row[0] == label]


def problems(overview: str, quality: str, results: str) -> list[str]:
    """What is wrong, one line each. Empty when the numbers agree."""
    found: list[str] = []

    def one(items: list, what: str):
        if len(items) != 1:
            found.append(f"{what}: expected once, found {len(items)}")
            return None
        return items[0]

    measured = RESULTS_LINE.findall(results)
    if len(measured) != MODES:
        found.append(f"{RESULTS}: expected {MODES} summary lines, found {len(measured)}")
    line = one(OVERVIEW_LINE.findall(overview), f"{OVERVIEW}, line with the three numbers")
    for position, label in enumerate(FICTIONAL_ROWS):
        row = one(rows(overview, label), f"{OVERVIEW}, row '{label}'")
        claims = [("line", line[position])] if line else []
        claims += [("table", row[0])] if row else []
        for where, claim in claims:
            found += [
                f"{label}: {OVERVIEW} ({where}) says {claim}, {RESULTS} says {values[position]} (summary {mode})"
                for mode, values in enumerate(measured, start=1)
                if claim != values[position]
            ]

    section = one(PRIVATE_SECTION.findall(quality), f"{QUALITY}, section 'Private evaluation'") or ""
    for label, quality_label in PRIVATE_ROWS.items():
        claim = one(rows(overview, label), f"{OVERVIEW}, row '{label}'")
        source = one(rows(section, quality_label), f"{QUALITY}, private row '{quality_label}'")
        if claim and source and claim[0] != " → ".join(source):
            found.append(f"{quality_label} (private): {OVERVIEW} says {claim[0]}, {QUALITY} says {' → '.join(source)}")
    return found


def main(root: Path = ROOT) -> int:
    found = problems(*((root / name).read_text(encoding="utf-8") for name in (OVERVIEW, QUALITY, RESULTS)))
    for problem in found:
        print(f"FAIL {problem}", file=sys.stderr)
    if not found:
        print("PASS: the Overview numbers match their sources")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
