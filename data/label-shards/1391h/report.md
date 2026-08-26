Shard 0–7 — 21,137 validated, 0 pending through batch-106.
1391k — 15,137 new UUIDs. Shard queue exhausted.
Outcomes — 18,601 labeled, 2,273 evidence holds, 263 taxonomy holds, 0 judge failures.
Fresh gold pooled — P 0.806, R 0.937 over 250 UUIDs.
Latest checked remote tip — `a8ca6708`.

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

Sandia had 223 GiB free when this report was generated.

| Seed | Matched | Extra | Missing | Precision | Recall | Exact subject sets | Decision |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [1398](gold-004.json) | 83 | 20 | 7 | 0.806 | 0.922 | 37/50 | Pass |
| [1399](gold-005.json) | 74 | 14 | 5 | 0.841 | 0.937 | 37/50 | Pass |
| [1400](gold-006.json) | 74 | 16 | 6 | 0.822 | 0.925 | 39/50 | Pass |

On seed 1398, Sol omitted 3 taxonomy-hold rationale keys. The format repair preserved the grade values. [gold-004.json](gold-004.json)

On seed 1399, Sol omitted 1 taxonomy-hold rationale key. The format repair preserved the grade values. [gold-005.json](gold-005.json)

On seed 1400, Sol omitted 1 taxonomy-hold rationale key. The format repair preserved the grade values. [gold-006.json](gold-006.json)

Seed 1400 Fable cited TenhouLogs line 2 as a JSON string and supplied the literal rationale `placeholder`. The citation was converted to an integer. Withholding that vote leaves the pair scores unchanged. [gold-006.json](gold-006.json)

A format repair restored omitted taxonomy-hold rationale keys in one saved production reply from batch-086. The grade values were preserved.

The shared catalog refreshed during batch 099. Its new shard contained zero added UUIDs and two removals from the pinned queue. Validation resumed with the recovered original snapshot, verified against catalog SHA-256 `9d021601726ee995462666d5aad50875d9f79beeba1846b1f5d02ef7adfa8496`. The two removed UUIDs retain their reviewed dispositions in the pinned shard.
