Keyword search only (`--semantic off`, the default):

Cases: 45 · gating passed: 34/34 · scope violations: 0 · MRR: 0.981

| Category | Passed | Gating |
|---|---|---|
| encounters | 4/4 | yes |
| exams | 3/3 | yes |
| no_answer | 5/5 | yes |
| paraphrase | 0/3 | no (informational) |
| paraphrase_pt | 0/8 | no (informational) |
| pending | 2/2 | yes |
| prescription_vs_use | 3/3 | yes |
| scope | 4/4 | yes |
| timeline | 3/3 | yes |
| tracking | 4/4 | yes |
| word_variants | 2/2 | yes |
| writes | 4/4 | yes |

Hybrid search (`--semantic on`: multilingual-e5-small, fill, similarity floor 0.848, ADR 024):

Cases: 45 · gating passed: 34/34 · scope violations: 0 · MRR: 0.981

| Category | Passed | Gating |
|---|---|---|
| encounters | 4/4 | yes |
| exams | 3/3 | yes |
| no_answer | 5/5 | yes |
| paraphrase | 1/3 | no (informational) |
| paraphrase_pt | 8/8 | no (informational) |
| pending | 2/2 | yes |
| prescription_vs_use | 3/3 | yes |
| scope | 4/4 | yes |
| timeline | 3/3 | yes |
| tracking | 4/4 | yes |
| word_variants | 2/2 | yes |
| writes | 4/4 | yes |

Answer eval, level 1 (`eval/answers.fictional.yaml`, ADR 024): search, then `read_entry` on the
results, checked against the answer key (cited ids, facts, pending records).

| Mode | Gating questions | All questions | Scope violations |
|---|---|---|---|
| `--semantic off` | 10/10 | 10/13 (the 3 questions marked `needs_semantic` are informational) | 0 |
| `--semantic on` | 13/13 | 13/13 | 0 |
