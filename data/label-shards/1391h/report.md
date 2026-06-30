Shard 0–7 — 11,000 validated, 10,137 pending through batch-055.
1391k — 5,000 new UUIDs. Seed 1398 passed. Rollout in progress.
Outcomes — 9,864 labeled, 1,003 evidence holds, 133 taxonomy holds, 0 judge failures.
Fresh gold pooled — P 0.793, R 0.941 over 150 UUIDs.
Latest checked remote tip — `4899ff3d`.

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
| [1397](gold-003.json) | 90 | 28 | 7 | 0.763 | 0.928 | 40/50 | Hold |

The seed-1396 sample drew 50 of 750 eligible pilot UUIDs after excluding 250 earlier sample UUIDs. Sol froze first. Fable and Astra each made one blind call with the same inline evidence. All three used zero tools. A pair entered gold with two or more votes. [Judges, votes, and disagreements](gold-002.json)

Seed 1396 passed the predicted gate. Production had four extra pairs within a gold subject and 15 extra pairs outside the gold subjects. It missed two gold pairs. [Prompt hash and filter ID](VERIFIED)

Sandia had 227 GiB free when this report was generated.

Batches 006–030 reviewed 5,000 UUIDs in 100 Astra calls. They yielded 4,585 labeled UUIDs, 378 evidence holds, and 37 taxonomy holds. All 6,000 pilot and rollout records passed the lane validator. Seed 1397 missed both continuation rules. It had 15 extra pairs within a gold subject, 13 extra pairs outside the gold subjects, and seven missing pairs. [Recurring checkpoint](gold-003.json)

## 1391k continuation

Batches 026–030 were already validated on main. The continuation began at batch 031 from the pinned 15,137-UUID queue. Seed 1397 clears the continuation floor. Later periodic checks stop the rollout below 0.75 precision or 0.90 recall. [Prompt and filter](VERIFIED) · [Pooled counts](pooled.json)

Batch 031 held `cereal_jll` using its original packet. The wrapped README was recovered after that packet was sent. Batches 032 onward resolve GitHub archive tags when preparing wrapped evidence. [Pinned cereal README](https://github.com/USCiLab/cereal/blob/ebef1e929807629befafbb2918ea1a08c7194554/README.md)

Sandia had 225 GiB free when this report was generated.

| Seed | Matched | Extra | Missing | Precision | Recall | Exact subject sets | Decision |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [1398](gold-004.json) | 83 | 20 | 7 | 0.806 | 0.922 | 37/50 | Pass |

Seed 1398 Sol omitted 3 taxonomy-hold rationale keys. The restored keys preserved the grade values. [gold-004.json](gold-004.json)
