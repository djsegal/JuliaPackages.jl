Pilot — 1,000 validated, 945 labeled, 47 evidence holds, 8 taxonomy holds.
Dev seed 1395 — 0.815 precision, 0.940 recall, 33/50 exact subject sets.
Fresh seed 1396 — 0.814 precision, 0.976 recall, 34/50 exact subject sets, rule (b) passed.
Shard 0–7 — 0 rollout UUIDs validated, 20,137 pending. Rollout underway.
Last confirmed pushed commit at report time — `ff5ac73`.

## Dev seed 1395

| Variant | Matched | Extra | Missing | Precision | Recall | Exact subject sets |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Browse-test baseline | 112 | 31 | 5 | 0.783 | 0.957 | 33/50 |
| High-confidence siblings | 110 | 25 | 7 | 0.815 | 0.940 | 33/50 |
| Distinct sibling citations | 111 | 30 | 6 | 0.787 | 0.949 | 33/50 |
| High-confidence siblings and distinct citations | 109 | 25 | 8 | 0.813 | 0.932 | 33/50 |

Selected `high-confidence-siblings-v1` for the highest precision among variants with recall at least 0.90. The filter keeps the highest-confidence pair per subject, breaks confidence ties in response order, and requires high confidence for any additional sibling. It removed 144 pairs from 129 pilot UUIDs. The browse-test prompt retained its 1391g revision. [Dev scores and pilot hashes](dev.json)

## Fresh three-family checks

| Seed | Matched | Extra | Missing | Precision | Recall | Exact subject sets | Decision |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [1396](gold-002.json) | 83 | 19 | 2 | 0.814 | 0.976 | 34/50 | Pass (b) |

The seed-1396 sample drew 50 of 750 eligible pilot UUIDs after excluding 250 earlier sample UUIDs. Sol froze first. Fable and Astra each made one blind call with the same inline evidence. All three used zero tools. A pair entered gold with two or more votes. [Judges, votes, and disagreements](gold-002.json)

Seed 1396 passed the predicted gate. Production had four extra pairs within a gold subject and 15 extra pairs outside the gold subjects. It missed two gold pairs. [Prompt hash and filter ID](VERIFIED)

Sandia had 241 GiB free when this report was generated.
