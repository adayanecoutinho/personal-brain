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
