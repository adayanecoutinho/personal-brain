# Demo

Every command below runs on your machine, on the fictional records in [examples/records](../examples/records). The outputs are real, copied from a run.

<video controls playsinline preload="metadata" width="450" height="560" poster="assets/demo-poster.png" src="assets/demo.mp4" aria-label="Recording of the demo, described in the text below">
</video>

[Open the recording](assets/demo.mp4) (MP4, 71 seconds, no sound, English captions, 3.3 MB).

What it shows:

1. **0:00** A fictional prescription, as a plain Markdown file.
2. **0:11** A search for "dermatology" returns two records. The source, the hash and the review status of each one are highlighted.
3. **0:29** A search for "ultrasound" returns two records, both `pending`.
4. **0:43** A search for "MRI" returns `[]`.
5. **0:50** A search for "médico do estômago" ("stomach doctor") returns `[]`. Then a table of evaluation results shows what hybrid search finds: 8 of 8 paraphrases in Portuguese and 1 of 3 in English.

The commands ran during the recording, and the text of each output is unchanged. The terminal window is drawn, the typing is animated, and the wait for each command is cut. The last table is a saved evaluation result, not a live search.

## Set up

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/adayanecoutinho/personal-brain
cd personal-brain
uv sync
uv run personal-brain build --records examples/records --db data/index.db
```

```text
valid: 24  invalid: 0
indexed 24 records
```

## A record is a plain text file

This is [one of them](../examples/records/health/prescriptions/2026-03-12-moisturizer.md):

```markdown
---
id: rx-2026-03-12-moisturizer
event_type: prescription
date: 2026-03-12
review_status: confirmed
title: "Prescription: fragrance-free moisturizer (fictional)"
---
Prescribed during encounter enc-2026-03-12-derm.
Apply twice a day for eight weeks.
A prescription records what was prescribed, not what was actually used.
```

## Every result carries its source

```sh
uv run personal-brain search --db data/index.db "dermatology"
```

```json
[
  {
    "id": "enc-2026-03-12-derm",
    "domain": "health",
    "event_type": "encounter",
    "date": "2026-03-12",
    "review_status": "confirmed",
    "title": "Dermatology consultation (fictional)",
    "source": "health/encounters/2026-03-12-dermatology.md",
    "sha256": "c8cf96f67e07fb0d2bd04788beb99bc22c7b7f73fbb89540ff81a53af72905bb",
    "has_original": false,
    "snippet": "Routine [dermatology] visit at Example Clinic with Dr. Sample (fictional).\nMild seasonal skin dryness. Recommended a…"
  },
  {
    "id": "pt-enc-2021-06-15-derm",
    "domain": "health",
    "event_type": "encounter",
    "date": "2021-06-15",
    "review_status": "confirmed",
    "title": "Consulta de dermatologia (fictícia)",
    "source": "health/pt-br/2021-06-15-dermatologia.md",
    "sha256": "d2658abb3f0069491d174d23c5963c59e1b8da912f7c763c42e5e1fe2e63b50f",
    "has_original": false,
    "snippet": "Consulta com o Dr. Exemplo (fictício). Dermatite leve nos braços.\nReceitado creme hidratante (ver pt-rx…"
  }
]
```

`source` is the file, `sha256` identifies its exact content, and `review_status` says whether the owner checked it. The second result is a record in Portuguese.

## Not reviewed yet, so not a fact

```sh
uv run personal-brain search --db data/index.db "ultrasound"
```

```json
[
  {
    "id": "exam-2026-06-ultrasound",
    "domain": "health",
    "event_type": "exam",
    "date": "2026-06-20",
    "review_status": "pending",
    "title": "Abdominal ultrasound ordered (fictional, pending)",
    "source": "health/exams/2026-06-ultrasound-order.md",
    "sha256": "4f9e9c57a4eff77a3e05cf83a7f6c29d9b481ef9f93e91fcde2f5940135609b8",
    "has_original": false,
    "snippet": "Exam ordered by Dr. Sample (fictional). No result attached yet."
  },
  {
    "id": "pt-exam-2021-10-20-ultrassom",
    "domain": "health",
    "event_type": "exam",
    "date": "2021-10-20",
    "review_status": "pending",
    "title": "Pedido de ultrassom abdominal (fictício, pendente)",
    "source": "health/pt-br/2021-10-20-pedido-ultrassom.md",
    "sha256": "8e2120afa35c3b9777300a90bb21e74bb76f724cd0d849e5aaff8323262db584",
    "has_original": false,
    "snippet": "Exame pedido pela Dra. Ficção (fictícia). Ainda sem resultado anexado."
  }
]
```

Both records are `pending`. The tool descriptions tell the assistant never to present a pending record as a fact.

## Prescribed is not the same as taken

```sh
uv run personal-brain search --db data/index.db "moisturizer"
```

The command returns three separate records, in this order:

| `event_type` | `id` | What it proves |
|---|---|---|
| `medication_use` | `use-2026-03-moisturizer` | the owner started using it |
| `encounter` | `enc-2026-03-12-derm` | a doctor recommended it |
| `prescription` | `rx-2026-03-12-moisturizer` | it was prescribed |

The use record is dated `2026-03`, because the exact day was not recorded.

## No record, no answer

```sh
uv run personal-brain search --db data/index.db "MRI"
```

```json
[]
```

There is no MRI in the records, only an ultrasound order. The server returns nothing instead of the closest match.

## Where keyword search stops

"Médico do estômago" means "stomach doctor". The records say "gastroenterologia", so no word matches:

```sh
uv run personal-brain search --db data/index.db "médico do estômago"
```

```json
[]
```

Hybrid search finds this one by meaning. It needs the embedding model, so it is not part of this short demo. [Quality](quality.md#retrieval) has the results in both modes, and the [README](../README.md#run-the-evaluation) has the commands to run it.

## Check the whole set

```sh
uv run personal-brain eval --cases eval/cases.fictional.yaml --records examples/records
```

The first lines of the output:

```text
valid: 30  invalid: 0
indexed 30 records
Cases: 45 · gating passed: 34/34 · scope violations: 0 · MRR: 0.981
```

The evaluation adds six records to a temporary copy, so it indexes 30.
